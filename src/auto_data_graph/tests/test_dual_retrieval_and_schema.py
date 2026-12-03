"""Tests for decoupled ontology retrieval (Ossie slice), dual-path graph context, and SQL-ready table schema."""
from __future__ import annotations

from fastapi.testclient import TestClient

from auto_data_graph.web.app import create_app


def _build_project(tmp_path):
    client = TestClient(create_app(tmp_path / 'workspace', frontend_dir=tmp_path / 'missing'))
    assert client.post('/api/projects', json={'name': 'dual retrieval', 'project_id': 'dual'}).status_code == 201
    ws = client.app.state.workspace
    cfg = ws.get_config('dual')
    # Disable external embedding calls and exclude a sensitive column
    ws.save_config('dual', {
        **cfg,
        'embedding': {'provider': 'none'},
        'goal': {**cfg.get('goal', {}), 'excluded_columns': ['secret_note']},
    })
    etag = client.get('/api/projects/dual/config').headers['etag']

    # Upload wide table with unmapped SQL measure column (amount) and excluded column (secret_note)
    r1 = client.post(
        '/api/projects/dual/files',
        headers={'If-Match': etag},
        files={'file': (
            'ops_wide.csv',
            b'dept_code,dept_name,item_code,item_name,amount,secret_note\n'
            b'D1,Sales,M1,Revenue,1000,TOP_SECRET_1\n'
            b'D2,Engineering,M2,Latency,50,TOP_SECRET_2\n',
            'text/csv',
        )},
    )
    assert r1.status_code == 201, r1.text
    etag = r1.headers['etag']

    # Upload a bound knowledge document explaining ops_wide
    r2 = client.post(
        '/api/projects/dual/files',
        headers={'If-Match': etag},
        files={'file': (
            'guide.md',
            b'---\nid: ops-guide\npurpose: data_description\n---\n# Guide\nRevenue is measured in CNY.\n',
            'text/markdown',
        )},
    )
    assert r2.status_code == 201, r2.text

    meta = client.post('/api/projects/dual/metadata/refresh').json()
    tbl = next(t for t in meta['tables'] if t['name'] == 'ops_wide')
    sid = tbl['source_id']

    spec = {
        'name': 'OpsOntology',
        'description': 'Operations wide table ontology',
        'concepts': [
            {
                'name': 'Department',
                'kind': 'entity',
                'description': 'Organization unit',
                'key_names': ['dept_code'],
                'surface_names': ['部门', 'Team'],
                'properties': [{'name': 'label', 'datatype': 'String', 'is_label': True}],
            },
            {
                'name': 'Metric',
                'kind': 'entity',
                'description': 'Business indicator',
                'key_names': ['item_code'],
                'surface_names': ['指标', 'KPI'],
                'properties': [{'name': 'label', 'datatype': 'String', 'is_label': True}],
            },
        ],
        'relations': [{
            'name': 'owned_by',
            'source_concept': 'Metric',
            'target_concept': 'Department',
            'relation_role': 'containment',
            'hierarchy_orientation': 'child_to_parent',
            'description': 'Metric owned by department',
        }],
        'mappings': [
            {
                'target_kind': 'entity', 'target_id': 'Department',
                'source_id': sid, 'schema': 'public', 'table': 'ops_wide',
                'key_columns': ['dept_code'], 'label_column': 'dept_name',
            },
            {
                'target_kind': 'entity', 'target_id': 'Metric',
                'source_id': sid, 'schema': 'public', 'table': 'ops_wide',
                'key_columns': ['item_code'], 'label_column': 'item_name',
            },
            {
                'target_kind': 'relation', 'target_id': 'owned_by',
                'source_id': sid, 'schema': 'public', 'table': 'ops_wide',
                'source_key_columns': ['item_code'], 'target_key_columns': ['dept_code'],
            },
        ],
        'rules': [{
            'rule_kind': 'constraint',
            'target_id': 'Metric',
            'name': 'positive_amount',
            'expression': 'amount >= 0',
            'trigger_keywords': ['金额', 'KPI'],
        }],
    }
    etag = client.get('/api/projects/dual/config').headers['etag']
    put = client.put(
        '/api/projects/dual/ontology',
        headers={'If-Match': etag},
        json={'spec': spec, 'auto_materialize': True},
    )
    assert put.status_code == 200 and put.json()['materialization']['passed'] is True
    assert client.post('/api/projects/dual/retrieval/sync').status_code == 200
    return client, sid


