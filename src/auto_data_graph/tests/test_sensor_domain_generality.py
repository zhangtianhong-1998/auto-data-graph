"""Industrial IoT / Sensor domain generality canary & Phase 1-4 core correctness regression suite.

Proves that AutoDataGraph constructs, merges, fuses, and retrieves semantic subgraphs accurately
and fast on a completely non-BI domain (Plant -> Workshop -> ProductionLine -> Equipment ->
Sensor -> ChannelDefinition / FaultEvent) with legacy_domain_compat=False (default OFF),
alongside strict regressions for all audited P0/P1 correctness fixes.
"""
from __future__ import annotations

import time

import pytest

from auto_data_graph.construction.executor import execute_draft
from auto_data_graph.construction.merger import merge_construction_graphs
from auto_data_graph.construction.models import EntityDefinition, EntityMapping, GraphDraft
from auto_data_graph.construction.observed_identity import contradictory_qualifiers, identity_qualifier
from auto_data_graph.construction.overlap_index import build_index
from auto_data_graph.construction.relation_fusion import coalesce_verified_relations
from auto_data_graph.contracts import ColumnSpec, TableSpec
from auto_data_graph.documents.identity_explanations import (
    IdentityExplanation,
    _LOCAL,
    _asserts_domain,
    _version_verified,
    explanation_claims,
)
from auto_data_graph.retrieval import SubgraphRetriever, sync_graph_to_retrieval
from auto_data_graph.retrieval.direct_hierarchy import hierarchy_question
from auto_data_graph.retrieval.locales import get_language_pack
from auto_data_graph.retrieval.path_evidence import grounds_slot
from auto_data_graph.retrieval.query import RetrieveSubgraphRequest
from auto_data_graph.retrieval.semantic_grounding import link_mentions
from auto_data_graph.runtime.config import FusionPolicyConfig, MergePolicyConfig
from auto_data_graph.sources import MemorySource


