"""Tests for read-only Runtime MCP Server and internal SQLGuard SQL validation/execution slots."""
from __future__ import annotations

import asyncio
import json

import pytest

from auto_data_graph.cli import parser as cli_parser
from auto_data_graph.mcp import RuntimeMCPService, create_runtime_mcp_server
from auto_data_graph.tests.test_dual_retrieval_and_schema import _build_project


def test_runtime_mcp_exposes_exact_readonly_tools_manifest_and_end_to_end_agent_flow(tmp_path):
    client, sid = _build_project(tmp_path)
    with client:
        ws = client.app.state.workspace
        service = RuntimeMCPService(ws, 'dual', allow_sql_execution=True)
        server = create_runtime_mcp_server(service)

        async def exercise():
            tools = await server.list_tools()
            tool_names = {t.name for t in tools}
            assert tool_names == {
                'retrieve_ontology',
                'retrieve_graph_context',
                'get_table_schema',
                'validate_sql',
                'execute_readonly_sql',
            }

            resources = await server.list_resources()
            assert any(str(r.uri) == 'adg://project-manifest' for r in resources)

            manifest_contents = await server.read_resource('adg://project-manifest')
            manifest_raw = manifest_contents[0].content if hasattr(manifest_contents[0], 'content') else str(manifest_contents[0])
            manifest = json.loads(manifest_raw)
            assert manifest['project_id'] == 'dual'
            assert manifest['ontology_version'] == 'ont_v1'
            assert manifest['sql_execution_enabled'] is True

            def call(name, args):
                return server.call_tool(name, args)

            def parse(result):
                # FastMCP may return (content_blocks, structured_dict) or content_blocks
                if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
                    return result[1]
                blocks = result[0] if isinstance(result, tuple) else result
                return json.loads(blocks[0].text)

            # 1. Ontology recall -> Apache Ossie slice + meta_paths + referenced_tables
            ont = parse(await call('retrieve_ontology', {'query': 'KPI 指标'}))
            assert ont['ontology_slice']['format'] == 'apache-ossie-slice.v1'
            assert ont['referenced_tables']

            # 2. Dual-path graph context recall guided by ontology meta_paths
            ctx = parse(await call('retrieve_graph_context', {
                'query': 'Revenue',
                'meta_paths': ont['meta_paths'],
                'hops': 1,
            }))
            assert ctx['format'] == 'auto-data-graph.agent-context.v2'
            assert ctx['structural_evidence']['nodes']
            assert ctx['semantic_expansions']['counts']['co_occurrence'] >= 1

            # 3. Physical table schema lookup before writing SQL
            schema = parse(await call('get_table_schema', {'tables': ont['referenced_tables']}))
            cols = {c['name'] for c in schema['tables'][0]['columns']}
            assert 'amount' in cols and 'secret_note' not in cols

            # 4. SQLGuard static validation + safe bounded execution
            sql = 'SELECT item_name, amount FROM public.ops_wide WHERE item_code = :code'
            v = parse(await call('validate_sql', {'source_id': sid, 'sql': sql, 'parameters': {'code': 'M1'}}))
            assert v['valid'] is True

            ex = parse(await call('execute_readonly_sql', {
                'source_id': sid, 'sql': sql, 'parameters': {'code': 'M1'}, 'max_rows': 10,
            }))
            assert ex['status'] == 'ok'
            assert ex['columns'] == ['item_name', 'amount']
            assert ex['rows'] == [['Revenue', '1000']]
            assert ex['truncated'] is False

        asyncio.run(exercise())


@pytest.mark.parametrize('bad_sql', [
    'DELETE FROM public.ops_wide',
    'SELECT secret_note FROM public.ops_wide',
    'SELECT item_name FROM public.other_table',
    'SELECT item_name FROM public.ops_wide; DROP TABLE public.ops_wide',
    '/* outer /* nested */ */ SELECT item_name FROM public.ops_wide',
    'WITH d AS (DELETE FROM public.ops_wide RETURNING item_code) SELECT item_code FROM d',
])
def test_sqlguard_blocks_unsafe_or_excluded_queries_in_mcp_and_rest(tmp_path, bad_sql):
    client, sid = _build_project(tmp_path)
    with client:
        ws = client.app.state.workspace
        service = RuntimeMCPService(ws, 'dual', allow_sql_execution=True)

        v_mcp = service.validate_sql(sid, bad_sql)
        assert v_mcp['valid'] is False
        assert 'TOP_SECRET' not in json.dumps(v_mcp)

        ex_mcp = service.execute_readonly_sql(sid, bad_sql)
        assert ex_mcp['status'] == 'error'
        assert 'TOP_SECRET' not in json.dumps(ex_mcp)

        # REST endpoints enforce the exact same SQLGuard interception
        v_rest = client.post('/api/projects/dual/sql/validate', json={'source_id': sid, 'sql': bad_sql})
        assert v_rest.status_code == 200 and v_rest.json()['valid'] is False
        ex_rest = client.post('/api/projects/dual/sql/execute', json={'source_id': sid, 'sql': bad_sql})
        assert ex_rest.status_code == 200 and ex_rest.json()['status'] == 'error'
        assert 'TOP_SECRET' not in ex_rest.text


def test_sql_execution_can_be_disabled_by_policy_and_cli_parses_mcp_serve(tmp_path):
    client, sid = _build_project(tmp_path)
    with client:
        ws = client.app.state.workspace
        readonly_service = RuntimeMCPService(ws, 'dual', allow_sql_execution=False)
        sql = 'SELECT item_name FROM public.ops_wide'
        assert readonly_service.validate_sql(sid, sql)['valid'] is True
        blocked = readonly_service.execute_readonly_sql(sid, sql)
        assert blocked['status'] == 'error' and blocked['code'] == 'sql_execution_disabled'

    args = cli_parser().parse_args([
        'mcp-serve', '--workspace', str(tmp_path), '--project', 'dual',
        '--transport', 'streamable-http', '--port', '8099', '--disable-sql-execution',
    ])
    assert args.command == 'mcp-serve'
    assert args.project == 'dual'
    assert args.transport == 'streamable-http'
    assert args.port == 8099
    assert args.disable_sql_execution is True
