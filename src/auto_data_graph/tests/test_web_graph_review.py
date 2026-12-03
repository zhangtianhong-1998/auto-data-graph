"""Shared workbench client fixtures for graph identity review tests."""
import pytest
from fastapi.testclient import TestClient

from auto_data_graph.web.app import create_app


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path / 'workspace', frontend_dir=tmp_path / 'missing')) as client:
        assert client.post('/api/projects', json={'name': 'graph review', 'project_id': 'p'}).status_code == 201
        # Identity review queries use the term index and run with no embedding service.
        workspace = client.app.state.workspace
        config = workspace.get_config('p')
        workspace.save_config('p', {**config, 'embedding': {'provider': 'none'}})
        yield client


def revision(client):
    return {'If-Match': client.get('/api/projects/p/config').headers['etag']}


def test_new_workbench_project_defaults_to_goal_driven_vocabulary(client):
    config = client.get('/api/projects/p/config').json()
    assert config['goal']['entity_kinds'] == config['goal']['relation_kinds'] == []
