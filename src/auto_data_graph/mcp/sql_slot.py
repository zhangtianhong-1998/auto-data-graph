"""SQLGuard-protected SQL validation and read-only execution slots for external Agents.

Text-to-SQL generation stays external; this module enforces all enterprise data
boundaries internally:
- Static AST validation via SQLGuard (SELECT-only, no multi-statement, no
  write/DDL/comment bypass, authorized tables only, excluded columns stripped).
- Strict credential isolation (database passwords and DSNs never leave this layer).
- Bounded read-only execution inside adapter snapshots with row caps.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import math
import re
from typing import Any

import sqlglot
from sqlglot import exp

from auto_data_graph.contracts import ColumnSpec, TableSpec, canonical
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.query import QueryCompiler
from auto_data_graph.query.compiler import render_select
from auto_data_graph.query.guard import SQLGuard, assert_readonly_sql, is_write_or_mutation_sql
from auto_data_graph.retrieval.table_schema import _source_dialect
from auto_data_graph.runtime.config import open_sources
from auto_data_graph.runtime.goal import column_is_excluded, column_is_sensitive, source_in_goal
from auto_data_graph.sources.scoped import GoalScopedSource

MAX_RUNTIME_SQL_ROWS = 500
MAX_RUNTIME_SQL_BYTES = 262_144
MAX_RUNTIME_SQL_CHARS = 20_000
_WRITE_BLOCK_MESSAGE = (
    'Database write/DML/DDL operations (INSERT, UPDATE, DELETE, MERGE, DROP, ALTER, '
    'CREATE, TRUNCATE, etc.) are strictly forbidden; only single read-only SELECT queries are permitted.'
)


def _validate_parameters(parameters: dict[str, Any] | None) -> dict[str, Any]:
    if parameters is None:
        return {}
    if not isinstance(parameters, dict) or len(parameters) > 64:
        raise AutoDataGraphError('invalid_sql_parameters')
    for name, value in parameters.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', name):
            raise AutoDataGraphError('invalid_sql_parameters')
        if not isinstance(value, (str, int, float, bool, type(None))):
            raise AutoDataGraphError('invalid_sql_parameters')
        if isinstance(value, float) and not math.isfinite(value):
            raise AutoDataGraphError('invalid_sql_parameters')
    return dict(parameters)


def _referenced_tables(sql: str, dialect: str) -> list[str]:
    try:
        tree = sqlglot.parse_one(sql, read=dialect)
        names = {
            f'{tbl.db}.{tbl.name}' if tbl.db else tbl.name
            for tbl in tree.find_all(exp.Table)
            if tbl.name
        }
        return sorted(names)
    except Exception:
        return []


def _readonly_rejection_fields(code: str, sql: str, dialect: str) -> dict[str, Any]:
    if code == 'unsafe_sql' and is_write_or_mutation_sql(sql, dialect):
        return {
            'readonly_violation': True,
            'message': _WRITE_BLOCK_MESSAGE,
        }
    return {}


def _authorized_tables_for_source(workspace, pid: str, source_id: str):
    from auto_data_graph.web.execution import read_metadata

    config = workspace.result_config(pid)
    src_cfg = next((s for s in config.sources if s.id == source_id), None)
    if src_cfg is None:
        raise AutoDataGraphError('source_not_found')
    dialect = _source_dialect(src_cfg.kind)
    meta = read_metadata(workspace, pid)

    tables: list[TableSpec] = []
    physical_columns: dict[str, list[str]] = {}
    for tbl in meta.get('tables') or []:
        if tbl.get('source_id') != source_id:
            continue
        sch = tbl.get('schema') or 'public'
        tname = tbl['name']
        raw_cols = [c['name'] for c in (tbl.get('columns') or []) if isinstance(c, dict) and c.get('name')]
        probe = TableSpec(source_id=source_id, schema=sch, name=tname, columns=[ColumnSpec(name=c) for c in raw_cols])
        if config.goal and not source_in_goal(config.goal, probe):
            continue
        allowed_cols = [
            ColumnSpec(name=c['name'], data_type=c.get('data_type') or 'unknown',
                       nullable=bool(c.get('nullable', True)), primary_key=bool(c.get('primary_key', False)))
            for c in (tbl.get('columns') or [])
            if isinstance(c, dict) and c.get('name')
            and not column_is_sensitive(c['name'])
            and not (config.goal and column_is_excluded(config.goal, probe, c['name']))
        ]
        spec = TableSpec(source_id=source_id, schema=sch, name=tname, columns=allowed_cols)
        tables.append(spec)
        physical_columns[spec.qualified_name] = raw_cols

    return config, src_cfg, dialect, tables, physical_columns


def validate_project_sql(
    workspace,
    pid: str,
    *,
    source_id: str,
    sql: str,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Statically validate an external SQL statement through SQLGuard without hitting the DB."""
    if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_RUNTIME_SQL_CHARS:
        return {'valid': False, 'code': 'empty_sql' if not (isinstance(sql, str) and sql.strip()) else 'sql_too_long', 'source_id': source_id}

    try:
        params = _validate_parameters(parameters)
    except AutoDataGraphError as exc:
        return {'valid': False, 'code': exc.code, 'source_id': source_id}

    config, src_cfg, dialect, tables, physical_columns = _authorized_tables_for_source(workspace, pid, source_id)
    # Enforce read-only / anti-write AST guardrail even before catalog checks.
    try:
        assert_readonly_sql(sql, dialect, parameters=params, check_parameters=True)
    except AutoDataGraphError as exc:
        return {
            'valid': False,
            'code': exc.code,
            'source_id': source_id,
            'dialect': dialect,
            'fact_data_allowed': src_cfg.allow_fact_data is not False,
            **_readonly_rejection_fields(exc.code, sql, dialect),
        }

    if not tables:
        return {
            'valid': False,
            'code': 'metadata_refresh_required',
            'source_id': source_id,
            'dialect': dialect,
        }

    guard = SQLGuard(tables, dialect=dialect, physical_columns=physical_columns)
    try:
        validated = guard.validate(sql, params, operator='runtime_readonly_sql')
        tree = assert_readonly_sql(validated.sql, dialect, parameters=params, check_parameters=True)
        normalized_sql = render_select(tree, dialect)
    except AutoDataGraphError as exc:
        return {
            'valid': False,
            'code': exc.code,
            'source_id': source_id,
            'dialect': dialect,
            'fact_data_allowed': src_cfg.allow_fact_data is not False,
            **_readonly_rejection_fields(exc.code, sql, dialect),
        }

    return {
        'valid': True,
        'source_id': source_id,
        'dialect': dialect,
        'readonly_enforced': True,
        'normalized_sql': normalized_sql,
        'tables': _referenced_tables(normalized_sql, dialect),
        'fact_data_allowed': src_cfg.allow_fact_data is not False,
    }


