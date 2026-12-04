"""Read-only Runtime MCP Server exposing ontology, dual-path graph context, schema, and SQLGuard slots.

Strictly separate from the construction-time write MCP server (`construction/mcp_server.py`).
External Agents (and external Text-to-SQL pipelines) consume:
- Resource: `adg://project-manifest`
- Tools:
  1. `retrieve_ontology`      -> pruned Apache Ossie slice + meta_paths + constraints
  2. `retrieve_graph_context` -> dual-path agent-context.v2 (structural_evidence + semantic_expansions)
  3. `get_table_schema`       -> SQL-ready authorized table schemas + reverse ontology_bindings
  4. `validate_sql`           -> static SQLGuard AST interception
  5. `execute_readonly_sql`   -> SQLGuard-guarded read-only SQL execution (zero credential exposure)
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.ontology import OntologyStore, ontology_db_path
from auto_data_graph.ontology.materialize import ensure_project_ontology
from auto_data_graph.retrieval import (
    get_table_schema as _get_table_schema,
    resolve_embedder,
    retrieve_dual_graph_context,
    retrieve_ontology as _retrieve_ontology,
)
from auto_data_graph.retrieval.table_schema import _source_dialect
from auto_data_graph.web.construction_graph import project_retriever
from auto_data_graph.web.execution import read_metadata
from auto_data_graph.web.workspace import Workspace

from .sql_slot import execute_project_readonly_sql, validate_project_sql


class RuntimeMCPService:
    """Stateless read-only service backing the external Agent Runtime MCP Server."""

    def __init__(
        self,
        workspace: Workspace,
        project_id: str,
        *,
        allow_sql_execution: bool = True,
        source_credentials: dict[str, dict[str, Any]] | None = None,
        embedding_api_key: str | None = None,
    ):
        self.workspace = workspace
        self.project_id = project_id
        self.allow_sql_execution = allow_sql_execution
        self.source_credentials = source_credentials
        self.embedding_api_key = embedding_api_key

    def manifest(self) -> dict[str, Any]:
        with self.workspace.lock(self.project_id):
            proj = self.workspace.get(self.project_id)
            config = self.workspace.result_config(self.project_id)
            ont = ensure_project_ontology(self.project_id, config)
            return {
                'format': 'auto-data-graph.runtime-manifest.v1',
                'project_id': self.project_id,
                'project_name': proj.get('name', self.project_id),
                'ontology_version': ont.version_id if ont else None,
                'graph_version': ont.materialized_graph_version if ont else None,
                'access_scopes': list(config.scopes),
                'sql_execution_enabled': self.allow_sql_execution,
                'readonly_only': True,
                'writes_forbidden': True,
                'sources': [
                    {
                        'source_id': s.id,
                        'kind': s.kind,
                        'dialect': _source_dialect(s.kind),
                        'fact_data_allowed': s.allow_fact_data is not False,
                    }
                    for s in config.sources
                ],
                'recommended_flow': [
                    '1. Call retrieve_ontology(query) for Apache Ossie concepts, constraints, meta_paths, and table pointers.',
                    '2. Call retrieve_graph_context(query, meta_paths=...) for verified structural instance evidence and separate semantic clues.',
                    '3. Call get_table_schema(tables=...) to inspect full authorized physical columns and dialect before generating SQL.',
                    '4. Call validate_sql / execute_readonly_sql to run read-only SQL under SQLGuard protection.',
                ],
            }

    def retrieve_ontology(
        self,
        query: str = '',
        *,
        version: str | None = None,
        top_k_concepts: int = 8,
        max_hops: int = 1,
        include_mappings: bool = True,
    ) -> dict[str, Any]:
        with self.workspace.lock(self.project_id):
            self.workspace.get(self.project_id)
            config = self.workspace.result_config(self.project_id)
            store = OntologyStore(ontology_db_path(config.output_dir))
            record = store.get_version(self.project_id, version) if version else ensure_project_ontology(self.project_id, config)
            if record is None:
                return {'status': 'error', 'code': 'ontology_version_not_found'}
            meta = read_metadata(self.workspace, self.project_id)
            embedder = None
            if config.embedding.provider != 'none':
                try:
                    embedder = resolve_embedder(config.embedding, api_key=self.embedding_api_key)
                except Exception:
                    embedder = None
            return _retrieve_ontology(
                record.spec,
                query,
                version_id=record.version_id,
                top_k_concepts=top_k_concepts,
                max_hops=max_hops,
                include_mappings=include_mappings,
                tables=meta.get('tables') or [],
                embedder=embedder,
            )

    def retrieve_graph_context(
        self,
        query: str,
        *,
        version: str | None = None,
        ontology_version: str | None = None,
        meta_paths: list[dict[str, Any]] | None = None,
        hops: int = 2,
        limit: int = 24,
        semantic_top_k: int = 8,
        cooccurrence_top_k: int = 8,
        method: str = 'hybrid',
        business_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.workspace.lock(self.project_id):
            self.workspace.get(self.project_id)
            config = self.workspace.result_config(self.project_id)
            try:
                retriever, _ = project_retriever(
                    config,
                    embedding_api_key=self.embedding_api_key,
                    **({'expected_version': version} if version is not None else {}),
                )
            except AutoDataGraphError as exc:
                return {'status': 'error', 'code': exc.code}
            ont_ver = ontology_version
            if ont_ver is None:
                active_ont = ensure_project_ontology(self.project_id, config)
                ont_ver = active_ont.version_id if active_ont else None
            return retrieve_dual_graph_context(
                retriever,
                query,
                scopes=config.scopes,
                version=getattr(retriever, 'version_id', None) or version,
                ontology_version=ont_ver,
                meta_paths=meta_paths,
                hops=hops,
                limit=limit,
                semantic_top_k=semantic_top_k,
                cooccurrence_top_k=cooccurrence_top_k,
                method=method,
                business_context=business_context,
                sources=config.sources,
            )

    def get_table_schema(
        self,
        *,
        tables: list[dict[str, Any]] | None = None,
        include_ontology_bindings: bool = True,
        include_documents: bool = True,
        ontology_version: str | None = None,
    ) -> dict[str, Any]:
        with self.workspace.lock(self.project_id):
            self.workspace.get(self.project_id)
            return _get_table_schema(
                self.workspace,
                self.project_id,
                tables=tables,
                include_ontology_bindings=include_ontology_bindings,
                include_documents=include_documents,
                ontology_version=ontology_version,
            )

    def validate_sql(
        self,
        source_id: str,
        sql: str,
        *,
        parameters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.workspace.lock(self.project_id):
            self.workspace.get(self.project_id)
            try:
                return validate_project_sql(
                    self.workspace,
                    self.project_id,
                    source_id=source_id,
                    sql=sql,
                    parameters=parameters,
                )
            except AutoDataGraphError as exc:
                return {'valid': False, 'code': exc.code, 'source_id': source_id}

    def execute_readonly_sql(
        self,
        source_id: str,
        sql: str,
        *,
        parameters: dict[str, Any] | None = None,
        max_rows: int = 100,
    ) -> dict[str, Any]:
        with self.workspace.lock(self.project_id):
            self.workspace.get(self.project_id)
            try:
                return execute_project_readonly_sql(
                    self.workspace,
                    self.project_id,
                    source_id=source_id,
                    sql=sql,
                    parameters=parameters,
                    max_rows=max_rows,
                    source_credentials=self.source_credentials,
                    allow_execution=self.allow_sql_execution,
                )
            except AutoDataGraphError as exc:
                return {'status': 'error', 'code': exc.code, 'source_id': source_id}


def create_runtime_mcp_server(service: RuntimeMCPService) -> FastMCP:
    """Create a FastMCP server exposing the read-only runtime Agent semantic & SQLGuard suite."""
    import anyio
    from functools import partial

    server = FastMCP('auto-data-graph-runtime', stateless_http=True, json_response=True)

    @server.resource('adg://project-manifest')
    async def project_manifest() -> str:
        """Read project ontology/graph versions, authorized data sources, dialects, and workflow hints."""
        data = await anyio.to_thread.run_sync(service.manifest)
        return json.dumps(data, ensure_ascii=False, indent=2)

    @server.tool()
    async def retrieve_ontology(
        query: str = '',
        version: str | None = None,
        top_k_concepts: int = 8,
        max_hops: int = 1,
        include_mappings: bool = True,
    ) -> dict[str, Any]:
        """Search the project ontology and return a pruned Apache Ossie slice, meta_paths, constraints, and table refs."""
        return await anyio.to_thread.run_sync(
            partial(
                service.retrieve_ontology,
                query,
                version=version,
                top_k_concepts=top_k_concepts,
                max_hops=max_hops,
                include_mappings=include_mappings,
            )
        )

    @server.tool()
    async def retrieve_graph_context(
        query: str,
        version: str | None = None,
        ontology_version: str | None = None,
        meta_paths: list[dict[str, Any]] | None = None,
        hops: int = 2,
        limit: int = 24,
        semantic_top_k: int = 8,
        cooccurrence_top_k: int = 8,
        method: Literal['hybrid', 'keyword', 'vector'] = 'hybrid',
        business_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dual-path instance graph retrieval returning verified structural_evidence separately from semantic_expansions."""
        return await anyio.to_thread.run_sync(
            partial(
                service.retrieve_graph_context,
                query,
                version=version,
                ontology_version=ontology_version,
                meta_paths=meta_paths,
                hops=hops,
                limit=limit,
                semantic_top_k=semantic_top_k,
                cooccurrence_top_k=cooccurrence_top_k,
                method=method,
                business_context=business_context,
            )
        )

    @server.tool()
    async def get_table_schema(
        tables: list[dict[str, Any]] | None = None,
        include_ontology_bindings: bool = True,
        include_documents: bool = True,
        ontology_version: str | None = None,
    ) -> dict[str, Any]:
        """Return complete authorized SQL-ready physical table schemas, dialects, ontology column bindings, and mounted docs."""
        return await anyio.to_thread.run_sync(
            partial(
                service.get_table_schema,
                tables=tables,
                include_ontology_bindings=include_ontology_bindings,
                include_documents=include_documents,
                ontology_version=ontology_version,
            )
        )

    @server.tool()
    async def validate_sql(
        source_id: str,
        sql: str,
        parameters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate strictly read-only SELECT SQL (blocks INSERT/UPDATE/DELETE/DDL/hints/unauthorized objects) via SQLGuard without querying DB."""
        return await anyio.to_thread.run_sync(
            partial(service.validate_sql, source_id, sql, parameters=parameters)
        )

    @server.tool()
    async def execute_readonly_sql(
        source_id: str,
        sql: str,
        parameters: dict[str, Any] | None = None,
        max_rows: int = 100,
    ) -> dict[str, Any]:
        """Execute a strictly read-only SELECT SQL query internally under SQLGuard + read-only transaction guardrails (writes/INSERT/UPDATE/DELETE/DDL forbidden; zero credential exposure)."""
        return await anyio.to_thread.run_sync(
            partial(service.execute_readonly_sql, source_id, sql, parameters=parameters, max_rows=max_rows)
        )

    return server


def run_runtime_mcp(
    workspace_dir: str | Path,
    project_id: str,
    *,
    transport: Literal['stdio', 'streamable-http'] = 'stdio',
    host: str = '127.0.0.1',
    port: int = 8001,
    allow_sql_execution: bool = True,
) -> None:
    """Launch the external Agent Runtime MCP Server."""
    ws = Workspace(workspace_dir)
    service = RuntimeMCPService(ws, project_id, allow_sql_execution=allow_sql_execution)
    server = create_runtime_mcp_server(service)
    if transport == 'streamable-http':
        server.settings.host = host
        server.settings.port = port
        server.run(transport='streamable-http')
    else:
        server.run(transport='stdio')
