"""Phase 2 end-to-end tests: declarative key_normalizers, automated P01–P08 pitfalls,
privacy-safe branch evidence dossiers, ontology-level merge (M1+M2+M3), and
single final zero-LLM materialization.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from auto_data_graph.construction.executor import execute_draft
from auto_data_graph.construction.fusion import (
    apply_key_normalizers,
    normalize_value,
    validate_normalizer_operations,
)
from auto_data_graph.construction.models import (
    EndpointLookup,
    EntityDefinition,
    EntityMapping,
    GraphDraft,
    SourceMapping,
)
from auto_data_graph.cross_source import check_cross_source_reference
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.ontology import (
    OntologyConcept,
    OntologyMapping,
    OntologyProperty,
    OntologyRelation,
    OntologySpec,
    OntologyStore,
    build_branch_dossier,
    detect_ontology_pitfalls,
    load_branch_dossier,
    ontology_db_path,
    ontology_to_yaml,
    run_ontology_merge,
    save_branch_dossier,
)
from auto_data_graph.ontology.workflow_merge import (
    execute_ontology_merge_node,
    ontology_merge_only_units,
)
from auto_data_graph.construction.workflow import resolve_workflow_plan
from auto_data_graph.runtime.config import (
    ModelConfig,
    RunConfig,
    SourceConfig,
    WorkflowConfig,
    WorkflowEdgeConfig,
    WorkflowMergeNodeConfig,
    WorkflowUnitConfig,
)
from auto_data_graph.contracts import ExtractionGoal
from auto_data_graph.runtime.budget import BudgetAllocator, Cost
from auto_data_graph.runtime.source_tools import ToolExecutor
from auto_data_graph.sources import CSVSource
from auto_data_graph.web.app import create_app


_CSV_OPTS = dict(
    encoding='utf-8',
    delimiter=',',
    header=True,
    null_values=[''],
    type_inference='text',
)


def _open_csv(path: Path, source_id: str, table_name: str) -> CSVSource:
    return CSVSource(str(path), source_id=source_id, table_name=table_name, schema_name='public', **_CSV_OPTS)


# ---------------------------------------------------------------------------
# 1. Safe declarative key_normalizers + executor + check_reference probe
# ---------------------------------------------------------------------------

def test_key_normalizers_operations_security_executor_and_reference_probe(tmp_path: Path):
    # Safe declarative pipeline
    ops = ['trim', 'upper', 'strip_prefix:KPI_', 'strip_suffix:_V1', 'strip_leading_zeros']
    assert validate_normalizer_operations(ops) == ops
    assert normalize_value('  kpi_0042_v1 ', ops) == '42'
    assert normalize_value('KPI_0000_V1', ops) == '0'
    assert normalize_value('abc-123-xyz', ['regex_extract:([0-9]+)']) == '123'
    assert apply_key_normalizers(['  kpi_0042_v1 ', 'keep'], ['k1', 'k2'], {'k1': ops}) == ['42', 'keep']

    # Unsafe ReDoS & unknown operations rejected
    with pytest.raises(ValueError, match='invalid_key_normalizer'):
        validate_normalizer_operations(['regex_extract:(a+)+$'])

    with pytest.raises(ValueError, match='invalid_key_normalizer'):
        validate_normalizer_operations(['eval:1+1'])

    # Real CSVs with prefix mismatch ("KPI_001" vs "1")
    csv_a = tmp_path / 'bridge.csv'
    csv_b = tmp_path / 'finance.csv'
    csv_a.write_text('kpi_code,kpi_name\nKPI_001,营业收入\nKPI_002,毛利率\n', encoding='utf-8')
    csv_b.write_text('metric_id,metric_name\n1,营业收入\n2,毛利率\n', encoding='utf-8')

    src_a = _open_csv(csv_a, 'src_a', 'bridge')
    src_b = _open_csv(csv_b, 'src_b', 'finance')
    try:
        ta = src_a.describe()[0]
        tb = src_b.describe()[0]

        # Raw reference check has 0 overlap
        raw_chk = check_cross_source_reference(src_a, ta, ['kpi_code'], src_b, tb, ['metric_id'])
        assert raw_chk['complete'] is True
        assert raw_chk['unique_matches'] == 0
        assert not raw_chk.get('normalization_applied')

        # Normalized reference check matches 100%
        norm_chk = check_cross_source_reference(
            src_a, ta, ['kpi_code'], src_b, tb, ['metric_id'],
            source_normalizers={'kpi_code': ['trim', 'upper', 'strip_prefix:KPI_', 'strip_leading_zeros']},
            target_normalizers={'metric_id': ['trim', 'strip_leading_zeros']},
        )
        assert norm_chk['complete'] is True
        assert norm_chk['unique_matches'] == 2
        assert norm_chk['normalization_applied'] is True
        assert norm_chk['normalized_overlap_rate'] == 1.0

        # ToolExecutor exposes source_normalizers / target_normalizers on check_reference
        budget = BudgetAllocator(Cost(db_cu=20, memory_bytes=32 * 1024 * 1024, seconds=60))
        tool_exec = ToolExecutor(
            src_a,
            ExtractionGoal(),
            budget,
            allow_source_samples=True,
            source_adapters={'src_a': src_a, 'src_b': src_b},
        )
        tool_res = tool_exec.execute('check_reference', {
            'source_table': 'src_a:public.bridge',
            'source_columns': ['kpi_code'],
            'target_table': 'src_b:public.finance',
            'target_columns': ['metric_id'],
            'source_normalizers': {'kpi_code': ['trim', 'upper', 'strip_prefix:KPI_', 'strip_leading_zeros']},
            'target_normalizers': {'metric_id': ['trim', 'strip_leading_zeros']},
        })
        assert tool_res['status'] == 'ok', tool_res
        assert tool_res['aggregates']['unique_matches'] == 2
        assert tool_res['aggregates']['normalization_applied'] is True
        assert tool_res['aggregates']['normalized_overlap_rate'] == 1.0

        # execute_draft fuses "KPI_001" and "1" into ONE unified Metric node while retaining raw_identity
        draft = GraphDraft(
            draft_id='norm_test',
            purpose='Verify prefix normalization merges identical business entities',
            entities=[
                EntityDefinition(
                    type='Metric',
                    display_name='经营指标',
                    description='Unified metric',
                    key_names=['code'],
                    mappings=[
                        EntityMapping(
                            source_id='src_a', schema='public', table='bridge',
                            key_columns=['kpi_code'],
                            label_column='kpi_name',
                            key_normalizers={'kpi_code': ['trim', 'upper', 'strip_prefix:KPI_', 'strip_leading_zeros']},
                        ),
                        EntityMapping(
                            source_id='src_b', schema='public', table='finance',
                            key_columns=['metric_id'],
                            label_column='metric_name',
                            key_normalizers={'metric_id': ['trim', 'strip_leading_zeros']},
                        ),
                    ],
                )
            ],
            relations=[],
        )
        res = execute_draft(draft, [src_a, src_b], [ta, tb])
        assert res['passed'] is True
        nodes = res['graph']['nodes']
        assert len(nodes) == 2
        n1 = next(n for n in nodes if n['identity']['code'] == '1')
        assert len(n1['supports']) == 2
        # Changed raw key is preserved on the support entry; unchanged raw key omits redundant raw_identity
        assert any(s.get('raw_identity') == {'code': 'KPI_001'} for s in n1['supports'])
    finally:
        src_a.close()
        src_b.close()


# ---------------------------------------------------------------------------
# 2. Automated Ontology Pitfalls Detector (P01–P08) + API + YAML diagnostics
# ---------------------------------------------------------------------------

def test_pitfalls_detector_all_eight_rules_and_api_endpoints(tmp_path: Path):
    spec = OntologySpec(
        name='BadSmellOntology',
        concepts=[
            OntologyConcept(name='report_item', display_name='报表指标', key_names=['item_code']),
            OntologyConcept(name='metric', display_name='指标', key_names=['item_code']),
            OntologyConcept(name='ropoffice_member', display_name='代表处成员', key_names=['emp_id']),
            OntologyConcept(name='repoffice_member', display_name='代表处成员', key_names=['emp_id']),
            OntologyConcept(name='metric__def_abcd1234', display_name='指标变体', key_names=['item_code']),
            OntologyConcept(name='raw_journal_row', display_name='原始凭证行', key_names=['row_id']),
            OntologyConcept(name='orphan_concept', display_name='孤立概念', key_names=['oid']),
            OntologyConcept(name='org_unit', display_name='组织单元', key_names=['org_code']),
        ],
        relations=[
            # P04 redundant tiered + unified hierarchy
            OntologyRelation(name='parent_org', source_concept='org_unit', target_concept='org_unit', relation_role='hierarchy'),
            OntologyRelation(name='l1_to_l2_org', source_concept='org_unit', target_concept='org_unit', relation_role='hierarchy'),
            # P08 contradictory constraints
            OntologyRelation(
                name='self_acyclic_bug',
                source_concept='org_unit',
                target_concept='org_unit',
                relation_role='hierarchy',
                allow_self_links=True,
                acyclic=True,
            ),
        ],
        mappings=[
            # P01: same table+key mapped to both report_item and metric
            OntologyMapping(
                target_kind='entity', target_id='report_item',
                source_id='s1', schema='public', table='t_kpi', key_columns=['item_code'],
            ),
            OntologyMapping(
                target_kind='entity', target_id='metric',
                source_id='s1', schema='public', table='t_kpi', key_columns=['item_code'],
            ),
            OntologyMapping(
                target_kind='entity', target_id='ropoffice_member',
                source_id='s1', schema='public', table='t_emp', key_columns=['emp_id'],
            ),
            OntologyMapping(
                target_kind='entity', target_id='repoffice_member',
                source_id='s1', schema='public', table='t_emp2', key_columns=['emp_id'],
            ),
            OntologyMapping(
                target_kind='entity', target_id='raw_journal_row',
                source_id='s1', schema='public', table='t_detail', key_columns=['row_id'],
            ),
            OntologyMapping(
                target_kind='entity', target_id='org_unit',
                source_id='s1', schema='public', table='t_org', key_columns=['org_code'],
            ),
        ],
    )
    report = detect_ontology_pitfalls(
        spec,
        derived_stats={'entity_counts': {'raw_journal_row': 5200}},
        dossier_hints={
            'prefix_mismatch_hints': [{
                'concept': 'report_item',
                'raw_overlap': 0.0,
                'stripped_overlap': 0.95,
                'suggested_normalizers': ['strip_prefix:KPI_'],
            }]
        },
        high_cardinality_threshold=2000,
    )
    codes = {p['code'] for p in report['pitfalls']}
    assert codes == {'P01', 'P02', 'P03', 'P04', 'P05', 'P06', 'P07', 'P08'}
    assert report['summary']['total'] >= 8

    # Verify HTTP API: GET /ontology/pitfalls + structured YAML diagnostics on invalid YAML
    client = TestClient(create_app(tmp_path / 'workspace', frontend_dir=tmp_path / 'missing'))
    with client:
        assert client.post('/api/projects', json={'name': 'pitfall test', 'project_id': 'pitp'}).status_code == 201
        etag = client.get('/api/projects/pitp/config').headers['etag']

        # Read before any ontology exists -> MUST NOT create empty 81KB ontology.sqlite!
        res_empty = client.get('/api/projects/pitp/ontology')
        assert res_empty.status_code == 200
        assert res_empty.json()['ontology'] is None
        assert not (tmp_path / 'workspace' / 'pitp' / 'output' / 'ontology' / 'ontology.sqlite').exists()

        # Save spec without materializing, then query /ontology/pitfalls
        put_ok = client.put(
            '/api/projects/pitp/ontology',
            headers={'If-Match': etag},
            json={'spec_yaml': ontology_to_yaml(spec), 'auto_materialize': False},
        )
        assert put_ok.status_code == 200, put_ok.text
        assert put_ok.json()['pitfalls']['summary']['total'] >= 6
        etag = put_ok.headers['etag']

        pit_res = client.get('/api/projects/pitp/ontology/pitfalls')
        assert pit_res.status_code == 200
        assert {'P01', 'P02', 'P03', 'P04', 'P07', 'P08'}.issubset(
            {p['code'] for p in pit_res.json()['pitfalls']}
        )

        # Malformed YAML returns HTTP 400 with structured safe diagnostics (line + hint)
        bad_yaml = client.put(
            '/api/projects/pitp/ontology',
            headers={'If-Match': etag},
            json={'spec_yaml': 'name: Broken\nconcepts:\n  - [unclosed\n', 'auto_materialize': False},
        )
        assert bad_yaml.status_code == 400
        err = bad_yaml.json()['error']
        assert err['code'] == 'invalid_yaml'
        assert isinstance(err.get('diagnostics'), list) and len(err['diagnostics']) >= 1
        assert 'line' in err['diagnostics'][0].get('path', '')


# ---------------------------------------------------------------------------
# 3. Privacy-Safe Branch Evidence Dossier
# ---------------------------------------------------------------------------

def test_branch_dossier_privacy_and_clues(tmp_path: Path):
    csv_path = tmp_path / 'secret_metrics.csv'
    csv_path.write_text(
        'kpi_code,kpi_name,org_code\n'
        'KPI_001,TOP_SECRET_REVENUE_ALPHA,ORG_01\n'
        'KPI_002,TOP_SECRET_MARGIN_BETA,ORG_02\n'
        'KPI_003,TOP_SECRET_PROFIT_GAMMA,ORG_01\n',
        encoding='utf-8',
    )
    src = _open_csv(csv_path, 'csv_secret', 'secret_metrics')
    try:
        tspec = src.describe()[0]
        spec = OntologySpec(
            name='branch_1_ontology',
            concepts=[
                OntologyConcept(name='metric', display_name='指标', key_names=['kpi_code']),
            ],
            mappings=[
                OntologyMapping(
                    target_kind='entity', target_id='metric',
                    source_id='csv_secret', schema='public', table='secret_metrics',
                    key_columns=['kpi_code'], label_column='kpi_name',
                )
            ],
        )
        dossier = build_branch_dossier('extract_1', spec, adapters={'csv_secret': src}, tables=[tspec])
        ont_path, dos_path = save_branch_dossier(tmp_path / 'unit_out', spec, dossier)
        assert ont_path.is_file() and dos_path.is_file()

        raw_json = dos_path.read_text('utf-8')
        # Privacy check: zero raw business labels or key values leaked into dossier JSON
        assert 'TOP_SECRET_REVENUE_ALPHA' not in raw_json
        assert 'KPI_001' not in raw_json
        assert 'ORG_01' not in raw_json

        # Structural evidence check: prefix profile & unresolved FK clue captured
        m_entry = dossier['concepts'][0]['mappings'][0]
        assert m_entry['stats']['distinct_keys'] == 3
        assert 'KPI_' in m_entry['key_format_profile']['common_prefixes']
        assert len(m_entry['key_sketch']['raw_hashes']) == 3
        assert len(m_entry['key_sketch']['stripped_hashes']) == 3
        assert any(c['column'] == 'org_code' for c in dossier['unresolved_link_clues'])

        # Round-trip reload
        loaded = load_branch_dossier(tmp_path / 'unit_out')
        assert loaded is not None
        assert loaded[0].name == 'branch_1_ontology'
        assert loaded[1]['branch_id'] == 'extract_1'
    finally:
        src.close()


# ---------------------------------------------------------------------------
# 4. Full Multi-Branch ontology_merge (Deterministic + Mocked Merge Agent)
#    and Single Final Zero-LLM Materialization
# ---------------------------------------------------------------------------

def _build_three_table_fixture(tmp_path: Path):
    bridge_csv = tmp_path / 'excel_bridge.csv'
    finance_csv = tmp_path / 'wide_finance.csv'
    org_csv = tmp_path / 'wide_org.csv'

    bridge_csv.write_text(
        'kpi_code,kpi_name,unit_name\n'
        'KPI_001,营业收入,万元\n'
        'KPI_002,净利率,%\n',
        encoding='utf-8',
    )
    finance_csv.write_text(
        'metric_id,metric_name,org_id\n'
        '1,营业收入,ORG1\n'
        '2,净利率,ORG2\n',
        encoding='utf-8',
    )
    org_csv.write_text(
        'org_code,org_name,emp_id,emp_name\n'
        'ORG1,华东大区,E01,张三\n'
        'ORG2,华南大区,E02,李四\n',
        encoding='utf-8',
    )

    cfg = RunConfig(
        output_dir=str(tmp_path / 'run_out'),
        sources=[
            SourceConfig(id='excel_1', kind='csv_file', path=str(bridge_csv), table_name='excel_bridge', schema_name='public', **_CSV_OPTS),
            SourceConfig(id='db_fin', kind='csv_file', path=str(finance_csv), table_name='wide_finance', schema_name='public', **_CSV_OPTS),
            SourceConfig(id='db_org', kind='csv_file', path=str(org_csv), table_name='wide_org', schema_name='public', **_CSV_OPTS),
        ],
    )

    # Branch 1 covers shared excel_bridge + wide_finance (uses report_item + typo ropoffice_member)
    spec_b1 = OntologySpec(
        name='extract_1_ontology',
        concepts=[
            OntologyConcept(name='report_item', display_name='报表指标', key_names=['code']),
            OntologyConcept(name='ropoffice_member', display_name='代表处成员', key_names=['emp_id']),
        ],
        mappings=[
            OntologyMapping(
                target_kind='entity', target_id='report_item',
                source_id='excel_1', schema='public', table='excel_bridge',
                key_columns=['kpi_code'], label_column='kpi_name',
            ),
            OntologyMapping(
                target_kind='entity', target_id='report_item',
                source_id='db_fin', schema='public', table='wide_finance',
                key_columns=['metric_id'], label_column='metric_name',
            ),
            OntologyMapping(
                target_kind='entity', target_id='ropoffice_member',
                source_id='db_org', schema='public', table='wide_org',
                key_columns=['emp_id'], label_column='emp_name',
            ),
        ],
    )

    # Branch 2 covers shared excel_bridge + wide_org (uses metric + repoffice_member + organization + P08 bug)
    spec_b2 = OntologySpec(
        name='extract_2_ontology',
        concepts=[
            OntologyConcept(name='metric', display_name='经营指标', key_names=['code']),
            OntologyConcept(name='organization', display_name='组织架构', key_names=['org_code']),
            OntologyConcept(name='repoffice_member', display_name='代表处成员', key_names=['emp_id']),
        ],
        relations=[
            OntologyRelation(
                name='org_self_bug',
                source_concept='organization',
                target_concept='organization',
                relation_role='hierarchy',
                allow_self_links=True,
                acyclic=True,
            )
        ],
        mappings=[
            OntologyMapping(
                target_kind='entity', target_id='metric',
                source_id='excel_1', schema='public', table='excel_bridge',
                key_columns=['kpi_code'], label_column='kpi_name',
            ),
            OntologyMapping(
                target_kind='entity', target_id='organization',
                source_id='db_org', schema='public', table='wide_org',
                key_columns=['org_code'], label_column='org_name',
            ),
            OntologyMapping(
                target_kind='entity', target_id='repoffice_member',
                source_id='db_org', schema='public', table='wide_org',
                key_columns=['emp_id'], label_column='emp_name',
            ),
        ],
    )
    return cfg, spec_b1, spec_b2


def test_execute_ontology_merge_node_deterministic_and_single_materialization(tmp_path: Path):
    cfg, spec_b1, spec_b2 = _build_three_table_fixture(tmp_path)
    s_ex = _open_csv(Path(cfg.sources[0].path), 'excel_1', 'excel_bridge')
    s_fin = _open_csv(Path(cfg.sources[1].path), 'db_fin', 'wide_finance')
    s_org = _open_csv(Path(cfg.sources[2].path), 'db_org', 'wide_org')
    try:
        adapters = {'excel_1': s_ex, 'db_fin': s_fin, 'db_org': s_org}
        tables = s_ex.describe() + s_fin.describe() + s_org.describe()
        dos_b1 = build_branch_dossier('extract_1', spec_b1, adapters=adapters, tables=tables)
        dos_b2 = build_branch_dossier('extract_2', spec_b2, adapters=adapters, tables=tables)
    finally:
        s_ex.close()
        s_fin.close()
        s_org.close()

    node_inputs = [
        {'contributor_id': 'extract_1', 'kind': 'unit', 'graph': {'nodes': [], 'edges': []},
         'branch_ontology': spec_b1.model_dump(mode='json', by_alias=True), 'branch_dossier': dos_b1},
        {'contributor_id': 'extract_2', 'kind': 'unit', 'graph': {'nodes': [], 'edges': []},
         'branch_ontology': spec_b2.model_dump(mode='json', by_alias=True), 'branch_dossier': dos_b2},
    ]
    mnode = WorkflowMergeNodeConfig(node_id='merge_1', label='本体融合', merge_mode='ontology_merge')
    graph, report, did_materialize = execute_ontology_merge_node(
        'proj_demo',
        cfg,
        mnode,
        node_inputs,
        output_dir=cfg.output_dir,
    )

    assert did_materialize is True
    assert report['status'] == 'deterministic'
    assert report['materialization']['passed'] is True
    assert report['materialization']['llm_calls'] == 0

    # Unified ontology persisted to 6 SQLite tables with origin == 'workflow_merge'
    store = OntologyStore(ontology_db_path(Path(cfg.output_dir)))
    active = store.get_active('proj_demo')
    assert active is not None
    assert active.origin == 'workflow_merge'
    assert active.status == 'active'
    concept_names = {c.name for c in active.spec.concepts}
    # Zero __def_* variants! report_item & metric merged, ropoffice & repoffice merged
    assert not any('__def_' in name for name in concept_names)
    assert len(concept_names) == 3  # unified metric, organization, unified member
    assert any(c.display_name for c in active.spec.concepts)

    # P08 contradiction fixed deterministically
    org_rel = next(r for r in active.spec.relations if r.name == 'org_self_bug')
    assert org_rel.allow_self_links is False and org_rel.acyclic is True

    # Prefix mismatch KPI_001 vs 1 auto-cleaned -> only 2 Metric nodes instead of 4!
    metric_concept = next(c.name for c in active.spec.concepts if c.name in {'metric', 'report_item'})
    metric_nodes = [n for n in graph['nodes'] if n['type'] == metric_concept]
    assert len(metric_nodes) == 2
    assert len(graph['nodes']) == 6  # 2 metrics + 2 orgs + 2 members


def test_ontology_merge_agent_verifies_cross_branch_links_and_rejects_hallucinations(tmp_path: Path, monkeypatch):
    cfg, spec_b1, spec_b2 = _build_three_table_fixture(tmp_path)
    cfg = cfg.model_copy(update={
        'model': ModelConfig(
            mode='in_environment',
            base_url='https://llm.internal/v1',
            model='qwen-test',
            api_key_env='TEST_MERGE_KEY',
            max_calls=2,
        )
    })

    s_ex = _open_csv(Path(cfg.sources[0].path), 'excel_1', 'excel_bridge')
    s_fin = _open_csv(Path(cfg.sources[1].path), 'db_fin', 'wide_finance')
    s_org = _open_csv(Path(cfg.sources[2].path), 'db_org', 'wide_org')
    try:
        adapters = {'excel_1': s_ex, 'db_fin': s_fin, 'db_org': s_org}
        tables = s_ex.describe() + s_fin.describe() + s_org.describe()
        dos_b1 = build_branch_dossier('extract_1', spec_b1, adapters=adapters, tables=tables)
        dos_b2 = build_branch_dossier('extract_2', spec_b2, adapters=adapters, tables=tables)

        # Mock Merge Agent response returning:
        # 1. Clean concept merges + Chinese display names
        # 2. Key prefix normalizer binding
        # 3. ONE REAL empirically verifiable cross-branch relation (wide_finance.org_id -> wide_org.org_code)
        # 4. ONE HALLUCINATED cross-branch relation with 0% overlap (metric_id -> org_code) -> MUST BE REJECTED!
        # 5. Pitfall resolution marking repoffice_member virtual
        mock_plan = {
            'concept_merges': [
                {
                    'canonical_name': 'metric',
                    'display_name': '经营指标',
                    'members': [
                        {'branch_id': 'extract_1', 'concept_name': 'report_item'},
                        {'branch_id': 'extract_2', 'concept_name': 'metric'},
                    ],
                    'key_names': ['code'],
                    'materialization_mode': 'materialized',
                    'reason': '同义概念且共享 excel_bridge.kpi_code',
                },
                {
                    'canonical_name': 'repoffice_member',
                    'display_name': '代表处成员',
                    'members': [
                        {'branch_id': 'extract_1', 'concept_name': 'ropoffice_member'},
                        {'branch_id': 'extract_2', 'concept_name': 'repoffice_member'},
                    ],
                    'key_names': ['emp_id'],
                    'materialization_mode': 'materialized',
                    'reason': '拼写误差合并',
                },
            ],
            'key_normalizations': [
                {
                    'concept_name': 'metric',
                    'source_id': 'excel_1',
                    'schema': 'public',
                    'table': 'excel_bridge',
                    'key_normalizers': {'kpi_code': ['trim', 'upper', 'strip_prefix:KPI_', 'strip_leading_zeros']},
                    'reason': '清洗 KPI_ 前缀与前导零',
                },
                {
                    'concept_name': 'metric',
                    'source_id': 'db_fin',
                    'schema': 'public',
                    'table': 'wide_finance',
                    'key_normalizers': {'metric_id': ['trim', 'strip_leading_zeros']},
                    'reason': '对齐数字编码',
                },
            ],
            'cross_branch_relations': [
                {
                    'name': 'measured_by_org',
                    'display_name': '归属组织',
                    'source_concept': 'metric',
                    'target_concept': 'organization',
                    'relation_role': 'reference',
                    'description': '跨分支建立指标到组织的实证关联',
                    'mapping': {
                        'source_id': 'db_fin',
                        'schema': 'public',
                        'table': 'wide_finance',
                        'source_key_columns': ['metric_id'],
                        'target_key_columns': ['org_id'],
                        'key_normalizers': {'metric_id': ['trim', 'strip_leading_zeros']},
                        'target_lookup': {
                            'source_id': 'db_org',
                            'schema': 'public',
                            'table': 'wide_org',
                            'match_columns': ['org_code'],
                            'key_columns': ['org_code'],
                        },
                    },
                    'reason': 'wide_finance.org_id 与 wide_org.org_code 哈希重合',
                },
                {
                    'name': 'hallucinated_zero_overlap',
                    'display_name': '臆造无重合边',
                    'source_concept': 'metric',
                    'target_concept': 'organization',
                    'relation_role': 'association',
                    'mapping': {
                        'source_id': 'db_fin',
                        'schema': 'public',
                        'table': 'wide_finance',
                        'source_key_columns': ['metric_id'],
                        'target_key_columns': ['metric_id'],
                        'target_lookup': {
                            'source_id': 'db_org',
                            'schema': 'public',
                            'table': 'wide_org',
                            'match_columns': ['org_code'],
                            'key_columns': ['org_code'],
                        },
                    },
                    'reason': 'LLM 臆造测试',
                },
            ],
            'pitfall_resolutions': [
                {
                    'code': 'P05',
                    'action': 'set_virtual',
                    'targets': ['repoffice_member'],
                    'reason': '演示虚拟概念下沉为 SQL 按需查询',
                }
            ],
            'rationale': '统一多分支本体并验证跨分支关系',
        }

        import auto_data_graph.runtime.llm_transport as llm_transport

        def fake_request_completion(model, budget, transport, key, payload):
            transport.calls += 1
            return {
                'choices': [{'message': {'content': json.dumps(mock_plan, ensure_ascii=False)}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 512, 'completion_tokens': 256},
            }

        monkeypatch.setattr(llm_transport, 'request_completion', fake_request_completion)

        unified_spec, report = run_ontology_merge(
            [('extract_1', spec_b1, dos_b1), ('extract_2', spec_b2, dos_b2)],
            config=cfg,
            name='UnifiedEnterpriseOntology',
            purpose='分析经营指标与归属组织',
            adapters=adapters,
            tables=tables,
            api_key='sk-fake-test-key',
        )

        assert report['status'] == 'agent_merged'
        assert report['model_calls'] == 1
        assert report['token_usage'] == {'prompt_tokens': 512, 'completion_tokens': 256}

        # Real cross-branch relation survived empirical check; hallucinated relation rejected Fail-Closed!
        rel_names = {r.name for r in unified_spec.relations}
        assert 'measured_by_org' in rel_names
        assert 'hallucinated_zero_overlap' not in rel_names
        assert any(
            rej['relation'] == 'hallucinated_zero_overlap' and rej['reason'] == 'insufficient_empirical_overlap'
            for rej in report['rejected_cross_branch_relations']
        )

        # Virtual concept preserved in OntologySpec, omitted from materialized graph nodes
        member_concept = next(c for c in unified_spec.concepts if c.name == 'repoffice_member')
        assert member_concept.materialization_mode == 'virtual'

        # Materialize unified spec with zero LLM calls and verify cross-branch edges actually exist!
        from auto_data_graph.ontology.compiler import ontology_to_draft

        draft = ontology_to_draft(unified_spec, draft_id='merged_final', only_materialized=True)
        res = execute_draft(draft, [s_ex, s_fin, s_org], tables)
        assert res['passed'] is True
        node_types = {n['type'] for n in res['graph']['nodes']}
        assert node_types == {'metric', 'organization'}
        assert 'repoffice_member' not in node_types  # virtual concept not materialized
        assert len(res['graph']['nodes']) == 4  # 2 metrics + 2 orgs
        cross_edges = [e for e in res['graph']['edges'] if e['type'] == 'measured_by_org']
        assert len(cross_edges) == 2
    finally:
        s_ex.close()
        s_fin.close()
        s_org.close()


# ---------------------------------------------------------------------------
# 5. ontology_merge_only_units routing (skip branch instance materialization)
# ---------------------------------------------------------------------------

def test_ontology_merge_only_units_routing():
    wf = WorkflowConfig(
        enabled=True,
        units=[
            WorkflowUnitConfig(unit_id='u1', source_ids=['s1']),
            WorkflowUnitConfig(unit_id='u2', source_ids=['s1']),
            WorkflowUnitConfig(unit_id='u3', source_ids=['s1']),
            WorkflowUnitConfig(unit_id='u4', source_ids=['s1']),
        ],
        merge_nodes=[
            WorkflowMergeNodeConfig(node_id='m_ont', merge_mode='ontology_merge'),
            WorkflowMergeNodeConfig(node_id='m_legacy', merge_mode='overlap_review'),
        ],
        edges=[
            WorkflowEdgeConfig(edge_id='e1', source='u1', target='m_ont'),
            WorkflowEdgeConfig(edge_id='e2', source='u2', target='m_ont'),
            WorkflowEdgeConfig(edge_id='e3', source='u3', target='m_legacy'),
            WorkflowEdgeConfig(edge_id='e4', source='u4', target='output'),
            WorkflowEdgeConfig(edge_id='e5', source='m_ont', target='output'),
            WorkflowEdgeConfig(edge_id='e6', source='m_legacy', target='output'),
        ],
    )
    plan = resolve_workflow_plan(wf)
    assert ontology_merge_only_units(wf, plan) == {'u1', 'u2'}


# ---------------------------------------------------------------------------
# 6. End-to-end real GraphWorkspace structure-mode branch capture + checkpoint
#    + evidence_refs materialization + publish_premerged_graph sync
# ---------------------------------------------------------------------------

def test_real_workspace_structure_branch_capture_checkpoint_and_merge_e2e(tmp_path: Path):
    """Reproduces the real worker structure-mode output layout (structure_publications & DraftRecord)."""
    from auto_data_graph.construction.access import access_fingerprint
    from auto_data_graph.construction.checkpoints import commit_checkpoint, load_checkpoint
    from auto_data_graph.construction.structure import publish_structure, save_structure_check
    from auto_data_graph.construction.workflow import publish_premerged_graph
    from auto_data_graph.construction.workspace import GraphWorkspace, read_internal_yaml
    from auto_data_graph.ontology.workflow_merge import capture_branch_ontology_contributor
    from auto_data_graph.runtime.config import FusionPolicyConfig

    cfg, _, _ = _build_three_table_fixture(tmp_path)
    cfg = cfg.model_copy(update={
        'fusion_policy': FusionPolicyConfig(label_conflict_policy='retain_variants'),
    })

    s_ex = _open_csv(Path(cfg.sources[0].path), 'excel_1', 'excel_bridge')
    s_fin = _open_csv(Path(cfg.sources[1].path), 'db_fin', 'wide_finance')
    s_org = _open_csv(Path(cfg.sources[2].path), 'db_org', 'wide_org')
    try:
        all_tables = s_ex.describe() + s_fin.describe() + s_org.describe()
    finally:
        s_ex.close()
        s_fin.close()
        s_org.close()

    # Branch 1: real structure-mode publication (publish_structure writes structure_publications, NO current_graph!)
    unit1_out = tmp_path / 'run_out' / 'units' / 'extract_1'
    unit1_cfg = cfg.model_copy(update={'output_dir': str(unit1_out), 'construction_target': 'structure'})
    ws1 = GraphWorkspace(unit1_out / 'construction', 'ctx_branch_1')
    ws1.issue_evidence('table_catalog', details={'table': 'excel_bridge'}, ref='e1')
    draft1 = GraphDraft(
        draft_id='b1_metrics',
        purpose='Branch 1 structure discovery',
        evidence_refs=['e1'],
        entities=[
            EntityDefinition(
                type='report_item',
                display_name='报表指标',
                description='Branch 1 metric',
                key_names=['code'],
                identity_scope='global',
                identity_domain='enterprise_kpi',
                identity_evidence_refs=['e1'],
                mappings=[
                    EntityMapping(
                        source_id='excel_1', schema='public', table='excel_bridge',
                        key_columns=['kpi_code'], label_column='kpi_name',
                    ),
                    EntityMapping(
                        source_id='db_fin', schema='public', table='wide_finance',
                        key_columns=['metric_id'], label_column='metric_name',
                    ),
                ],
            )
        ],
        relations=[],
    )
    ws1.save_draft(draft1)
    chk = save_structure_check(ws1, 'b1_metrics', all_tables, access=access_fingerprint(unit1_cfg))
    assert chk['passed'] is True
    pub = publish_structure(ws1, 'b1_metrics', access=access_fingerprint(unit1_cfg))
    assert pub['status'] == 'ok'
    # Confirm manifest has NO current_graph (exact reproduction of structure-mode worker output)
    m1 = read_internal_yaml(unit1_out / 'construction' / 'manifest.yaml')
    assert not m1.get('current_graph')
    assert 'b1_metrics' in m1.get('structure_publications', {})

    # Branch 2: saved DraftRecord only (simulating completed_with_gaps before publish_structure)
    unit2_out = tmp_path / 'run_out' / 'units' / 'extract_2'
    unit2_cfg = cfg.model_copy(update={'output_dir': str(unit2_out), 'construction_target': 'structure'})
    ws2 = GraphWorkspace(unit2_out / 'construction', 'ctx_branch_2')
    ws2.issue_evidence('table_catalog', details={'table': 'wide_org'}, ref='e2')
    draft2 = GraphDraft(
        draft_id='b2_orgs',
        purpose='Branch 2 structure discovery',
        evidence_refs=['e2'],
        entities=[
            EntityDefinition(
                type='metric',
                display_name='经营指标',
                description='Branch 2 metric on shared bridge',
                key_names=['code'],
                mappings=[
                    EntityMapping(
                        source_id='excel_1', schema='public', table='excel_bridge',
                        key_columns=['kpi_code'], label_column='kpi_name',
                    ),
                ],
            ),
            EntityDefinition(
                type='organization',
                display_name='组织架构',
                description='Branch 2 org',
                key_names=['org_code'],
                mappings=[
                    EntityMapping(
                        source_id='db_org', schema='public', table='wide_org',
                        key_columns=['org_code'], label_column='org_name',
                    ),
                ],
            ),
        ],
        relations=[],
    )
    ws2.save_draft(draft2)

    # Capture both branch contributors (previously returned None -> workflow_unit_publication_missing!)
    contrib1 = capture_branch_ontology_contributor(unit1_out, 'extract_1', unit1_cfg)
    contrib2 = capture_branch_ontology_contributor(unit2_out, 'extract_2', unit2_cfg)
    assert contrib1 is not None and contrib2 is not None
    assert contrib1['graph']['access_fingerprint'] == access_fingerprint(unit1_cfg)
    assert 'e1' in contrib1['evidence_records']
    assert (unit1_out / 'branch_ontology.yaml').is_file()
    assert (unit1_out / 'branch_dossier.json').is_file()

    # Verify commit_checkpoint & load_checkpoint round-trip cleanly on structure-mode contributors
    rid = 'run_' + 'a' * 24
    cp1 = commit_checkpoint(
        cfg.output_dir, rid, 'extract_1', contrib1,
        input_digest='d1', status='completed', graph_kind='node_delta',
    )
    cp2 = commit_checkpoint(
        cfg.output_dir, rid, 'extract_2', contrib2,
        input_digest='d2', status='completed_with_gaps', graph_kind='node_delta',
    )
    reloaded1 = load_checkpoint(cfg.output_dir, cp1)
    reloaded2 = load_checkpoint(cfg.output_dir, cp2)
    assert reloaded1['contributor_id'] == 'extract_1'
    assert reloaded2['contributor_id'] == 'extract_2'

    # Execute ontology_merge using reloaded checkpoints + unit_dirs (exact single-node resume path!)
    mnode = WorkflowMergeNodeConfig(node_id='merge_1', label='本体融合', merge_mode='ontology_merge')
    graph, report, did_materialize = execute_ontology_merge_node(
        'proj_e2e',
        cfg,
        mnode,
        [reloaded1, reloaded2],
        output_dir=cfg.output_dir,
        unit_dirs={'extract_1': unit1_out, 'extract_2': unit2_out},
    )
    assert did_materialize is True
    assert report['materialization']['passed'] is True
    assert report['materialization']['llm_calls'] == 0
    # 2 unified metrics (KPI_001/1 auto-normalized!) + 2 organizations = 4 nodes
    assert len(graph['nodes']) == 4

    # Final publish_premerged_graph preserves workflow_merge ontology & syncs graph version
    summary = publish_premerged_graph(
        cfg.output_dir,
        cfg,
        merged=graph,
        included_units=['extract_1', 'extract_2'],
        skipped_units=[],
        unit_attempts={'extract_1': rid, 'extract_2': rid},
        mode='dag_merge',
        project_id='proj_e2e',
    )
    assert summary['nodes'] == 4

    store = OntologyStore(ontology_db_path(Path(cfg.output_dir)))
    active = store.get_active('proj_e2e')
    assert active is not None
    assert active.origin == 'workflow_merge'
    root_manifest = read_internal_yaml(Path(cfg.output_dir) / 'construction' / 'manifest.yaml')
    assert active.materialized_graph_version == root_manifest['current_graph']['version_id']
    # No spurious duplicate 'default' ontology record created
    assert store.list_versions('default') == []


# ---------------------------------------------------------------------------
# 7. Exact reproduction of 254+ metadata_column measure mappings (>128),
#    180 relations (>128), >100-char names, mixed mapping_kind, and
#    Merge Agent resilient plan parsing
# ---------------------------------------------------------------------------

def test_large_scale_measure_column_mappings_and_high_relation_count_compile(tmp_path: Path):
    """Reproduces the real-world 254-column merged `measure` concept & >128 relations."""
    from auto_data_graph.ontology.compiler import ontology_to_draft

    # Build 4 branches contributing 300 unique metadata_column mappings to `measure`
    # plus 160 relations across concepts and >32 surface_names
    branches = []
    for b_idx in range(4):
        bid = f'extract_{b_idx + 1}'
        c_names = [f'dim_{b_idx}_{k}' for k in range(5)]
        concepts = [
            OntologyConcept(
                name='measure',
                display_name='度量指标',
                key_names=['source_id', 'schema', 'table', 'column'],
                surface_names=[f'度量别名_{b_idx}_{k}' for k in range(12)],
            ),
            *[
                OntologyConcept(
                    name=cn,
                    display_name=f'维度_{b_idx}_{k}',
                    key_names=['code'],
                    identity_scope='scoped',
                    identity_context_keys=['code'],
                )
                for k, cn in enumerate(c_names)
            ],
        ]
        mappings = [
            OntologyMapping(
                target_kind='metadata_column',
                target_id='measure',
                source_id='gauss_1',
                schema='public',
                table=f'fact_wide_{b_idx}',
                mapping_kind='metadata_column',
                column=f'col_metric_{b_idx}_{m_i}',
                label=f'指标列_{b_idx}_{m_i}',
                evidence_refs=['e1'],
            )
            for m_i in range(75)  # 4 * 75 = 300 > 254 > 128!
        ]
        # Also inject 1 conflicting row mapping on branch 1 to ensure mixed_entity_identity_origins never crashes
        if b_idx == 1:
            mappings.append(
                OntologyMapping(
                    target_kind='entity',
                    target_id='measure',
                    source_id='gauss_1',
                    schema='public',
                    table='fact_wide_1',
                    mapping_kind='row',
                    key_columns=['col_metric_1_0'],
                )
            )
        for cn in c_names:
            mappings.append(
                OntologyMapping(
                    target_kind='entity',
                    target_id=cn,
                    source_id='gauss_1',
                    schema='public',
                    table=f'fact_wide_{b_idx}',
                    key_columns=['code'],
                )
            )
        relations = []
        for r_i in range(42):  # 4 * 42 = 168 > 128!
            src = c_names[r_i % len(c_names)]
            dst = c_names[(r_i + 1) % len(c_names)]
            rname = f'very_long_enterprise_relation_segment_name_{b_idx}_{r_i}_' + ('x' * 55)
            relations.append(
                OntologyRelation(
                    name=rname,
                    source_concept=src,
                    target_concept=dst,
                    relation_role='association',
                )
            )
            mappings.append(
                OntologyMapping(
                    target_kind='relation',
                    target_id=rname,
                    source_id='gauss_1',
                    schema='public',
                    table=f'fact_wide_{b_idx}',
                    source_key_columns=['code'],
                    target_key_columns=['code'],
                )
            )
        spec = OntologySpec(
            name=f'{bid}_ontology',
            concepts=concepts,
            relations=relations,
            mappings=mappings,
            evidence_refs=['e1'],
        )
        dossier = build_branch_dossier(bid, spec)
        branches.append((bid, spec, dossier))

    unified_spec, report = run_ontology_merge(branches, name='EnterpriseUnified')
    measure_maps = [m for m in unified_spec.mappings if m.target_id == 'measure']
    assert len(measure_maps) == 300
    assert len(unified_spec.relations) == 168

    # Compiling to GraphDraft MUST succeed with 300 mappings on `measure` and 168 relations!
    draft = ontology_to_draft(unified_spec, draft_id='enterprise_v1', only_materialized=True)
    measure_ent = next(e for e in draft.entities if e.type == 'measure')
    assert len(measure_ent.mappings) == 300
    assert len(draft.relations) == 168
    assert len(measure_ent.surface_names) == 48  # > 32 old cap!


def test_merge_agent_resilient_plan_parser_tolerates_aliases_and_isolates_bad_items(tmp_path: Path, monkeypatch):
    """LLM responses in json_object mode with extra/alias keys or 1 bad item must not trigger full fallback."""
    cfg, spec_b1, spec_b2 = _build_three_table_fixture(tmp_path)
    cfg = cfg.model_copy(update={
        'model': ModelConfig(
            mode='in_environment',
            base_url='https://llm.internal/v1',
            model='qwen-test',
            api_key_env='TEST_MERGE_KEY',
            response_format='json_object',
            max_calls=2,
        )
    })

    s_ex = _open_csv(Path(cfg.sources[0].path), 'excel_1', 'excel_bridge')
    s_fin = _open_csv(Path(cfg.sources[1].path), 'db_fin', 'wide_finance')
    s_org = _open_csv(Path(cfg.sources[2].path), 'db_org', 'wide_org')
    try:
        adapters = {'excel_1': s_ex, 'db_fin': s_fin, 'db_org': s_org}
        tables = s_ex.describe() + s_fin.describe() + s_org.describe()
        dos_b1 = build_branch_dossier('extract_1', spec_b1, adapters=adapters, tables=tables)
        dos_b2 = build_branch_dossier('extract_2', spec_b2, adapters=adapters, tables=tables)

        # Simulate realistic json_object output with:
        # - extra top-level key (`notes`)
        # - alias keys (`branch`/`concept`, `schema_name`, `target_key_columns` inside target_lookup)
        # - 1 invalid pitfall action that should be dropped cleanly without losing valid merges!
        noisy_llm_plan = {
            'notes': 'extra commentary field that StrictModel alone would reject',
            'concept_merges': [
                {
                    'target_name': 'metric',
                    'display_name': '经营指标',
                    'members': [
                        {'branch': 'extract_1', 'concept': 'report_item', 'confidence': 0.98},
                        {'branch': 'extract_2', 'concept': 'metric'},
                    ],
                    'key_names': ['code'],
                    'extra_note': 'ignored cleanly',
                }
            ],
            'cross_branch_relations': [
                {
                    'name': 'measured_by_org',
                    'display_name': '归属组织',
                    'source_concept': 'metric',
                    'target_concept': 'organization',
                    'mapping': {
                        'source_id': 'db_fin',
                        'schema_name': 'public',
                        'table': 'wide_finance',
                        'source_key_columns': ['metric_id'],
                        'target_key_columns': ['org_id'],
                        'target_lookup': {
                            'source_id': 'db_org',
                            'schema_name': 'public',
                            'table': 'wide_org',
                            'match_columns': ['org_code'],
                            'target_key_columns': ['org_code'],
                        },
                    },
                }
            ],
            'pitfall_resolutions': [
                {'code': 'P99', 'action': 'bogus_unsupported_action', 'targets': ['metric']},
            ],
            'rationale': 'Resilient parse test',
        }

        import auto_data_graph.runtime.llm_transport as llm_transport

        def fake_request_completion(model, budget, transport, key, payload):
            transport.calls += 1
            return {
                'choices': [{'message': {'content': json.dumps(noisy_llm_plan, ensure_ascii=False)}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 300, 'completion_tokens': 150},
            }

        monkeypatch.setattr(llm_transport, 'request_completion', fake_request_completion)

        unified_spec, report = run_ontology_merge(
            [('extract_1', spec_b1, dos_b1), ('extract_2', spec_b2, dos_b2)],
            config=cfg,
            name='ResilientUnified',
            adapters=adapters,
            tables=tables,
            api_key='sk-fake',
        )
        assert report['status'] == 'agent_merged'
        assert any(r.name == 'measured_by_org' for r in unified_spec.relations)
        assert report.get('dropped_plan_items')
        assert any('pitfall_resolutions[0]' in d['path'] for d in report['dropped_plan_items'])
    finally:
        s_ex.close()
        s_fin.close()
        s_org.close()


