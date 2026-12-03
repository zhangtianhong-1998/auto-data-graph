"""End-to-end tests for versioned ontology API, Fail-Closed zero-LLM re-materialization, and Ossie/OWL import-export."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from auto_data_graph.web.app import create_app


def _setup_project_with_wide_csvs(tmp_path):
    client = TestClient(create_app(tmp_path / 'workspace', frontend_dir=tmp_path / 'missing'))
    res = client.post('/api/projects', json={'name': 'ontology flow', 'project_id': 'ontp'})
    assert res.status_code == 201
    etag = client.get('/api/projects/ontp/config').headers['etag']

    # Upload two similar wide CSVs differing by 1 column (unit_name)
    r1 = client.post(
        '/api/projects/ontp/files',
        headers={'If-Match': etag},
        files={'file': ('wide_a.csv', b'dept_code,dept_name,item_code,item_name\nD1,Sales,M1,Revenue\nD2,Ops,M2,MAU\n', 'text/csv')},
    )
    assert r1.status_code == 201, r1.text
    etag = r1.headers['etag']
    r2 = client.post(
        '/api/projects/ontp/files',
        headers={'If-Match': etag},
        files={'file': ('wide_b.csv', b'dept_code,dept_name,item_code,item_name,unit_name\nD1,Sales,M1,Revenue,CNY\n', 'text/csv')},
    )
    assert r2.status_code == 201, r2.text
    meta = client.post('/api/projects/ontp/metadata/refresh').json()
    sources = {f"{t['name']}.csv": (t['source_id'], t['name']) for t in meta['tables']}
    return client, sources


def _base_ontology_spec(sources):
    sa, ta = sources['wide_a.csv']
    sb, tb = sources['wide_b.csv']
    return {
        'name': 'WideOntology',
        'description': 'Unified enterprise wide-table ontology',
        'purpose': 'Build cross-table entity and department relations',
        'concepts': [
            {
                'name': 'Department',
                'kind': 'entity',
                'description': 'Business department',
                'key_names': ['dept_code'],
                'surface_names': ['部门', '组织'],
                'properties': [{'name': 'label', 'datatype': 'String', 'is_label': True}],
            },
            {
                'name': 'Metric',
                'kind': 'entity',
                'description': 'Operating KPI',
                'key_names': ['item_code'],
                'surface_names': ['指标', 'KPI'],
                'properties': [
                    {'name': 'label', 'datatype': 'String', 'is_label': True},
                    {'name': 'unit', 'datatype': 'String'},
                ],
            },
        ],
        'relations': [
            {
                'name': 'belongs_to',
                'source_concept': 'Metric',
                'target_concept': 'Department',
                'relation_role': 'containment',
                'hierarchy_orientation': 'child_to_parent',
                'description': 'Metric belongs to department',
            },
        ],
        'mappings': [
            {
                'target_kind': 'entity', 'target_id': 'Department',
                'source_id': sa, 'schema': 'public', 'table': ta,
                'key_columns': ['dept_code'], 'label_column': 'dept_name',
            },
            {
                'target_kind': 'entity', 'target_id': 'Metric',
                'source_id': sa, 'schema': 'public', 'table': ta,
                'key_columns': ['item_code'], 'label_column': 'item_name',
            },
            {
                'target_kind': 'entity', 'target_id': 'Metric',
                'source_id': sb, 'schema': 'public', 'table': tb,
                'key_columns': ['item_code'], 'label_column': 'item_name',
                'properties_map': {'unit': 'unit_name'},
            },
            {
                'target_kind': 'relation', 'target_id': 'belongs_to',
                'source_id': sa, 'schema': 'public', 'table': ta,
                'source_key_columns': ['item_code'], 'target_key_columns': ['dept_code'],
            },
        ],
    }


def test_ontology_edit_auto_rematerialize_fail_closed_and_t_plus_1_refresh(tmp_path):
    client, sources = _setup_project_with_wide_csvs(tmp_path)
    with client:
        etag = client.get('/api/projects/ontp/config').headers['etag']
        spec = _base_ontology_spec(sources)

        # 1. Save ontology v1 with auto_materialize=True -> zero-LLM materializes graph immediately
        put1 = client.put(
            '/api/projects/ontp/ontology',
            headers={'If-Match': etag},
            json={'spec': spec, 'auto_materialize': True},
        )
        assert put1.status_code == 200, put1.text
        body1 = put1.json()
        assert body1['ontology']['version_id'] == 'ont_v1'
        assert body1['ontology']['status'] == 'active'
        assert body1['materialization']['passed'] is True
        assert body1['materialization']['llm_calls'] == 0
        assert body1['materialization']['nodes'] == 4
        assert body1['materialization']['edges'] == 2

        graph1 = client.get('/api/projects/ontp/graph').json()
        assert graph1['total_nodes'] == 4 and graph1['total_edges'] == 2
        m1 = next(n for n in graph1['nodes'] if n['label'] == 'Revenue')
        assert m1['properties']['unit'] == ['CNY']

        # 2. Fail-closed edit: introduce invalid physical column -> ont_v2 fails, ont_v1 + graph1 remain intact!
        bad_spec = _base_ontology_spec(sources)
        bad_spec['mappings'][0]['key_columns'] = ['missing_column_xyz']
        etag = client.get('/api/projects/ontp/config').headers['etag']
        put_bad = client.put(
            '/api/projects/ontp/ontology',
            headers={'If-Match': etag},
            json={'spec': bad_spec, 'auto_materialize': True},
        )
        assert put_bad.status_code == 200, put_bad.text
        body_bad = put_bad.json()
        assert body_bad['ontology']['version_id'] == 'ont_v2'
        assert body_bad['ontology']['status'] == 'failed'
        assert body_bad['materialization']['passed'] is False
        assert body_bad['materialization']['active_version_id'] == 'ont_v1'
        assert body_bad['materialization']['diagnostics']

        # Active ontology and published graph are completely preserved!
        current = client.get('/api/projects/ontp/ontology').json()
        assert current['ontology']['version_id'] == 'ont_v1'
        assert client.get('/api/projects/ontp/graph').json()['total_nodes'] == 4

        # 3. T+1 source data refresh: add a new row to wide_a.csv, call /ontology/materialize (zero LLM)
        cfg = client.app.state.workspace.result_config('ontp')
        src_a = next(s for s in cfg.sources if s.id == sources['wide_a.csv'][0])
        Path(src_a.path).write_text(
            'dept_code,dept_name,item_code,item_name\nD1,Sales,M1,Revenue\nD2,Ops,M2,MAU\nD3,Finance,M3,EBITDA\n',
            encoding='utf-8',
        )
        etag = client.get('/api/projects/ontp/config').headers['etag']
        refreshed = client.post(
            '/api/projects/ontp/ontology/materialize',
            headers={'If-Match': etag},
            json={'version_id': 'ont_v1'},
        )
        assert refreshed.status_code == 200, refreshed.text
        assert refreshed.json()['materialization']['nodes'] == 6
        assert refreshed.json()['materialization']['edges'] == 3
        assert client.get('/api/projects/ontp/graph').json()['total_nodes'] == 6

        # 4. Export Ossie & OWL + import OWL prior skeleton
        ossie = client.get('/api/projects/ontp/ontology/export?format=ossie').json()
        assert set(ossie['files'].keys()) == {'semantic_model.yaml', 'ontology.yaml', 'mapping.yaml'}
        owl_ttl = client.get('/api/projects/ontp/ontology/export?format=owl_turtle').json()
        assert 'owl:Class' in owl_ttl['content']

        etag = client.get('/api/projects/ontp/config').headers['etag']
        imp = client.post(
            '/api/projects/ontp/ontology/import',
            headers={'If-Match': etag},
            json={'format': 'owl_turtle', 'content': owl_ttl['content'], 'auto_materialize': False},
        )
        assert imp.status_code == 200, imp.text
        assert imp.json()['ontology']['origin'] == 'owl_import'
        assert len(imp.json()['ontology']['spec']['concepts']) == 2


def test_yaml_edit_writes_back_to_relational_tables_and_consolidates_variants(tmp_path):
    import sqlite3
    import yaml

    client, sources = _setup_project_with_wide_csvs(tmp_path)
    with client:
        etag = client.get('/api/projects/ontp/config').headers['etag']
        seed = client.put(
            '/api/projects/ontp/ontology',
            headers={'If-Match': etag},
            json={'spec': _base_ontology_spec(sources), 'auto_materialize': True},
        )
        assert seed.status_code == 200, seed.text

        # 1. GET /ontology returns spec_yaml, derived_stats, and variant_summary
        res = client.get('/api/projects/ontp/ontology')
        assert res.status_code == 200, res.text
        data = res.json()
        assert 'spec_yaml' in data and 'concepts:' in data['spec_yaml']
        assert data['derived_stats']['total_nodes'] == 4
        assert data['derived_stats']['total_edges'] == 2
        assert data['derived_stats']['entity_counts']['Metric'] == 2

        # 2. Edit YAML with Chinese display_names and save -> writes atomically to SQLite tables
        parsed = yaml.safe_load(data['spec_yaml'])
        for c in parsed['concepts']:
            if c['name'] == 'Metric':
                c['display_name'] = '经营指标'
            elif c['name'] == 'Department':
                c['display_name'] = '业务部门'
        for r in parsed['relations']:
            if r['name'] == 'belongs_to':
                r['display_name'] = '归属业务部门'
        edited_yaml = yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False)

        etag = client.get('/api/projects/ontp/config').headers['etag']
        put_res = client.put(
            '/api/projects/ontp/ontology',
            headers={'If-Match': etag},
            json={'spec_yaml': edited_yaml, 'auto_materialize': False, 'activate': True},
        )
        assert put_res.status_code == 200, put_res.text
        saved = put_res.json()
        assert saved['ontology']['version_id'] == 'ont_v2'
        assert saved['ontology']['status'] == 'active'
        assert 'display_name: 经营指标' in saved['spec_yaml']

        # Verify SQLite 6-table relational write-back directly
        cfg = client.app.state.workspace.result_config('ontp')
        db_path = Path(cfg.output_dir) / 'ontology' / 'ontology.sqlite'
        conn = sqlite3.connect(str(db_path))
        rows = dict(conn.execute(
            "SELECT name, display_name FROM ontology_concept WHERE version_id = 'ont_v2'"
        ).fetchall())
        rel_rows = dict(conn.execute(
            "SELECT name, display_name FROM ontology_relation WHERE version_id = 'ont_v2'"
        ).fetchall())
        mapping_count = conn.execute(
            "SELECT COUNT(*) FROM ontology_mapping WHERE version_id = 'ont_v2'"
        ).fetchone()[0]
        conn.close()
        assert rows['Metric'] == '经营指标'
        assert rows['Department'] == '业务部门'
        assert rel_rows['belongs_to'] == '归属业务部门'
        assert mapping_count >= 4

        # 3. Business graph display_schema immediately picks up Chinese labels from active ontology
        graph_page = client.get('/api/projects/ontp/graph').json()
        entity_labels = {e['name']: e.get('display_label') for e in graph_page['display_schema']['entity_types']}
        rel_labels = {r['name']: r.get('display_label') for r in graph_page['display_schema']['relations']}
        assert entity_labels['Metric'] == '经营指标'
        assert entity_labels['Department'] == '业务部门'
        assert rel_labels['belongs_to'] == '归属业务部门'

        # 4. Add a __def_ variant via YAML, then collapse it via POST /consolidate-variants
        parsed['concepts'].append({
            'name': 'Metric__def_1234567890abcdef',
            'original_type': 'Metric',
            'display_name': '经营指标',
            'key_names': ['item_code'],
        })
        etag = client.get('/api/projects/ontp/config').headers['etag']
        v3_res = client.put(
            '/api/projects/ontp/ontology',
            headers={'If-Match': etag},
            json={'spec_yaml': yaml.safe_dump(parsed, allow_unicode=True, sort_keys=False), 'auto_materialize': False, 'activate': True},
        )
        assert v3_res.status_code == 200, v3_res.text
        assert v3_res.json()['variant_summary']['variant_concepts'] == 1

        etag = client.get('/api/projects/ontp/config').headers['etag']
        cons = client.post(
            '/api/projects/ontp/ontology/consolidate-variants',
            headers={'If-Match': etag},
            json={'auto_materialize': False, 'activate': False},
        )
        assert cons.status_code == 200, cons.text
        cons_data = cons.json()
        assert cons_data['consolidation']['concepts_before'] == 3
        assert cons_data['consolidation']['concepts_after'] == 2
        assert cons_data['variant_summary']['variant_concepts'] == 0

        # 5. Export editable YAML format
        exp_yaml = client.get('/api/projects/ontp/ontology/export?format=yaml')
        assert exp_yaml.status_code == 200
        assert exp_yaml.json()['format'] == 'yaml'
        assert 'display_name: 经营指标' in exp_yaml.json()['content']
