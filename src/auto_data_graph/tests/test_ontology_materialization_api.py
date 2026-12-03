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
