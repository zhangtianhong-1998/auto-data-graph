"""Tests for unified relational ontology storage, GraphDraft compiler, Apache Ossie and OWL 2."""
from __future__ import annotations

import json
import sqlite3

import pytest
import yaml

from auto_data_graph.construction.executor import execute_draft
from auto_data_graph.construction.models import GraphDraft
from auto_data_graph.contracts import ColumnSpec, TableSpec
from auto_data_graph.ontology import (
    OntologyConcept,
    OntologyMapping,
    OntologyProperty,
    OntologyRelation,
    OntologyRule,
    OntologySpec,
    OntologyStore,
    export_ossie_bundle,
    export_ossie_slice,
    export_owl_jsonld,
    export_owl_turtle,
    identity_contract_diff,
    import_ossie_bundle,
    import_owl,
    ontology_from_drafts,
    ontology_to_draft,
)
from auto_data_graph.sources import MemorySource


def _wide_tables_and_drafts():
    """Two similar wide tables differing by one column (extra metric_unit / region)."""
    t1 = TableSpec(
        source_id='erp',
        schema='public',
        name='wide_report_a',
        columns=[
            ColumnSpec(name='dept_code'),
            ColumnSpec(name='dept_name'),
            ColumnSpec(name='item_code'),
            ColumnSpec(name='item_name'),
            ColumnSpec(name='category'),
        ],
    )
    t2 = TableSpec(
        source_id='erp',
        schema='public',
        name='wide_report_b',
        columns=[
            ColumnSpec(name='dept_code'),
            ColumnSpec(name='dept_name'),
            ColumnSpec(name='item_code'),
            ColumnSpec(name='item_name'),
            ColumnSpec(name='category'),
            ColumnSpec(name='unit_name'),  # Extra column only in table B
        ],
    )
    d1 = GraphDraft.model_validate({
        'draft_id': 'report_a',
        'purpose': '宽表对象与归属关系发现',
        'entities': [
            {
                'type': '部门',
                'description': '组织部门',
                'key_names': ['dept_code'],
                'surface_names': ['组织', 'Department'],
                'mappings': [{
                    'source_id': 'erp', 'table': 'wide_report_a',
                    'key_columns': ['dept_code'], 'label_column': 'dept_name',
                }],
            },
            {
                'type': '指标',
                'description': '经营指标',
                'key_names': ['item_code'],
                'surface_names': ['KPI', 'Metric'],
                'mappings': [{
                    'source_id': 'erp', 'table': 'wide_report_a',
                    'key_columns': ['item_code'], 'label_column': 'item_name',
                    'properties': {'分类': 'category'},
                }],
            },
        ],
        'relations': [{
            'type': 'belongs_to_dept',
            'description': '指标归属部门',
            'source_type': '指标',
            'target_type': '部门',
            'relation_role': 'containment',
            'hierarchy_orientation': 'child_to_parent',
            'mappings': [{
                'source_id': 'erp', 'table': 'wide_report_a',
                'source_key_columns': ['item_code'],
                'target_key_columns': ['dept_code'],
            }],
        }],
    })
    d2 = GraphDraft.model_validate({
        'draft_id': 'report_b',
        'purpose': '宽表B补充属性',
        'entities': [{
            'type': '指标',
            'key_names': ['item_code'],
            'mappings': [{
                'source_id': 'erp', 'table': 'wide_report_b',
                'key_columns': ['item_code'], 'label_column': 'item_name',
                'properties': {'分类': 'category', '单位': 'unit_name'},
            }],
        }],
    })
    rows = {
        'public.wide_report_a': [
            ('D1', '销售部', 'M1', '营业收入', '财务'),
            ('D2', '运营部', 'M2', '活跃用户', '运营'),
        ],
        'public.wide_report_b': [
            ('D1', '销售部', 'M1', '营业收入', '财务', '万元'),
        ],
    }
    return [t1, t2], rows, [d1, d2]