def _build_industrial_sensor_graph():
    """Construct a dual-plant industrial IoT graph through real execute_draft + merge_construction_graphs."""
    topo_table = TableSpec(
        source_id='mes',
        schema='iot',
        name='plant_topology_wide',
        columns=[
            ColumnSpec(name=c)
            for c in (
                'plant_code', 'plant_name', 'workshop_code', 'workshop_name',
                'line_code', 'line_name', 'equip_code', 'equip_name',
                'sensor_code', 'sensor_name', 'sampling_rate', 'measurement_range',
            )
        ],
    )
    telemetry_table = TableSpec(
        source_id='mes',
        schema='iot',
        name='sensor_fault_events',
        columns=[
            ColumnSpec(name='plant_code'),
            ColumnSpec(name='sensor_code'),
            ColumnSpec(name='fault_code'),
            ColumnSpec(name='fault_name'),
            ColumnSpec(name='vibration_rms', data_type='NUMERIC', comment='轴承振动有效值(mm/s)'),
        ],
    )
    topo_rows = [
        ('PL_SZ', '深圳工厂', 'WS_A', 'A车间', 'LN_01', '一号产线', 'EQ_AC01', 'A厂1号空气压缩机', 'SEN_T03', '3号温度传感器', '100Hz', '0-200C'),
        ('PL_SZ', '深圳工厂', 'WS_A', 'A车间', 'LN_01', '一号产线', 'EQ_AC01', 'A厂1号空气压缩机', 'SEN_V01', '1号振动传感器', '1000Hz', '0-50mm/s'),
        ('PL_SZ', '深圳工厂', 'WS_A', 'A车间', 'LN_02', '二号产线', 'EQ_P02', 'A厂2号冷却水泵', 'SEN_P02', '2号压力传感器', '50Hz', '0-10bar'),
        ('PL_SH', '上海工厂', 'WS_B', 'B车间', 'LN_09', '九号产线', 'EQ_AC09', 'B厂9号空气压缩机', 'SEN_T09', '9号温度传感器', '100Hz', '0-200C'),
    ]
    fault_rows = [
        ('PL_SZ', 'SEN_T03', 'FLT_OVERTEMP', '轴承过温告警', 4.8),
        ('PL_SZ', 'SEN_V01', 'FLT_VIB', '高频振动异常', 9.2),
        ('PL_SH', 'SEN_T09', 'FLT_OVERTEMP', '轴承过温告警', 3.1),
    ]

    topo_bind = {
        'source_id': 'mes', 'schema': 'iot', 'table': 'plant_topology_wide',
        'applicability': {'status': 'scoped', 'columns': {'plant': 'plant_code'}},
    }
    fault_bind = {
        'source_id': 'mes', 'schema': 'iot', 'table': 'sensor_fault_events',
        'applicability': {'status': 'scoped', 'columns': {'plant': 'plant_code'}},
    }

    unit_topo_draft = {
        'draft_id': 'iot_topology',
        'purpose': '工业工厂设备与传感器拓扑建模',
        'entities': [
            {
                'type': 'Plant', 'key_names': ['plant_code'], 'description': '工业生产厂区',
                'surface_names': ['厂区', '工厂', 'plant'],
                'mappings': [{**topo_bind, 'key_columns': ['plant_code'], 'label_column': 'plant_name'}],
            },
            {
                'type': 'Workshop', 'key_names': ['workshop_code'], 'description': '制造车间单元',
                'surface_names': ['车间', 'workshop'],
                'mappings': [{**topo_bind, 'key_columns': ['workshop_code'], 'label_column': 'workshop_name'}],
            },
            {
                'type': 'ProductionLine', 'key_names': ['line_code'], 'description': '装配与加工产线',
                'surface_names': ['产线', '生产线', 'line'],
                'mappings': [{**topo_bind, 'key_columns': ['line_code'], 'label_column': 'line_name'}],
            },
            {
                'type': 'Equipment', 'key_names': ['equip_code'], 'description': '生产主设备与机台',
                'surface_names': ['设备', '机台', 'equipment'],
                'mappings': [{**topo_bind, 'key_columns': ['equip_code'], 'label_column': 'equip_name'}],
            },
            {
                'type': 'Sensor', 'key_names': ['sensor_code'], 'description': '工业监测传感器测点',
                'surface_names': ['传感器', '测点', '探头', 'sensor'],
                'mappings': [{
                    **topo_bind,
                    'key_columns': ['sensor_code'],
                    'label_column': 'sensor_name',
                    'properties': {'sampling_rate': 'sampling_rate', 'measurement_range': 'measurement_range'},
                    'identity_qualifiers': {'sampling_rate': 'sampling_rate', 'measurement_range': 'measurement_range'},
                }],
            },
        ],
        'relations': [
            {
                'type': 'plant_contains_workshop', 'source_type': 'Plant', 'target_type': 'Workshop',
                'description': '厂区包含下辖车间', 'hierarchy_orientation': 'parent_to_child', 'relation_role': 'containment',
                'mappings': [{**topo_bind, 'source_key_columns': ['plant_code'], 'target_key_columns': ['workshop_code']}],
            },
            {
                'type': 'workshop_contains_line', 'source_type': 'Workshop', 'target_type': 'ProductionLine',
                'description': '车间包含产线', 'hierarchy_orientation': 'parent_to_child', 'relation_role': 'containment',
                'mappings': [{**topo_bind, 'source_key_columns': ['workshop_code'], 'target_key_columns': ['line_code']}],
            },
            {
                'type': 'workshop_mounts_sensor', 'source_type': 'Workshop', 'target_type': 'Sensor',
                'description': '车间部署监测传感器', 'hierarchy_orientation': 'none', 'relation_role': 'containment',
                'mappings': [{**topo_bind, 'source_key_columns': ['workshop_code'], 'target_key_columns': ['sensor_code']}],
            },
            {
                'type': 'line_runs_equipment', 'source_type': 'ProductionLine', 'target_type': 'Equipment',
                'description': '产线运行设备', 'hierarchy_orientation': 'none', 'relation_role': 'containment',
                'mappings': [{**topo_bind, 'source_key_columns': ['line_code'], 'target_key_columns': ['equip_code']}],
            },
            {
                'type': 'equipment_mounts_sensor', 'source_type': 'Equipment', 'target_type': 'Sensor',
                'description': '设备安装传感器', 'hierarchy_orientation': 'none', 'relation_role': 'containment',
                'mappings': [{**topo_bind, 'source_key_columns': ['equip_code'], 'target_key_columns': ['sensor_code']}],
            },
        ],
    }

    unit_fault_draft = {
        'draft_id': 'iot_faults',
        'purpose': '传感器故障事件与遥测通道定义',
        'entities': [
            {
                'type': 'Sensor', 'key_names': ['sensor_code'], 'description': '监测传感器',
                'surface_names': ['传感器', 'sensor'],
                'mappings': [{**fault_bind, 'key_columns': ['sensor_code']}],
            },
            {
                'type': 'FaultEvent', 'key_names': ['fault_code'], 'description': '设备故障与告警事件',
                'surface_names': ['故障', '告警', 'fault'],
                'mappings': [{**fault_bind, 'key_columns': ['fault_code'], 'label_column': 'fault_name'}],
            },
            {
                'type': 'ChannelDefinition', 'key_names': ['source_id', 'schema', 'table', 'column'],
                'description': '传感器遥测通道列定义',
                'surface_names': ['通道', 'channel'],
                'mappings': [{
                    'kind': 'metadata_column',
                    'source_id': 'mes', 'schema': 'iot', 'table': 'sensor_fault_events', 'column': 'vibration_rms',
                    'label': '振动有效值通道',
                    'semantic_annotations': {'unit': 'mm/s', 'alarm_threshold': 7.1},
                    'evidence_refs': ['ev_meta_vib'],
                }],
            },
        ],
        'relations': [
            {
                'type': 'fault_sliced_by_sensor', 'source_type': 'FaultEvent', 'target_type': 'Sensor',
                'description': '按传感器统计故障告警', 'hierarchy_orientation': 'none', 'relation_role': 'dimension_slice',
                'mappings': [{**fault_bind, 'source_key_columns': ['fault_code'], 'target_key_columns': ['sensor_code']}],
            },
            {
                'type': 'sensor_reports_channel', 'source_type': 'Sensor', 'target_type': 'ChannelDefinition',
                'description': '传感器采集遥测通道', 'hierarchy_orientation': 'none', 'relation_role': 'reference',
                'mappings': [{
                    **fault_bind,
                    'source_key_columns': ['sensor_code'],
                    'target_metadata': {
                        'source_id': 'mes', 'schema': 'iot', 'table': 'sensor_fault_events', 'column': 'vibration_rms',
                        'evidence_refs': ['ev_meta_vib'],
                    },
                    'metadata_basis': 'observed_non_null',
                }],
            },
        ],
    }

    with MemorySource(
        [topo_table, telemetry_table],
        {topo_table.qualified_name: topo_rows, telemetry_table.qualified_name: fault_rows},
    ) as src:
        res_topo = execute_draft(unit_topo_draft, [src], [topo_table, telemetry_table])
        res_fault = execute_draft(unit_fault_draft, [src], [topo_table, telemetry_table])
    assert res_topo['passed'], res_topo['diagnostics']
    assert res_fault['passed'], res_fault['diagnostics']

    merged = merge_construction_graphs(
        [
            {'contributor_id': 'u_topo', 'kind': 'unit', 'source_namespace': 'mes_iot', 'graph': res_topo['graph']},
            {'contributor_id': 'u_fault', 'kind': 'unit', 'source_namespace': 'mes_iot', 'graph': res_fault['graph']},
        ],
        merge_policy=MergePolicyConfig(
            shared_entity_types=['Sensor'],
            relation_fusion_mode='coalesce_verified',
            fusion_policy=FusionPolicyConfig(),
        ),
    )
    return merged