def test_ontology_retrieval_returns_pruned_ossie_slice_metapaths_and_tables(tmp_path):
    client, sid = _build_project(tmp_path)
    with client:
        res = client.post('/api/projects/dual/ontology/retrieve', json={
            'query': 'KPI 指标归属',
            'top_k_concepts': 4,
            'max_hops': 1,
            'include_mappings': True,
        })
        assert res.status_code == 200, res.text
        data = res.json()
        assert data['ontology_version'] == 'ont_v1'
        assert any(c['concept'] == 'Metric' for c in data['matched_concepts'])
        assert 'Department' in data['expanded_concepts'] or any(c['concept'] == 'Department' for c in data['matched_concepts'])
        assert data['ontology_slice']['format'] == 'apache-ossie-slice.v1'
        assert any(mp['relation'] == 'owned_by' for mp in data['meta_paths'])
        assert any(r['name'] == 'positive_amount' for r in data['constraints'])
        assert {'source_id': sid, 'schema': 'public', 'table': 'ops_wide'} in data['referenced_tables']


def test_dual_path_graph_context_isolates_structural_evidence_and_cooccurrence_clues(tmp_path):
    client, _ = _build_project(tmp_path)
    with client:
        ont = client.post('/api/projects/dual/ontology/retrieve', json={'query': 'Metric'}).json()
        res = client.post('/api/projects/dual/retrieval/dual-context', json={
            'query': 'Revenue',
            'meta_paths': ont['meta_paths'],
            'hops': 1,
            'semantic_top_k': 6,
            'cooccurrence_top_k': 6,
        })
        assert res.status_code == 200, res.text
        ctx = res.json()
        assert ctx['format'] == 'auto-data-graph.agent-context.v2'
        assert ctx['ontology_version'] == 'ont_v1'
        assert ctx['meta_path_guided'] is True

        # Path A: Structural evidence has Revenue + Sales connected by verified owned_by edge
        struct = ctx['structural_evidence']
        struct_labels = {n['display_name'] for n in struct['nodes']}
        assert {'Revenue', 'Sales'} <= struct_labels
        assert any(e['relation'] == 'owned_by' for e in struct['edges'])

        # Path B: Semantic/co-occurrence clues surface Latency / Engineering from the same wide table
        # strictly separated from structural_evidence.edges!
        sem = ctx['semantic_expansions']
        assert sem['counts']['co_occurrence'] >= 1
        clue_labels = {c['label'] for c in sem['clues']}
        assert clue_labels & {'Latency', 'Engineering'}
        assert all(c['evidence_level'] == 'semantic_clue' for c in sem['clues'])
        assert all(c['node_id'] not in {n['id'] for n in struct['nodes']} for c in sem['clues'])
        assert 'TOP_SECRET' not in str(ctx)


def test_table_schema_api_exposes_sql_ready_columns_reverse_bindings_and_hides_excluded(tmp_path):
    client, sid = _build_project(tmp_path)
    with client:
        res = client.post('/api/projects/dual/schema/tables', json={
            'tables': [{'source_id': sid, 'schema': 'public', 'table': 'ops_wide'}],
            'include_ontology_bindings': True,
            'include_documents': True,
        })
        assert res.status_code == 200, res.text
        body = res.json()
        assert body['ontology_version'] == 'ont_v1'
        assert len(body['tables']) == 1
        tbl = body['tables'][0]
        assert tbl['dialect'] == 'sqlite'
        assert tbl['fact_data_allowed'] is True
        col_map = {c['name']: c for c in tbl['columns']}

        # Unmapped SQL measure column 'amount' IS visible for SQL generation!
        assert 'amount' in col_map
        assert col_map['amount']['ontology_bindings'] == []

        # Excluded column 'secret_note' MUST NOT be exposed!
        assert 'secret_note' not in col_map

        # Mapped columns carry reverse ontology bindings!
        assert any(b['concept'] == 'Metric' and b['role'] == 'identity_key' for b in col_map['item_code']['ontology_bindings'])
        assert any(b['concept'] == 'Department' and b['role'] == 'label' for b in col_map['dept_name']['ontology_bindings'])

        # Mounted knowledge document is attached
        assert any(d['name'] == 'guide.md' for d in tbl['attached_documents'])
