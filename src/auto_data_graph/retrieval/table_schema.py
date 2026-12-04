"""SQL-ready physical table schema access for downstream Agents & external Text-to-SQL."""
from __future__ import annotations

from typing import Any, Sequence

from auto_data_graph.ontology.materialize import ensure_project_ontology
from auto_data_graph.ontology.store import OntologyStore, ontology_db_path
from auto_data_graph.runtime.goal import column_is_excluded, column_is_sensitive, source_in_goal
from auto_data_graph.contracts import ColumnSpec, TableSpec


_KIND_TO_DIALECT = {
    'mysql_database': 'mysql',
    'gauss_database': 'postgres',
    'opengauss_database': 'postgres',
    'postgres_database': 'postgres',
    'sqlite_database': 'sqlite',
    'csv_file': 'sqlite',
    'excel_workbook': 'sqlite',
    'memory': 'sqlite',
}


def _source_dialect(kind: str) -> str:
    return _KIND_TO_DIALECT.get(str(kind or '').lower(), 'postgres')


def _doc_matches_table(file_rec: dict[str, Any], source_id: str, schema: str, table: str) -> bool:
    if file_rec.get('kind') not in {'markdown', 'document', 'text', 'md'}:
        return False
    scope = file_rec.get('scope') or {}
    s_ids = set(scope.get('source_ids') or [])
    tables = set(scope.get('tables') or [])
    if not s_ids and not tables:
        return True  # Global project knowledge document applies to all tables
    if s_ids and source_id not in s_ids:
        return False
    if not tables:
        return True
    candidates = {
        table,
        f'{schema}.{table}',
        f'{source_id}:{schema}.{table}',
        f'{source_id}.{schema}.{table}',
        f'{source_id}.{table}',
    }
    return bool(tables & candidates)


def get_table_schema(
    workspace,
    pid: str,
    *,
    tables: Sequence[dict[str, Any]] | None = None,
    include_ontology_bindings: bool = True,
    include_documents: bool = True,
    ontology_version: str | None = None,
) -> dict[str, Any]:
    """Return SQL-ready complete authorized schemas for requested tables from cached metadata.

    Never opens live database connections and never exposes excluded columns or raw rows.
    """
    from auto_data_graph.web.execution import read_metadata

    config = workspace.result_config(pid)
    meta = read_metadata(workspace, pid)
    source_by_id = {s.id: s for s in config.sources}

    reverse_bindings: dict[tuple[str, str, str], dict[str, list[dict[str, Any]]]] = {}
    active_ont_ver: str | None = ontology_version
    if include_ontology_bindings:
        ont_rec = ensure_project_ontology(pid, config)
        store = OntologyStore(ontology_db_path(config.output_dir))
        if ontology_version:
            reverse_bindings = store.table_ontology_bindings(pid, version_id=ontology_version)
        elif ont_rec is not None:
            active_ont_ver = ont_rec.version_id
            reverse_bindings = store.table_ontology_bindings(pid, version_id=ont_rec.version_id)

    project_files = []
    if include_documents:
        try:
            proj = workspace.get(pid)
            project_files = list(proj.get('files') or [])
        except Exception:
            project_files = []

    requested: list[dict[str, str]] = [
        {
            'source_id': str(t.get('source_id') or '').strip(),
            'schema': str(t.get('schema') or t.get('schema_name') or '').strip(),
            'table': str(t.get('table') or t.get('name') or '').strip(),
        }
        for t in (tables or [])
        if isinstance(t, dict)
    ]

    def matches_request(tbl: dict[str, Any]) -> bool:
        if not requested:
            return True
        for req in requested:
            if req['source_id'] and req['source_id'] != tbl['source_id']:
                continue
            if req['schema'] and req['schema'] != tbl['schema']:
                continue
            if req['table'] and req['table'] != tbl['name']:
                continue
            return True
        return False

    results: list[dict[str, Any]] = []
    for tbl in meta.get('tables') or []:
        if not matches_request(tbl):
            continue
        sid = tbl['source_id']
        sch = tbl.get('schema') or 'public'
        tname = tbl['name']
        src_cfg = source_by_id.get(sid)
        src_kind = src_cfg.kind if src_cfg else 'unknown'
        dialect = _source_dialect(src_kind)
        fact_allowed = (src_cfg.allow_fact_data is not False) if src_cfg else False

        # Filter out goal-excluded tables/columns and default sensitive columns defensively
        tspec = TableSpec(
            source_id=sid,
            schema=sch,
            name=tname,
            columns=[ColumnSpec(name=c['name']) for c in (tbl.get('columns') or []) if isinstance(c, dict) and c.get('name')],
        )
        if config.goal and not source_in_goal(config.goal, tspec):
            continue
        col_bindings = reverse_bindings.get((sid, sch, tname), {})
        columns_out: list[dict[str, Any]] = []
        primary_keys: list[str] = []
        for col in tbl.get('columns') or []:
            cname = col.get('name')
            if not cname:
                continue
            if column_is_sensitive(cname):
                continue
            if config.goal and column_is_excluded(config.goal, tspec, cname):
                continue
            if col.get('primary_key'):
                primary_keys.append(cname)
            col_entry: dict[str, Any] = {
                'name': cname,
                'data_type': col.get('data_type') or 'unknown',
                'nullable': bool(col.get('nullable', True)),
                'primary_key': bool(col.get('primary_key', False)),
                'comment': col.get('comment') or '',
            }
            if include_ontology_bindings:
                col_entry['ontology_bindings'] = col_bindings.get(cname, [])
            columns_out.append(col_entry)

        attached_docs: list[dict[str, Any]] = []
        if include_documents:
            for f in project_files:
                if _doc_matches_table(f, sid, sch, tname):
                    attached_docs.append({
                        'file_id': f.get('file_id'),
                        'name': f.get('name'),
                        'purpose': f.get('purpose'),
                        'scope': f.get('scope') or {},
                    })

        results.append({
            'source_id': sid,
            'source_kind': src_kind,
            'dialect': dialect,
            'fact_data_allowed': fact_allowed,
            'supports_sql': True,
            'schema': sch,
            'table': tname,
            'qualified_name': f'{sch}.{tname}',
            'comment': tbl.get('comment') or '',
            'primary_keys': primary_keys,
            'unique_keys': list(tbl.get('unique_keys') or []),
            'foreign_keys': list(tbl.get('foreign_keys') or []),
            'columns': columns_out,
            'attached_documents': attached_docs,
        })

    return {
        'project_id': pid,
        'ontology_version': active_ont_ver,
        'requires_refresh': bool(meta.get('requires_refresh')),
        'tables': results,
    }