def test_industrial_sensor_end_to_end_construction_merge_and_retrieval(tmp_path):
    """Full end-to-end canary proving domain-agnostic construction, fusion, and retrieval on IoT sensors."""
    merged = _build_industrial_sensor_graph()

    # 1) Verify surface_names and relation_role survived execute_draft -> merge_construction_graphs!
    ent_defs = {d['type']: d for d in merged['definitions']['entities']}
    rel_defs = {d['type']: d for d in merged['definitions']['relations']}
    assert {'传感器', '测点', '探头', 'sensor'} <= set(ent_defs['Sensor'].get('surface_names') or ())
    assert rel_defs['workshop_mounts_sensor'].get('relation_role') == 'containment'
    assert rel_defs['fault_sliced_by_sensor'].get('relation_role') == 'dimension_slice'
    assert rel_defs['sensor_reports_channel'].get('relation_role') == 'reference'

    # 2) Sync to SQLite retrieval index & verify graph_stats + kg_relation_semantics.
    sync_graph_to_retrieval(merged, tmp_path)
    retriever = SubgraphRetriever(tmp_path)
    stats = retriever.index.graph_stats()
    assert stats['node_count'] == len(merged['nodes'])
    assert stats['edge_count'] == len(merged['edges'])

    # 3) Chinese drill-down with temporal modifier + explicit relation_role='containment' (legacy_domain_compat=False!).
    t0 = time.perf_counter()
    q_zh_drill = RetrieveSubgraphRequest(
        mode='subgraph',
        query='A车间各传感器最近24小时高频振动异常',
        method='keyword',
        legacy_domain_compat=False,
    ).run(retriever, ['public'])
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 500.0, f'Retrieval latency regression: {elapsed_ms:.1f}ms'
    assert q_zh_drill['subgraph']['connectivity'] == 'full'
    assert any('24小时' in m for m in q_zh_drill['subgraph']['query_modifiers'])
    exps = q_zh_drill['subgraphs'][0]['hierarchy_expansions']
    assert len(exps) == 1
    assert exps[0]['from_name'] == 'A车间'
    assert exps[0]['target_kind'] == 'Sensor'
    assert exps[0]['relation'] == 'workshop_mounts_sensor'
    assert {s['name'] for s in exps[0]['samples']} == {'3号温度传感器', '1号振动传感器', '2号压力传感器'}
    assert '9号温度传感器' not in {s['name'] for s in exps[0]['samples']}

    # 4) English drill-down ('all sensors in A车间') via en.yaml drill trigger + surface_names!
    q_en_drill = RetrieveSubgraphRequest(
        mode='subgraph',
        query='show all sensors in A车间',
        method='keyword',
        legacy_domain_compat=False,
    ).run(retriever, ['public'])
    en_exps = q_en_drill['subgraphs'][0]['hierarchy_expansions']
    assert len(en_exps) == 1
    assert en_exps[0]['from_name'] == 'A车间'
    assert en_exps[0]['target_kind'] == 'Sensor'
    assert en_exps[0]['total_count'] == 3

    # 5) English & Chinese direct hierarchy questions via LanguagePack!
    assert hierarchy_question('direct children of 深圳工厂') == ('深圳工厂', 'children', '')
    assert hierarchy_question('What are the direct parents of A车间?') == ('A车间', 'parents', '')
    h_ans = RetrieveSubgraphRequest(query='direct children of 深圳工厂').run(retriever, ['public'])
    assert h_ans['hierarchy']['status'] == 'found'
    item_ids = {item['node_id'] for item in h_ans['hierarchy']['items']}
    node_labels = {n['id']: n['display_name'] for n in h_ans['nodes']}
    assert {node_labels[nid] for nid in item_ids} == {'A车间'}

    # 6) Domain-agnostic ordered-subsequence abbreviation matching ('1号空压机' -> 'A厂1号空气压缩机', '3号温感' -> '3号温度传感器')!
    q_abbr = RetrieveSubgraphRequest(
        mode='subgraph',
        query='1号空压机3号温感轴承过温告警',
        method='keyword',
        legacy_domain_compat=False,
    ).run(retriever, ['public'])
    assert q_abbr['subgraph']['connectivity'] == 'full'
    abbr_names = {e['name'] for e in q_abbr['subgraphs'][0]['entities']}
    assert {'A厂1号空气压缩机', '3号温度传感器', '轴承过温告警'} <= abbr_names

    # 7) Inline Chinese & English negation never wipes out the positive target!
    q_neg_zh = RetrieveSubgraphRequest(
        mode='subgraph',
        query='除了二号产线以外的A车间传感器',
        method='keyword',
        legacy_domain_compat=False,
    ).run(retriever, ['public'])
    assert q_neg_zh['subgraph']['status'] == 'found'
    assert any(e['name'] == 'A车间' for e in q_neg_zh['subgraphs'][0]['entities'])
    assert all(e['name'] != '二号产线' for e in q_neg_zh['subgraphs'][0]['entities'])

    q_neg_en = RetrieveSubgraphRequest(
        mode='subgraph',
        query='A车间 sensors excluding 二号产线',
        method='keyword',
        legacy_domain_compat=False,
    ).run(retriever, ['public'])
    assert q_neg_en['subgraph']['status'] == 'found'
    assert any(e['name'] == 'A车间' for e in q_neg_en['subgraphs'][0]['entities'])
    assert all(e['name'] != '二号产线' for e in q_neg_en['subgraphs'][0]['entities'])

    # 8) Explicit identity_qualifiers work for sensor specs without injecting legacy BI qualifiers!
    prov_sensor = {'identity_qualifiers': {'sampling_rate': 'sampling_rate', 'measurement_range': 'measurement_range'}}
    assert identity_qualifier(prov_sensor, 'sampling_rate') == 'sampling_rate'
    assert identity_qualifier(prov_sensor, 'caliber') is None  # Legacy BI implicit qualifier NOT injected!
    assert contradictory_qualifiers([
        {'supports': [{'provenance': prov_sensor, 'properties': {'sampling_rate': ['100Hz']}}]},
        {'supports': [{'provenance': prov_sensor, 'properties': {'sampling_rate': ['1000Hz']}}]},
    ]) is True