def execute_project_readonly_sql(
    workspace,
    pid: str,
    *,
    source_id: str,
    sql: str,
    parameters: dict[str, Any] | None = None,
    max_rows: int = 100,
    source_credentials: dict[str, dict[str, Any]] | None = None,
    allow_execution: bool = True,
) -> dict[str, Any]:
    """Validate and execute a bounded read-only SQL query internally under SQLGuard."""
    if not allow_execution:
        return {'status': 'error', 'code': 'sql_execution_disabled', 'source_id': source_id}
    if not isinstance(sql, str) or not sql.strip():
        return {'status': 'error', 'code': 'empty_sql', 'source_id': source_id}
    if len(sql) > MAX_RUNTIME_SQL_CHARS:
        return {'status': 'error', 'code': 'sql_too_long', 'source_id': source_id}
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        return {'status': 'error', 'code': 'invalid_max_rows', 'source_id': source_id}
    try:
        params = _validate_parameters(parameters)
    except AutoDataGraphError as exc:
        return {'status': 'error', 'code': exc.code, 'source_id': source_id}
    bounded_rows = min(max_rows, MAX_RUNTIME_SQL_ROWS)

    config, src_cfg, dialect, cached_tables, cached_physical = _authorized_tables_for_source(workspace, pid, source_id)
    if src_cfg.allow_fact_data is False:
        return {'status': 'error', 'code': 'fact_data_forbidden', 'source_id': source_id, 'dialect': dialect}

    # Unconditional pre-connection read-only guardrail: writes/DDL/hints never open a DB connection.
    try:
        assert_readonly_sql(sql, dialect, parameters=params, check_parameters=True)
    except AutoDataGraphError as exc:
        return {
            'status': 'error',
            'code': exc.code,
            'source_id': source_id,
            'dialect': dialect,
            **_readonly_rejection_fields(exc.code, sql, dialect),
        }

    # First-pass static guard against cached authorized schema (including goal.source_scope)
    if cached_tables:
        first_guard = SQLGuard(cached_tables, dialect=dialect, physical_columns=cached_physical)
        try:
            first_guard.validate(sql, params, operator='runtime_readonly_sql')
        except AutoDataGraphError as exc:
            return {
                'status': 'error',
                'code': exc.code,
                'source_id': source_id,
                'dialect': dialect,
                **_readonly_rejection_fields(exc.code, sql, dialect),
            }

    # Open ONLY the target source adapter with strict lifecycle cleanup
    single_config = config.model_copy(update={'sources': [src_cfg]})
    with ExitStack() as stack:
        opened = open_sources(single_config, metadata_only=False, source_credentials=source_credentials)
        for adapter in opened:
            stack.callback(adapter.close)
        if not opened:
            return {'status': 'error', 'code': 'source_unavailable', 'source_id': source_id, 'dialect': dialect}
        raw_adapter = opened[0]
        adapter = GoalScopedSource(raw_adapter, config.goal) if config.goal else raw_adapter

        # Defense-in-depth second guard against live adapter schema minus goal scope,
        # goal-excluded columns, and default sensitive columns.
        live_tables = []
        for tbl in adapter.describe():
            if config.goal and not source_in_goal(config.goal, tbl):
                continue
            kept_cols = [
                col for col in tbl.columns
                if not column_is_sensitive(col.name)
                and not (config.goal and column_is_excluded(config.goal, tbl, col.name))
            ]
            live_tables.append(tbl.model_copy(update={'columns': kept_cols}))

        live_dialect = adapter.compiler.dialect
        if not live_tables:
            return {'status': 'error', 'code': 'unauthorized_object', 'source_id': source_id, 'dialect': live_dialect}

        compiler = QueryCompiler(
            live_tables,
            dialect=live_dialect,
            physical_columns=adapter.compiler.guard.physical_columns,
        )
        try:
            compiler.guard.validate(sql, params, operator='runtime_readonly_sql')
            tree = assert_readonly_sql(sql, live_dialect, parameters=params, check_parameters=True)
            requested_limit = None
            if limit_node := tree.args.get('limit'):
                expression = limit_node.expression
                if isinstance(expression, exp.Literal) and expression.is_int:
                    requested_limit = int(expression.this)
                elif isinstance(expression, exp.Placeholder):
                    requested_limit = params.get(expression.name)
                if type(requested_limit) is not int or requested_limit < 0:
                    raise AutoDataGraphError('invalid_result_limit')
            effective_limit = min(bounded_rows + 1, requested_limit) if requested_limit is not None else bounded_rows + 1
            bounded_sql = render_select(tree.limit(effective_limit, copy=True), live_dialect)
            validated = compiler.finish(bounded_sql, params, 'runtime_readonly_sql')
        except AutoDataGraphError as exc:
            return {
                'status': 'error',
                'code': exc.code,
                'source_id': source_id,
                'dialect': live_dialect,
                **_readonly_rejection_fields(exc.code, sql, live_dialect),
            }

        rows: list[list[Any]] = []
        columns: list[str] = []
        truncated = False
        byte_count = 0
        try:
            with adapter.snapshot():
                with closing(adapter.execute(validated, row_limit=bounded_rows + 1)) as stream:
                    for batch in stream:
                        with batch:
                            if not columns:
                                columns = list(batch.columns)
                            for row in batch:
                                row_list = list(row)
                                row_size = len(canonical(row_list).encode('utf-8'))
                                if len(rows) >= bounded_rows or byte_count + row_size > MAX_RUNTIME_SQL_BYTES:
                                    truncated = True
                                    break
                                rows.append(row_list)
                                byte_count += row_size
                            if truncated:
                                break
        except AutoDataGraphError as exc:
            return {'status': 'error', 'code': exc.code, 'source_id': source_id, 'dialect': live_dialect}
        except Exception:
            return {'status': 'error', 'code': 'query_execution_failed', 'source_id': source_id, 'dialect': live_dialect}

    return {
        'status': 'ok',
        'source_id': source_id,
        'dialect': live_dialect,
        'readonly_enforced': True,
        'normalized_sql': validated.sql,
        'tables': _referenced_tables(validated.sql, live_dialect),
        'columns': columns,
        'rows': rows,
        'row_count': len(rows),
        'truncated': truncated,
    }
