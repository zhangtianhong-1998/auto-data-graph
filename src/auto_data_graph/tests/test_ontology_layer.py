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

    with sqlite3.connect(str(db_path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        'ontology_version', 'ontology_concept', 'ontology_property',
        'ontology_relation', 'ontology_mapping', 'ontology_rule',
    } <= tables

    v1 = store.create_version('proj_a', spec, status='active', origin='discovered', activate=True)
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