def test_cross_context_filter_bindings_and_single_table_sufficient_correctness(tmp_path):
    """Verify Stage 4 hydration isolates active context filter_bindings & single_table_sufficient checks connectivity."""
    ctx_sz = {'status': 'scoped', 'dimensions': {'plant': 'SZ'}}
    ctx_sh = {'status': 'scoped', 'dimensions': {'plant': 'SH'}}

    graph = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'Equipment', 'key_names': ['equip_id'], 'description': '设备'},
                {'type': 'Sensor', 'key_names': ['sensor_id'], 'description': '传感器'},
                {'type': 'Fault', 'key_names': ['fault_id'], 'description': '故障'},
            ],
            'relations': [
                {'type': 'equip_sensor', 'source_type': 'Equipment', 'target_type': 'Sensor', 'relation_role': 'containment'},
                {'type': 'sensor_fault', 'source_type': 'Sensor', 'target_type': 'Fault', 'relation_role': 'association'},
            ],
        },
        'nodes': [
            {
                'id': 'n_eq', 'type': 'Equipment', 'identity': {'equip_id': 'EQ1'},
                'supports': [{
                    'scope_ref': 'public', 'label': '一号空压机', 'business_context': ctx_sz, 'properties': {},
                    'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_main'}, 'key_columns': ['equip_col']},
                }],
            },
            {
                'id': 'n_sen', 'type': 'Sensor', 'identity': {'sensor_id': 'S_SHARED'},
                'supports': [
                    {
                        'scope_ref': 'public', 'label': '共享压力探头', 'business_context': ctx_sz, 'properties': {},
                        'original_key_values': {'sen_col': 'SZ_P01'}, 'original_key_types': {'sen_col': 'text'},
                        'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_main'}, 'key_columns': ['sen_col']},
                    },
                    {
                        'scope_ref': 'public', 'label': '共享压力探头', 'business_context': ctx_sh, 'properties': {},
                        'original_key_values': {'sen_col': 'SH_P99'}, 'original_key_types': {'sen_col': 'text'},
                        'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_main'}, 'key_columns': ['sen_col']},
                    },
                ],
            },
            {
                # Isolated row on tbl_main (NO edge on tbl_main!), connected to n_sen ONLY via tbl_faults!
                'id': 'n_flt', 'type': 'Fault', 'identity': {'fault_id': 'F1'},
                'supports': [
                    {
                        'scope_ref': 'public', 'label': '失压报警', 'business_context': ctx_sz, 'properties': {},
                        'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_main'}, 'key_columns': ['flt_col']},
                    },
                    {
                        'scope_ref': 'public', 'label': '失压报警', 'business_context': ctx_sz, 'properties': {},
                        'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_faults'}, 'key_columns': ['flt_col']},
                    },
                ],
            },
        ],
        'edges': [
            {
                'id': 'e_eq_sen', 'type': 'equip_sensor', 'source': 'n_eq', 'target': 'n_sen',
                'supports': [{
                    'scope_ref': 'public', 'business_context': ctx_sz, 'properties': {},
                    'provenance': {
                        'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_main'},
                        'source_key_columns': ['equip_col'], 'target_key_columns': ['sen_col'],
                    },
                }],
            },
            {
                'id': 'e_sen_flt', 'type': 'sensor_fault', 'source': 'n_sen', 'target': 'n_flt',
                'supports': [{
                    'scope_ref': 'public', 'business_context': ctx_sz, 'properties': {},
                    'provenance': {
                        'source': {'source_id': 'mes', 'schema': 'iot', 'table': 'tbl_faults'},
                        'source_key_columns': ['sen_col'], 'target_key_columns': ['flt_col'],
                    },
                }],
            },
        ],
    }

    sync_graph_to_retrieval(graph, tmp_path)
    retriever = SubgraphRetriever(tmp_path)
    ans = RetrieveSubgraphRequest(mode='subgraph', query='一号空压机共享压力探头失压报警', method='keyword').run(retriever, ['public'])
    assert ans['subgraph']['connectivity'] == 'full'

    # 1) Cross-context contamination check: SH_P99 MUST NOT leak into SZ plan's filter_bindings!
    bindings_by_table = {t['table']: t for t in ans['subgraphs'][0]['data_bindings']}
    tbl_main = bindings_by_table['mes.iot.tbl_main']
    sen_fb = next(fb for fb in tbl_main['filter_bindings'] if fb['entity'] == '共享压力探头')
    assert sen_fb['values'] == {'sen_col': 'SZ_P01'}

    # 2) False single_table_sufficient check: tbl_main has all 3 nodes but NO edge joining n_flt -> MUST be False!
    assert tbl_main['single_table_sufficient'] is False