def test_relational_store_six_tables_versioning_and_reverse_bindings(tmp_path):
    _, _, drafts = _wide_tables_and_drafts()
    spec = ontology_from_drafts(drafts, name='EnterpriseOntology')
    assert len(spec.concepts) == 2
    assert len(spec.relations) == 1
    assert len(spec.mappings) == 4  # 1 dept + 2 metric (wide_a & wide_b) + 1 relation

    db_path = tmp_path / 'ontology.sqlite'
    store = OntologyStore(db_path)
    # Lazy initialization: read-only calls never leave empty 0-row SQLite files on disk
    assert not db_path.exists()
    assert store.get_active('proj_a') is None
    assert store.list_versions('proj_a') == []
    assert not db_path.exists()

    v1 = store.create_version('proj_a', spec, status='active', origin='discovered', activate=True)
    with sqlite3.connect(str(db_path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        'ontology_version', 'ontology_concept', 'ontology_property',
        'ontology_relation', 'ontology_mapping', 'ontology_rule',
    } <= tables
    assert v1.version_id == 'ont_v1'
    assert store.get_active('proj_a').version_id == 'ont_v1'

    # Edit ontology (add rule + virtual concept) -> creates immutable ont_v2, archives ont_v1 on activate
    spec2 = spec.model_copy(deep=True)
    spec2.rules.append(OntologyRule(
        rule_kind='constraint', target_id='指标', name='unit_required',
        expression='指标.单位 IS NOT NULL', trigger_keywords=['单位'],
    ))
    v2 = store.create_version('proj_a', spec2, parent_version_id=v1.version_id, origin='manual_edit', activate=True)
    assert v2.version_id == 'ont_v2'
    assert store.get_version('proj_a', 'ont_v1').status == 'archived'
    assert store.get_active('proj_a').version_id == 'ont_v2'
    assert len(store.get_active('proj_a').spec.rules) == 1
    assert [row['version_id'] for row in store.list_versions('proj_a')] == ['ont_v2', 'ont_v1']

    # Reverse physical table -> ontology column bindings
    bindings = store.table_ontology_bindings('proj_a')
    b_cols = bindings[('erp', 'public', 'wide_report_b')]
    assert b_cols['item_code'][0]['concept'] == '指标'
    assert b_cols['item_code'][0]['role'] == 'identity_key'
    assert b_cols['unit_name'][0]['property'] == '单位'


def test_unified_wide_table_ontology_compiles_and_materializes_cleanly():
    tables, rows, drafts = _wide_tables_and_drafts()
    spec = ontology_from_drafts(drafts, name='UnifiedWide')
    # Add a virtual-only concept that should be skipped during materialization
    spec.concepts.append(OntologyConcept(
        name='交易流水', kind='entity', key_names=['tx_id'], materialization_mode='virtual',
    ))
    compiled = ontology_to_draft(spec, draft_id='unified_wide')
    assert [e.type for e in compiled.entities] == ['部门', '指标']
    metric_entity = next(e for e in compiled.entities if e.type == '指标')
    assert len(metric_entity.mappings) == 2  # Unified wide_report_a and wide_report_b under 1 concept

    with MemorySource(tables, rows) as adapter:
        result = execute_draft(compiled, [adapter], tables)
    assert result['passed'], result['diagnostics']
    nodes = result['graph']['nodes']
    edges = result['graph']['edges']
    # 2 departments + 2 metrics (M1 unified across wide_report_a and wide_report_b, NOT duplicated!)
    assert len(nodes) == 4
    assert len(edges) == 2
    m1 = next(n for n in nodes if n['type'] == '指标' and n['identity']['item_code'] == 'M1')
    assert m1['label'] == '营业收入'
    assert m1['properties']['分类'] == ['财务']
    assert m1['properties']['单位'] == ['万元']  # Extra column from wide_report_b merged into same entity!


def test_identity_contract_diff_classifies_compatible_vs_breaking_edits():
    _, _, drafts = _wide_tables_and_drafts()
    old = ontology_from_drafts(drafts)
    new = old.model_copy(deep=True)
    # Non-breaking: update description of 部门
    new.concepts[0].description = '更新后的组织部门描述'
    # Breaking: change key_names of 指标
    new.concepts[1].key_names = ['tenant_id', 'item_code']

    diff = identity_contract_diff(old, new)
    assert diff['unchanged_identity_types'] == ['部门']
    assert diff['breaking_identity_types'] == ['指标']


def test_apache_ossie_bundle_slice_and_roundtrip_import():
    _, _, drafts = _wide_tables_and_drafts()
    spec = ontology_from_drafts(drafts, name='CorpOntology', prefixes={'corp': 'https://corp.example/ont#'})
    spec.concepts[0].iri = 'corp:Department'
    spec.concepts[1].iri = 'corp:Metric'
    spec.rules.append(OntologyRule(
        rule_kind='constraint', target_id='指标', name='non_empty_code',
        expression='item_code != ""', dialect='ossie',
    ))
    spec.rules.append(OntologyRule(
        rule_kind='metric', name='total_metrics', expression='COUNT(DISTINCT item_code)', dialect='sql',
    ))

    bundle = export_ossie_bundle(spec)
    assert set(bundle.keys()) == {'semantic_model.yaml', 'ontology.yaml', 'mapping.yaml'}
    ont_doc = yaml.safe_load(bundle['ontology.yaml'])
    assert ont_doc['version'] == '0.3.0.dev0'
    entity_types = {e['concept']: e for e in ont_doc['ontology'] if e['type'] == 'EntityType'}
    assert set(entity_types.keys()) == {'部门', '指标'}
    assert entity_types['指标']['identify_by'] == ['item_code']
    assert 'KPI' in entity_types['指标']['ai_context']['synonyms']

    # Pruned slice containing only 指标 (excludes 部门 and cross-concept relation)
    sliced = export_ossie_slice(spec, concept_names={'指标'}, include_mappings=True)
    assert sliced['format'] == 'apache-ossie-slice.v1'
    sliced_entities = [e['concept'] for e in sliced['ontology']['ontology'] if e['type'] == 'EntityType']
    assert sliced_entities == ['指标']

    # Round-trip import back to internal OntologySpec
    reimported = import_ossie_bundle(
        ontology_yaml=bundle['ontology.yaml'],
        mapping_yaml=bundle['mapping.yaml'],
        model_yaml=bundle['semantic_model.yaml'],
    )
    assert {c.name for c in reimported.concepts} == {'部门', '指标'}
    assert {r.name for r in reimported.relations} == {'belongs_to_dept'}
    assert len(reimported.mappings) == 4
    assert any(r.rule_kind == 'metric' and r.name == 'total_metrics' for r in reimported.rules)


@pytest.mark.parametrize('fmt', ['turtle', 'jsonld'])
def test_owl_export_and_import_roundtrip_preserves_axioms(fmt):
    spec = OntologySpec(
        name='AssetOntology',
        description='工业资产先验本体',
        prefixes={'ind': 'https://industry.example/ont#'},
        concepts=[
            OntologyConcept(
                name='Asset', iri='ind:Asset', description='所有资产基类',
                surface_names=['资产'],
                properties=[OntologyProperty(name='asset_code', datatype='String')],
            ),
            OntologyConcept(
                name='Device', iri='ind:Device', extends=['Asset'], disjoint_with=['Location'],
                surface_names=['设备', '装置'],
                properties=[OntologyProperty(name='power_kw', datatype='Float', description='额定功率')],
            ),
            OntologyConcept(
                name='Location', iri='ind:Location', disjoint_with=['Device'],
                surface_names=['厂区'],
            ),
        ],
        relations=[
            OntologyRelation(
                name='located_in', source_concept='Device', target_concept='Location',
                iri='ind:located_in', is_transitive=True, inverse_of='hosts',
                multiplicity='ManyToOne',
            ),
            OntologyRelation(
                name='hosts', source_concept='Location', target_concept='Device',
                iri='ind:hosts', inverse_of='located_in',
            ),
            OntologyRelation(
                name='connected_to', source_concept='Device', target_concept='Device',
                iri='ind:connected_to', is_symmetric=True,
            ),
        ],
    )

    if fmt == 'turtle':
        serialized = export_owl_turtle(spec)
        assert 'owl:Class' in serialized
        assert 'owl:TransitiveProperty' in serialized
        assert 'owl:SymmetricProperty' in serialized
        assert 'skos:altLabel "设备"' in serialized
        imported = import_owl(serialized, format='turtle')
    else:
        payload = export_owl_jsonld(spec)
        serialized = json.dumps(payload, ensure_ascii=False)
        imported = import_owl(serialized, format='jsonld')

    cmap = imported.concept_map()
    rmap = imported.relation_map()
    assert {'Asset', 'Device', 'Location'} <= set(cmap.keys())
    assert cmap['Device'].extends == ['Asset']
    assert 'Location' in cmap['Device'].disjoint_with
    assert set(cmap['Device'].surface_names) == {'设备', '装置'}
    assert any(p.name == 'power_kw' and p.datatype == 'Float' for p in cmap['Device'].properties)
    assert rmap['located_in'].is_transitive is True
    assert rmap['located_in'].inverse_of == 'hosts'
    assert rmap['connected_to'].is_symmetric is True
    assert imported.mappings == []  # OWL prior skeleton has no local table mappings yet


def test_ontology_from_published_graph_reconstructs_mappings_and_chinese_names_without_drafts():
    from auto_data_graph.ontology import ontology_from_published_graph

    published_graph = {
        'purpose': '财务报表指标与维度治理',
        'definitions': {
            'entities': [
                {
                    'type': 'report_item',
                    'key_names': ['item_code'],
                    'description': '财务报表指标项，用于经营分析',
                    'surface_names': ['报表项', 'metric'],
                },
                {
                    'type': 'customer_group_member',
                    'key_names': ['cg_code'],
                    'description': '客户群维度成员',
                    'surface_names': ['客户群'],
                },
                {
                    'type': 'metric_column_def',
                    'key_names': ['source_id', 'schema', 'table', 'column'],
                    'description': '度量列口径定义',
                },
            ],
            'relations': [
                {
                    'type': 'report_item_parent_of',
                    'source_type': 'report_item',
                    'target_type': 'report_item',
                    'relation_role': 'hierarchy',
                    'hierarchy_orientation': 'parent_to_child',
                    'acyclic': True,
                    'description': '报表项上下级父子汇总关系',
                },
                {
                    'type': 'report_item_sliced_by_cg',
                    'source_type': 'report_item',
                    'target_type': 'customer_group_member',
                    'relation_role': 'dimension_slice',
                    'description': '按客户群切片',
                },
            ],
        },
        'nodes': [
            {
                'id': 'n1',
                'type': 'report_item',
                'label': '营业收入',
                'identity': {'item_code': 'REV'},
                'properties': {'unit': ['万元']},
                'supports': [
                    {
                        'scope_ref': 'public',
                        'provenance': {
                            'definition': 'report_item',
                            'source': {'source_id': 'gauss_1', 'schema': 'public', 'table': 'fin_wide'},
                            'key_columns': ['item_code'],
                            'label_column': 'item_name',
                            'property_columns': {'unit': 'unit_col'},
                        },
                    }
                ],
            },
            {
                'id': 'n2',
                'type': 'customer_group_member',
                'label': '政企客户',
                'identity': {'cg_code': 'CG1'},
                'supports': [
                    {
                        'scope_ref': 'public',
                        'provenance': {
                            'definition': 'customer_group_member',
                            'source': {'source_id': 'gauss_1', 'schema': 'public', 'table': 'fin_wide'},
                            'key_columns': ['cg_code'],
                            'label_column': 'cg_name',
                        },
                    }
                ],
            },
            {
                'id': 'n3',
                'type': 'metric_column_def',
                'identity_origin': 'physical_column',
                'label': '实际值',
                'identity': {'source_id': 'gauss_1', 'schema': 'public', 'table': 'fin_wide', 'column': 'act_amt'},
                'supports': [],
            },
        ],
        'edges': [
            {
                'id': 'e1',
                'type': 'report_item_sliced_by_cg',
                'source': 'n1',
                'target': 'n2',
                'supports': [
                    {
                        'scope_ref': 'public',
                        'provenance': {
                            'definition': 'report_item_sliced_by_cg',
                            'source': {'source_id': 'gauss_1', 'schema': 'public', 'table': 'fin_wide'},
                            'source_key_columns': ['item_code'],
                            'target_key_columns': ['cg_code'],
                        },
                    }
                ],
            },
        ],
    }

    spec = ontology_from_published_graph(published_graph, name='WorkflowMergedOntology')
    cmap = spec.concept_map()
    rmap = spec.relation_map()

    # Reconstructed Chinese display names even though display_schema was absent
    assert cmap['report_item'].display_name == '报表项'
    assert cmap['customer_group_member'].display_name == '客户群'
    assert rmap['report_item_parent_of'].display_name == '上级包含'
    assert '客户群' in rmap['report_item_sliced_by_cg'].display_name

    # Reconstructed physical mappings (entity row, metadata_column, and relation) & properties
    assert len(spec.mappings) == 4
    kinds = {(m.target_kind, m.target_id, m.table) for m in spec.mappings}
    assert ('entity', 'report_item', 'fin_wide') in kinds
    assert ('entity', 'customer_group_member', 'fin_wide') in kinds
    assert ('metadata_column', 'metric_column_def', 'fin_wide') in kinds
    assert ('relation', 'report_item_sliced_by_cg', 'fin_wide') in kinds
    prop_names = {p.name for p in cmap['report_item'].properties}
    assert {'label', 'unit'} <= prop_names
    assert cmap['report_item'].key_names == ['item_code']


def test_yaml_codec_roundtrip_and_rejects_unsafe_anchors():
    from auto_data_graph.errors import AutoDataGraphError
    from auto_data_graph.ontology import ontology_from_yaml, ontology_to_yaml

    _, _, drafts = _wide_tables_and_drafts()
    spec = ontology_from_drafts(drafts, name='YamlRoundTrip')
    spec.concepts[0].display_name = '组织部门'
    spec.concepts[1].display_name = '核心指标'

    yaml_text = ontology_to_yaml(spec)
    assert 'display_name: 组织部门' in yaml_text
    assert 'display_name: 核心指标' in yaml_text
    parsed = ontology_from_yaml(yaml_text)
    assert parsed.name == 'YamlRoundTrip'
    assert parsed.concept_map()['部门'].display_name == '组织部门'
    assert len(parsed.mappings) == len(spec.mappings)

    # Reject anchors/aliases and custom YAML tags
    with pytest.raises(AutoDataGraphError, match='yaml_alias_or_tag_forbidden'):
        ontology_from_yaml('name: Bad\nconcepts: &ref []\nrelations: *ref\n')
    with pytest.raises(AutoDataGraphError, match='yaml_alias_or_tag_forbidden'):
        ontology_from_yaml('name: !!python/str Evil\nconcepts: []\n')


def test_consolidate_ontology_variants_collapses_def_hash_duplicates():
    from auto_data_graph.ontology import OntologyMapping, consolidate_ontology_variants

    spec = OntologySpec(
        name='NoisyOntology',
        concepts=[
            OntologyConcept(name='report_item', display_name='报表项', key_names=['code']),
            OntologyConcept(
                name='report_item__def_1234567890abcdef',
                original_type='report_item',
                display_name='报表项',
                key_names=['code'],
                surface_names=['经营指标'],
            ),
        ],
        relations=[
            OntologyRelation(
                name='parent_of',
                source_concept='report_item',
                target_concept='report_item',
                relation_role='hierarchy',
            ),
            OntologyRelation(
                name='parent_of__def_abcdef0123456789',
                original_type='parent_of',
                source_concept='report_item__def_1234567890abcdef',
                target_concept='report_item__def_1234567890abcdef',
                relation_role='hierarchy',
            ),
        ],
        mappings=[
            OntologyMapping(
                target_kind='entity', target_id='report_item',
                source_id='s1', schema='public', table='t1', key_columns=['code'],
            ),
            OntologyMapping(
                target_kind='entity', target_id='report_item__def_1234567890abcdef',
                source_id='s1', schema='public', table='t1', key_columns=['code'],
            ),
        ],
    )
    cleaned, summary = consolidate_ontology_variants(spec)
    assert summary['concepts_before'] == 2 and summary['concepts_after'] == 1
    assert summary['relations_before'] == 2 and summary['relations_after'] == 1
    assert summary['mappings_before'] == 2 and summary['mappings_after'] == 1
    assert cleaned.concepts[0].name == 'report_item'
    assert '经营指标' in cleaned.concepts[0].surface_names
    assert cleaned.relations[0].name == 'parent_of'


def test_sqlite_store_auto_migrates_legacy_db_missing_display_name(tmp_path):
    import sqlite3

    db_path = tmp_path / 'ontology' / 'ontology.sqlite'
    db_path.parent.mkdir(parents=True)
    # Create legacy schema without display_name / original_type columns
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE ontology_version (
            version_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_version_id TEXT,
            status TEXT NOT NULL, origin TEXT NOT NULL, name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', purpose TEXT NOT NULL DEFAULT '',
            rationale TEXT NOT NULL DEFAULT '', ontology_digest TEXT NOT NULL,
            access_fingerprint TEXT NOT NULL DEFAULT '', prefixes_json TEXT NOT NULL DEFAULT '{}',
            evidence_refs_json TEXT NOT NULL DEFAULT '[]', materialized_graph_version TEXT,
            diagnostics_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, seq INTEGER NOT NULL
        );
        CREATE TABLE ontology_concept (
            version_id TEXT NOT NULL, ordinal INTEGER NOT NULL, concept_id TEXT NOT NULL, name TEXT NOT NULL,
            kind TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', iri TEXT,
            extends_json TEXT NOT NULL DEFAULT '[]', key_names_json TEXT NOT NULL DEFAULT '[]',
            identity_scope TEXT NOT NULL DEFAULT 'unknown', identity_domain TEXT,
            identity_context_keys_json TEXT NOT NULL DEFAULT '[]',
            identity_evidence_refs_json TEXT NOT NULL DEFAULT '[]',
            identity_explanations_json TEXT NOT NULL DEFAULT '[]',
            surface_names_json TEXT NOT NULL DEFAULT '[]', disjoint_with_json TEXT NOT NULL DEFAULT '[]',
            display_mode TEXT NOT NULL DEFAULT 'auto', materialization_mode TEXT NOT NULL DEFAULT 'materialized',
            PRIMARY KEY (version_id, name)
        );
        CREATE TABLE ontology_property (
            version_id TEXT NOT NULL, concept_name TEXT NOT NULL, ordinal INTEGER NOT NULL, name TEXT NOT NULL,
            datatype TEXT NOT NULL DEFAULT 'String', description TEXT NOT NULL DEFAULT '', iri TEXT,
            is_label INTEGER NOT NULL DEFAULT 0, is_alias INTEGER NOT NULL DEFAULT 0,
            is_identity_qualifier INTEGER NOT NULL DEFAULT 0, qualifier_role TEXT,
            nullable INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (version_id, concept_name, name)
        );
        CREATE TABLE ontology_relation (
            version_id TEXT NOT NULL, ordinal INTEGER NOT NULL, relation_id TEXT NOT NULL, name TEXT NOT NULL,
            source_concept TEXT NOT NULL, target_concept TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '', iri TEXT,
            relation_role TEXT NOT NULL DEFAULT 'auto', hierarchy_orientation TEXT,
            multiplicity TEXT, verbalizes_json TEXT NOT NULL DEFAULT '[]',
            allow_self_links INTEGER NOT NULL DEFAULT 0, acyclic INTEGER NOT NULL DEFAULT 0,
            is_transitive INTEGER NOT NULL DEFAULT 0, is_symmetric INTEGER NOT NULL DEFAULT 0,
            inverse_of TEXT,
            PRIMARY KEY (version_id, name)
        );
        CREATE TABLE ontology_mapping (
            version_id TEXT NOT NULL, ordinal INTEGER NOT NULL, mapping_id TEXT NOT NULL, target_kind TEXT NOT NULL,
            target_id TEXT NOT NULL, source_id TEXT NOT NULL, schema_name TEXT NOT NULL,
            table_name TEXT NOT NULL, mapping_kind TEXT NOT NULL DEFAULT 'row',
            payload_json TEXT NOT NULL,
            PRIMARY KEY (version_id, mapping_id)
        );
        CREATE TABLE ontology_rule (
            version_id TEXT NOT NULL, ordinal INTEGER NOT NULL, rule_id TEXT NOT NULL, rule_kind TEXT NOT NULL,
            target_id TEXT, name TEXT NOT NULL, expression TEXT NOT NULL,
            dialect TEXT NOT NULL DEFAULT 'ossie', description TEXT NOT NULL DEFAULT '',
            trigger_keywords_json TEXT NOT NULL DEFAULT '[]',
            evidence_refs_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (version_id, rule_id)
        );
    """)
    conn.close()

    store = OntologyStore(db_path)
    created = store.create_version(
        'legacy_p',
        OntologySpec(
            name='Migrated',
            concepts=[OntologyConcept(name='metric', display_name='指标', key_names=['code'])],
        ),
        activate=True,
    )
    loaded = store.get_active('legacy_p')
    assert loaded is not None and loaded.version_id == created.version_id
    assert loaded.spec.concepts[0].display_name == '指标'
