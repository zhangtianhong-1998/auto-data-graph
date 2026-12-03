"""Metadata neighborhood traversal stays bounded and respects chain mode."""
from auto_data_graph.web.execution import _metadata_neighborhood


def ids(graph):
    return {node['id'] for node in graph['nodes']}


def test_metadata_traversal_happens_before_response_limit():
    view = {
        'nodes': [{'id': f'n{i}', 'kind': 'Column', 'layer': 'metadata'} for i in range(1005)],
        'edges': [{'source': 'n0', 'target': 'n1002'}, {'source': 'n1002', 'target': 'n1003'},
                  {'source': 'n1003', 'target': 'n1004'}],
    }
    focused = _metadata_neighborhood(view, 'n0', 2)
    assert ids(focused) == {'n0', 'n1002', 'n1003'}
    assert len(focused['edges']) == 2 and focused['focus_neighbor_count'] == 2
    assert focused['total_nodes'] == 1005 and not focused['truncated']


def test_metadata_chain_view_excludes_siblings_but_keeps_direct_shared_target():
    view = {
        'nodes': [{'id': nid, 'layer': 'metadata'} for nid in ('a', 'table', 'sibling', 'database')],
        'edges': [{'source': 'a', 'target': 'table'}, {'source': 'sibling', 'target': 'table'},
                  {'source': 'table', 'target': 'database'}],
    }
    graph = _metadata_neighborhood(view, 'a', 2, 'chains')
    assert ids(graph) == {'a', 'table', 'database'}
    assert graph['focus_traversal'] == 'chains' and graph['focus_neighbor_count'] == 2