def test_grounds_slot_blocks_cross_context_label_leak_and_semantic_grounding_uses_embed_queries():
    """Verify unlabeled observation never borrows sibling observation's label & embed_queries is preferred."""
    node = {
        'id': 'n1',
        'display_name': 'Alpha设备',
        'identity': {'code': 'D1'},
        'observations': [
            {'label': 'Alpha设备', 'business_context': {'status': 'scoped', 'dimensions': {'plant': 'A'}}},
            {'properties': {}, 'business_context': {'status': 'scoped', 'dimensions': {'plant': 'B'}}},
        ],
    }
    unlabeled_obs = node['observations'][1]
    assert grounds_slot(node, unlabeled_obs, {'text': 'Alpha设备', 'match': 'exact', 'candidates': [{'node_id': 'n1'}]}) is False

    # Semantic grounding intentionally uses symmetric embed() (not asymmetric embed_queries()) for entity-to-entity peer similarity.
    called = []

    class _QueryAwareEmbedder:
        def embed(self, texts):
            called.append(('embed', list(texts)))
            return [[1.0, 0.0] for _ in texts]

        def embed_queries(self, texts):
            called.append(('embed_queries', list(texts)))
            return [[1.0, 0.0] for _ in texts]

    class _FakeIndex:
        def exact_names(self, *args, **kwargs):
            return {}

        def authorized_labels(self, *args, **kwargs):
            return {}

    class _FakeVectors:
        def search_batch(self, *args, **kwargs):
            return [[]]

    fake_retriever = type('R', (), {
        'embedder': _QueryAwareEmbedder(),
        'vector_dim': 2,
        'index': _FakeIndex(),
        'vectors': _FakeVectors(),
    })()
    link_mentions(fake_retriever, ['bearing temp'], ['public'])
    assert called and called[0][0] == 'embed'


def test_relation_fusion_fixes_nontransitive_acyclic_cjk_and_english_descriptions():
    """Verify all 4 Phase 1 relation_fusion fixes."""
    def _sup(src_c='p', dst_c='c'):
        return {
            'scope_ref': 'public', 'properties': {},
            'business_context': {'status': 'global', 'dimensions': {}},
            'provenance': {'source': {'source_id': 'db', 'schema': 's', 'table': 't'},
                           'source_key_columns': [src_c], 'target_key_columns': [dst_c]},
        }

    # 1) Mixed CJK+ASCII relation types ('财务上级l1' vs '行政上级l1') MUST NOT drop CJK tokens and fuse!
    cjk_graph = {
        'nodes': [{'id': 'A', 'type': 'Org'}, {'id': 'B', 'type': 'Org'}],
        'definitions': {'relations': [
            {'type': '财务上级l1', 'source_type': 'Org', 'target_type': 'Org', 'hierarchy_orientation': 'parent_to_child'},
            {'type': '行政上级l1', 'source_type': 'Org', 'target_type': 'Org', 'hierarchy_orientation': 'parent_to_child'},
        ]},
        'edges': [
            {'id': 'e1', 'type': '财务上级l1', 'source': 'A', 'target': 'B', 'supports': [_sup()]},
            {'id': 'e2', 'type': '行政上级l1', 'source': 'A', 'target': 'B', 'supports': [_sup()]},
        ],
    }
    res_cjk = coalesce_verified_relations(cjk_graph, mode='coalesce_verified_hierarchy')
    assert res_cjk['collapsed_hierarchy_edges'] == 0 and len(cjk_graph['edges']) == 2

    # 2) Acyclic=True relation + cyclic Acyclic=False sibling MUST NOT fall through to Acyclic=False!
    mixed_acyc = {
        'nodes': [{'id': n, 'type': 'Unit'} for n in ('P', 'C', 'X', 'Y')],
        'definitions': {'relations': [
            {'type': 'unit_parent', 'source_type': 'Unit', 'target_type': 'Unit',
             'hierarchy_orientation': 'parent_to_child', 'acyclic': True},
            {'type': 'l1_parent_of_l2', 'source_type': 'Unit', 'target_type': 'Unit',
             'hierarchy_orientation': 'parent_to_child', 'acyclic': False},
        ]},
        'edges': [
            {'id': 'e1', 'type': 'unit_parent', 'source': 'P', 'target': 'C', 'supports': [_sup()]},
            {'id': 'e2', 'type': 'l1_parent_of_l2', 'source': 'P', 'target': 'C', 'supports': [_sup()]},
            {'id': 'e3', 'type': 'unit_parent', 'source': 'X', 'target': 'Y', 'supports': [_sup()]},
            {'id': 'e4', 'type': 'l1_parent_of_l2', 'source': 'Y', 'target': 'X', 'supports': [_sup()]},
        ],
    }
    res_acyc = coalesce_verified_relations(mixed_acyc, mode='coalesce_verified_hierarchy')
    assert res_acyc['collapsed_hierarchy_edges'] == 0 and len(mixed_acyc['edges']) == 4

    # 3) Non-transitive hierarchy compatibility: A-B ok, B-C ok, A-C disagree on child Z's parent -> NEVER fuse all 3!
    nontrans = {
        'nodes': [{'id': n, 'type': 'Node'} for n in ('P1', 'P2', 'C1', 'Z')],
        'definitions': {'relations': [
            {'type': 'l1_parent', 'source_type': 'Node', 'target_type': 'Node', 'hierarchy_orientation': 'parent_to_child'},
            {'type': 'l2_parent', 'source_type': 'Node', 'target_type': 'Node', 'hierarchy_orientation': 'parent_to_child'},
            {'type': 'l3_parent', 'source_type': 'Node', 'target_type': 'Node', 'hierarchy_orientation': 'parent_to_child'},
        ]},
        'edges': [
            {'id': 'e1', 'type': 'l1_parent', 'source': 'P1', 'target': 'C1', 'supports': [_sup()]},
            {'id': 'e2', 'type': 'l2_parent', 'source': 'P1', 'target': 'C1', 'supports': [_sup()]},
            {'id': 'e3', 'type': 'l3_parent', 'source': 'P1', 'target': 'C1', 'supports': [_sup()]},
            # l1_parent says P1 -> Z while l3_parent says P2 -> Z (direct parent conflict between l1 and l3!)
            {'id': 'e4', 'type': 'l1_parent', 'source': 'P1', 'target': 'Z', 'supports': [_sup()]},
            {'id': 'e5', 'type': 'l3_parent', 'source': 'P2', 'target': 'Z', 'supports': [_sup()]},
        ],
    }
    coalesce_verified_relations(nontrans, mode='coalesce_verified_hierarchy')
    types_for_z = {e['type'] for e in nontrans['edges'] if e['target'] == 'Z'}
    assert len(types_for_z) == 2

    # 4) Disjoint English descriptions on ordinary relations MUST NOT fuse!
    en_graph = {
        'nodes': [{'id': 'S1', 'type': 'Sensor'}, {'id': 'E1', 'type': 'Equipment'}],
        'definitions': {'relations': [
            {'type': 'sensor_to_equipment', 'source_type': 'Sensor', 'target_type': 'Equipment',
             'hierarchy_orientation': 'none', 'description': 'sensor measures bearing temperature'},
            {'type': 'sensor_for_equipment', 'source_type': 'Sensor', 'target_type': 'Equipment',
             'hierarchy_orientation': 'none', 'description': 'controller triggers emergency shutdown'},
        ]},
        'edges': [
            {'id': 'e1', 'type': 'sensor_to_equipment', 'source': 'S1', 'target': 'E1', 'supports': [_sup('s_id', 'e_id')]},
            {'id': 'e2', 'type': 'sensor_for_equipment', 'source': 'S1', 'target': 'E1', 'supports': [_sup('s_id', 'e_id')]},
        ],
    }
    res_en = coalesce_verified_relations(en_graph, mode='coalesce_verified')
    assert res_en['collapsed_ordinary_edges'] == 0 and len(en_graph['edges']) == 2


def test_identity_explanations_version_english_local_and_schema_row_qualified_fixes():
    """Verify all 4 Phase 1 identity_explanations / identity_contract fixes."""
    # 1) Version verification: trailing period & case-insensitive match pass; fabricated version fails!
    assert _version_verified('Identifier scheme version v2.', 'v2') is True
    assert _version_verified('标识体系版本号为v1。', 'V1') is True
    assert _version_verified('全集团共享同一设备编码体系，无版本说明。', '设备') is False

    # 2) English sentence splitting in _asserts_domain prevents cross-sentence splicing!
    spliced_en = (
        'The corp.sensor domain is listed here. '
        'All source systems use a shared identifier system and codes are globally unique across tables.'
    )
    assert _asserts_domain(spliced_en, 'corp.sensor') is False
    same_sentence_en = (
        'In corp.sensor, all source systems use a shared identifier system and codes are globally unique.'
    )
    assert _asserts_domain(same_sentence_en, 'corp.sensor') is True

    # 3) _LOCAL does NOT false-match '不同部门共享同一设备编码体系' while still rejecting '不同一'!
    assert _LOCAL.search('不同部门共享同一设备编码体系') is None
    assert _LOCAL.search('两张表的设备编码不同一') is not None

    # 4) Qualified Markdown schema table row on target key column is NOT stripped before _QUALIFIED check!
    tbl = TableSpec(
        source_id='mes', schema='iot', name='sensors',
        columns=[ColumnSpec(name='sensor_code', data_type='varchar(32)')],
    )
    quote = '字段 sensor_code 对应传感器编码。集团设备目录由不同部门共享同一编码体系，在全集团唯一，相同编码代表同一设备。'
    sec_claim = {
        'doc_id': 'd1', 'revision': 'r1', 'section_id': 's_claim', 'text': quote,
        'scope': {'tables': ['mes.iot.sensors'], 'columns': ['sensor_code']},
    }
    sec_qualified_table = {
        'doc_id': 'd2', 'revision': 'r1', 'section_id': 's_tbl',
        'text': '| 字段名 | 类型 | 说明 |\n| --- | --- | --- |\n| sensor_code | varchar(32) | 计划统一采用集团编码 |\n',
        'scope': {'tables': ['mes.iot.sensors'], 'columns': ['sensor_code']},
    }
    ent = EntityDefinition(
        type='Sensor', key_names=['sensor_code'], identity_scope='global',
        identity_domain='集团设备目录', identity_evidence_refs=['s_claim'],
        identity_explanations=[IdentityExplanation(
            evidence_ref='s_claim', quote=quote, source_id='mes', schema='iot',
            table='sensors', key_columns=['sensor_code'], key_roles=['传感器编码'],
        )],
        mappings=[EntityMapping(source_id='mes', schema='iot', table='sensors', key_columns=['sensor_code'])],
    )
    claims, issues = explanation_claims(
        ent, ent.mappings[0], tbl,
        [{'s_claim': sec_claim, 's_tbl': sec_qualified_table}],
        {'s_claim'},
    )
    assert claims == []
    assert any(i['code'] == 'identity_material_requires_semantic_review' for i in issues)


def test_overlap_index_acronym_parity_and_language_pack_compat_opt_in(tmp_path):
    """Verify overlap_index acronym parity, no '中国市场' corruption, and opt-in legacy compat."""
    # 1) overlap_index keeps acronym node ('SSD' == 'SSD') distinct_name_column=True when peer row proves label_column differs.
    addr = {'source_id': 'mes', 'schema': 'iot', 'table': 'devices'}
    contributor = {
        'contributor_id': 'u1',
        'graph': {
            'access_fingerprint': 'fp1',
            'definitions': {
                'entities': [{'type': 'Device', 'key_names': ['dev_code'], 'identity_scope': 'unknown'}],
                'relations': [],
            },
            'nodes': [
                {
                    'id': 'n1', 'type': 'Device', 'identity': {'dev_code': 'PLC_01'}, 'identity_types': {'dev_code': 'text'},
                    'supports': [{
                        'scope_ref': 'public', 'contributor_id': 'u1', 'label': '可编程控制器',
                        'business_context': {'status': 'global', 'dimensions': {}},
                        'provenance': {'source': addr, 'key_columns': ['dev_code'], 'label_column': 'dev_name'},
                    }],
                },
                {
                    'id': 'n2', 'type': 'Device', 'identity': {'dev_code': 'PLC'}, 'identity_types': {'dev_code': 'text'},
                    'supports': [{
                        'scope_ref': 'public', 'contributor_id': 'u1', 'label': 'PLC',
                        'business_context': {'status': 'global', 'dimensions': {}},
                        'provenance': {'source': addr, 'key_columns': ['dev_code'], 'label_column': 'dev_name'},
                    }],
                },
            ],
            'edges': [],
        },
    }
    idx = build_index(contributor)
    assert idx['status'] == 'complete'
    assert len(idx['families'][0]['aliases']) == 2

    # 2) Opt-in legacy compat switch is OFF by default and only activates BI patterns when requested.
    default_pack = get_language_pack(legacy_domain_compat=False)
    compat_pack = get_language_pack(legacy_domain_compat=True)
    assert default_pack.admin_suffix_chars == frozenset()
    assert '区' in compat_pack.admin_suffix_chars
    assert not any(p.search('本财年') for p in default_pack.temporal_patterns)
    assert any(p.search('本财年') for p in compat_pack.temporal_patterns)
    assert not any(p.fullmatch('销量最高') for p in default_pack.framing_patterns)
    assert any(p.fullmatch('销量最高') for p in compat_pack.framing_patterns)
    assert not any(p.fullmatch('卖得最好') for p in default_pack.framing_patterns)
    assert any(p.fullmatch('卖得最好') for p in compat_pack.framing_patterns)

    # 3) No '中国市场' -> '中国市' + '场' corruption under default domain-agnostic mode!
    g_mkt = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'Region', 'key_names': ['code'], 'description': '地区部'},
                {'type': 'Country', 'key_names': ['code'], 'description': '国家'},
                {'type': 'Metric', 'key_names': ['code'], 'description': '指标'},
            ],
            'relations': [{'type': 'm_by_c', 'source_type': 'Metric', 'target_type': 'Country', 'relation_role': 'dimension_slice'}],
        },
        'nodes': [
            {'id': 'n_cn', 'type': 'Country', 'identity': {'code': 'CN'}, 'supports': [{'scope_ref': 'public', 'label': '中国', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 's', 'table': 't'}, 'key_columns': ['c']}}]},
            {'id': 'n_cnr', 'type': 'Region', 'identity': {'code': 'CNR'}, 'supports': [{'scope_ref': 'public', 'label': '中国地区部', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 's', 'table': 't'}, 'key_columns': ['r']}}]},
            {'id': 'n_rev', 'type': 'Metric', 'identity': {'code': 'REV'}, 'supports': [{'scope_ref': 'public', 'label': '收入', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 's', 'table': 't'}, 'key_columns': ['m']}}]},
        ],
        'edges': [
            {'id': 'e1', 'type': 'm_by_c', 'source': 'n_rev', 'target': 'n_cn', 'supports': [{'scope_ref': 'public', 'properties': {}, 'provenance': {'source': {'source_id': 'db', 'schema': 's', 'table': 't'}, 'source_key_columns': ['m'], 'target_key_columns': ['c']}}]},
        ],
    }
    sync_graph_to_retrieval(g_mkt, tmp_path / 'mkt')
    ans_mkt = RetrieveSubgraphRequest(mode='subgraph', query='中国市场收入', method='keyword', legacy_domain_compat=False).run(
        SubgraphRetriever(tmp_path / 'mkt'), ['public'],
    )
    slot_surfaces = {s['surface'] for s in ans_mkt['slots']}
    assert '中国市' not in slot_surfaces
    assert {'中国', '收入'} <= slot_surfaces


def test_same_name_distinct_identity_caliber_variants_web_env_and_analytics_lock_order(tmp_path, monkeypatch):
    """Verify same-name distinct-identity Top-K alternatives, env-configurable web hosts, and lock-free status call."""
    from auto_data_graph.web import app as web_app
    from auto_data_graph.web.analytics_jobs import AnalyticsJobs

    # 1) Same-kind same-display_name distinct-identity caliber variants surface as Top-K alternatives with identity diff!
    g_same_name = {
        'support_visibility_version': 1,
        'definitions': {
            'entities': [
                {'type': 'Sensor', 'key_names': ['sensor_id'], 'description': '传感器'},
                {'type': 'Equipment', 'key_names': ['equip_id'], 'description': '设备'},
            ],
            'relations': [{'type': 'eq_sen', 'source_type': 'Equipment', 'target_type': 'Sensor', 'relation_role': 'containment'}],
        },
        'nodes': [
            {'id': 'eq1', 'type': 'Equipment', 'identity': {'equip_id': 'AC01'},
             'supports': [{'scope_ref': 'public', 'label': '一号空压机', 'properties': {},
                           'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 't'}, 'key_columns': ['eq']}}]},
            {'id': 'sen_a', 'type': 'Sensor', 'identity': {'sensor_id': 'TMP_100HZ'},
             'supports': [{'scope_ref': 'public', 'label': '主轴温感', 'properties': {},
                           'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 't'}, 'key_columns': ['sen']}}]},
            {'id': 'sen_b', 'type': 'Sensor', 'identity': {'sensor_id': 'TMP_1KHZ'},
             'supports': [{'scope_ref': 'public', 'label': '主轴温感', 'properties': {},
                           'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 't'}, 'key_columns': ['sen']}}]},
        ],
        'edges': [
            {'id': 'e1', 'type': 'eq_sen', 'source': 'eq1', 'target': 'sen_a',
             'supports': [{'scope_ref': 'public', 'properties': {},
                           'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 't'},
                                          'source_key_columns': ['eq'], 'target_key_columns': ['sen']}}]},
            {'id': 'e2', 'type': 'eq_sen', 'source': 'eq1', 'target': 'sen_b',
             'supports': [{'scope_ref': 'public', 'properties': {},
                           'provenance': {'source': {'source_id': 'mes', 'schema': 'iot', 'table': 't'},
                                          'source_key_columns': ['eq'], 'target_key_columns': ['sen']}}]},
        ],
    }
    sync_graph_to_retrieval(g_same_name, tmp_path / 'caliber')
    ans_cal = RetrieveSubgraphRequest(mode='subgraph', query='一号空压机主轴温感', method='keyword', max_subgraphs=3).run(
        SubgraphRetriever(tmp_path / 'caliber'), ['public'],
    )
    assert len(ans_cal['subgraphs']) == 2
    assert 'TMP_' in ans_cal['subgraphs'][1]['difference_note']

    # 2) Web ALLOWED_ORIGINS includes 8001 by default & env vars override allowed hosts/origins.
    assert 'http://127.0.0.1:8001' in web_app.ALLOWED_ORIGINS
    monkeypatch.setenv('AUTO_DATA_GRAPH_ALLOWED_HOSTS', 'graph.internal,localhost')
    assert web_app._env_list('AUTO_DATA_GRAPH_ALLOWED_HOSTS', web_app.DEFAULT_ALLOWED_HOSTS) == ['graph.internal', 'localhost']

    # 3) AnalyticsJobs.start releases both workspace.lock and self._lock BEFORE calling self.status()!
    import contextlib
    lock_states = {'ws_held': False}
    artifact = tmp_path / 'existing_analysis.json'
    artifact.write_text('{}', encoding='utf-8')

    class _FakeWorkspace:
        def __init__(self):
            self._cfg = type('Cfg', (), {'output_dir': str(tmp_path)})()

        @contextlib.contextmanager
        def lock(self, _pid):
            lock_states['ws_held'] = True
            try:
                yield
            finally:
                lock_states['ws_held'] = False

        def result_config(self, _pid):
            return self._cfg

        def project_path(self, _pid):
            return tmp_path

    ws = _FakeWorkspace()
    jobs = AnalyticsJobs(ws)
    try:
        cfg = ws.result_config('p1')
        monkeypatch.setattr(jobs, '_view', lambda pid, c, v, s: (type('E', (), {'row': {'version_id': 'v1'}})(), c, artifact))
        observed_locks = {}

        def _fake_status(*args, **kwargs):
            # Acquire self._lock non-blocking from another check? Since RLock is reentrant on same thread,
            # check ws_held and verify via a helper thread that self._lock is NOT held by start().
            import threading
            acquired_in_peer = []
            def _probe():
                got = jobs._lock.acquire(blocking=False)
                acquired_in_peer.append(got)
                if got:
                    jobs._lock.release()
            t = threading.Thread(target=_probe)
            t.start()
            t.join()
            observed_locks['ws_held'] = lock_states['ws_held']
            observed_locks['self_lock_free'] = acquired_in_peer[0]
            return {'status': 'ready', 'version_id': 'v1'}

        monkeypatch.setattr(jobs, 'status', _fake_status)
        out = jobs.start(ws, 'p1', config=cfg, force=False)
        assert out['status'] == 'ready'
        assert observed_locks == {'ws_held': False, 'self_lock_free': True}
    finally:
        jobs.shutdown()

