"""FastAPI routes for versioned ontology inspection, editing, export/import, and re-materialization."""
from __future__ import annotations

from typing import Any, Literal

from fastapi import Depends, Header
from pydantic import BaseModel, Field

from auto_data_graph.construction.access import access_fingerprint
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.ontology import (
    OntologySpec,
    OntologyStore,
    export_ossie_bundle,
    export_owl_jsonld,
    export_owl_turtle,
    import_ossie_bundle,
    import_owl,
    ontology_db_path,
)
from auto_data_graph.ontology.materialize import (
    ensure_project_ontology,
    materialize_ontology_version,
)
from .execution import read_metadata


class UpdateOntologyRequest(BaseModel):
    spec: dict[str, Any]
    auto_materialize: bool = True
    parent_version_id: str | None = None


class MaterializeOntologyRequest(BaseModel):
    version_id: str | None = None
    activate: bool = True


class ActivateOntologyRequest(BaseModel):
    rematerialize: bool = False


class ImportOntologyRequest(BaseModel):
    format: Literal['ossie', 'owl_turtle', 'owl_jsonld', 'owl'] = 'ossie'
    ontology_yaml: str | None = None
    mapping_yaml: str | None = None
    model_yaml: str | None = None
    content: str | None = None
    name: str | None = None
    auto_materialize: bool = False


class RetrieveOntologyRequest(BaseModel):
    query: str = ''
    version: str | None = None
    top_k_concepts: int = Field(default=8, ge=1, le=64)
    max_hops: int = Field(default=1, ge=0, le=3)
    include_mappings: bool = True


class DualContextRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    version: str | None = None
    ontology_version: str | None = None
    meta_paths: list[dict[str, Any]] | None = None
    hops: int = Field(default=2, ge=0, le=4)
    limit: int = Field(default=24, ge=1, le=200)
    semantic_top_k: int = Field(default=8, ge=0, le=64)
    cooccurrence_top_k: int = Field(default=8, ge=0, le=64)
    method: Literal['hybrid', 'keyword', 'vector'] = 'hybrid'
    business_context: dict[str, Any] | None = None


class TableSchemaRequest(BaseModel):
    tables: list[dict[str, Any]] | None = None
    include_ontology_bindings: bool = True
    include_documents: bool = True
    ontology_version: str | None = None


class SqlValidateRequest(BaseModel):
    source_id: str = Field(min_length=1)
    sql: str = Field(min_length=1, max_length=32768)
    parameters: dict[str, Any] | None = None


class SqlExecuteRequest(BaseModel):
    source_id: str = Field(min_length=1)
    sql: str = Field(min_length=1, max_length=32768)
    parameters: dict[str, Any] | None = None
    max_rows: int = Field(default=100, ge=1, le=500)


def register_ontology_routes(app, workspace, *, mutable, project_session, resolved_credentials, versioned, resolve_api_key=None):
    """Attach ontology governance, export/import, and deterministic re-materialization endpoints."""

    @app.get('/api/projects/{pid}/ontology')
    def get_ontology(pid: str, version: str | None = None):
        with workspace.lock(pid):
            workspace.get(pid)
            config = workspace.result_config(pid)
            store = OntologyStore(ontology_db_path(config.output_dir))
            if version:
                record = store.get_version(pid, version)
            else:
                record = ensure_project_ontology(pid, config)
            if record is None:
                return {'ontology': None, 'versions': []}
            return {
                'ontology': record.model_dump(mode='json', by_alias=True),
                'summary': record.summary(),
                'versions': store.list_versions(pid),
            }

    @app.get('/api/projects/{pid}/ontology/versions')
    def list_ontology_versions(pid: str):
        with workspace.lock(pid):
            workspace.get(pid)
            config = workspace.result_config(pid)
            ensure_project_ontology(pid, config)
            store = OntologyStore(ontology_db_path(config.output_dir))
            active = store.get_active(pid)
            return {
                'active_version_id': active.version_id if active else None,
                'versions': store.list_versions(pid),
            }

    @app.put('/api/projects/{pid}/ontology')
    def update_ontology(
        pid: str,
        data: UpdateOntologyRequest,
        x_workbench_session: str | None = Depends(project_session),
        if_match: str | None = Header(default=None),
    ):
        with workspace.lock(pid):
            mutable(pid)
            workspace.require_config_revision(pid, if_match)
            config = workspace.result_config(pid)
            store = OntologyStore(ontology_db_path(config.output_dir))
            active = store.get_active(pid)
            parent_id = data.parent_version_id or (active.version_id if active else None)
            try:
                spec = OntologySpec.model_validate(data.spec)
            except Exception:
                raise AutoDataGraphError('invalid_ontology_spec') from None

            created = store.create_version(
                pid,
                spec,
                parent_version_id=parent_id,
                status='draft',
                origin='manual_edit',
                access_fingerprint=access_fingerprint(config),
                activate=False,
            )
            materialization = None
            if data.auto_materialize:
                sources, _ = resolved_credentials(pid, x_workbench_session, include_model=False)
                materialization = materialize_ontology_version(
                    pid,
                    config,
                    version_id=created.version_id,
                    source_credentials=sources or None,
                    activate=True,
                )
                created = store.get_version(pid, created.version_id)

            return versioned(pid, {
                'ontology': created.model_dump(mode='json', by_alias=True),
                'summary': created.summary(),
                'materialization': materialization,
                'versions': store.list_versions(pid),
            })

    @app.post('/api/projects/{pid}/ontology/materialize')
    def materialize_ontology(
        pid: str,
        data: MaterializeOntologyRequest | None = None,
        x_workbench_session: str | None = Depends(project_session),
        if_match: str | None = Header(default=None),
    ):
        req = data or MaterializeOntologyRequest()
        with workspace.lock(pid):
            mutable(pid)
            workspace.require_config_revision(pid, if_match)
            config = workspace.result_config(pid)
            ensure_project_ontology(pid, config)
            sources, _ = resolved_credentials(pid, x_workbench_session, include_model=False)
            result = materialize_ontology_version(
                pid,
                config,
                version_id=req.version_id,
                source_credentials=sources or None,
                activate=req.activate,
            )
            store = OntologyStore(ontology_db_path(config.output_dir))
            record = store.get_version(pid, result['version_id'])
            return versioned(pid, {
                'materialization': result,
                'ontology': record.model_dump(mode='json', by_alias=True),
                'versions': store.list_versions(pid),
            })

    @app.post('/api/projects/{pid}/ontology/versions/{version_id}/activate')
    def activate_ontology_version(
        pid: str,
        version_id: str,
        data: ActivateOntologyRequest | None = None,
        x_workbench_session: str | None = Depends(project_session),
        if_match: str | None = Header(default=None),
    ):
        req = data or ActivateOntologyRequest()
        with workspace.lock(pid):
            mutable(pid)
            workspace.require_config_revision(pid, if_match)
            config = workspace.result_config(pid)
            store = OntologyStore(ontology_db_path(config.output_dir))
            record = store.get_version(pid, version_id)
            materialization = None
            if req.rematerialize:
                sources, _ = resolved_credentials(pid, x_workbench_session, include_model=False)
                materialization = materialize_ontology_version(
                    pid,
                    config,
                    version_id=version_id,
                    source_credentials=sources or None,
                    activate=True,
                )
                record = store.get_version(pid, version_id)
            else:
                record = store.mark_status(pid, version_id, 'active', activate=True)
            return versioned(pid, {
                'ontology': record.model_dump(mode='json', by_alias=True),
                'summary': record.summary(),
                'materialization': materialization,
                'versions': store.list_versions(pid),
            })

    @app.get('/api/projects/{pid}/ontology/export')
    def export_ontology(
        pid: str,
        format: Literal['ossie', 'owl_turtle', 'owl_jsonld'] = 'ossie',
        version: str | None = None,
    ):
        with workspace.lock(pid):
            workspace.get(pid)
            config = workspace.result_config(pid)
            store = OntologyStore(ontology_db_path(config.output_dir))
            record = store.get_version(pid, version) if version else ensure_project_ontology(pid, config)
            if record is None:
                raise AutoDataGraphError('ontology_version_not_found')
            if format == 'ossie':
                meta = read_metadata(workspace, pid)
                bundle = export_ossie_bundle(record.spec, tables=meta.get('tables') or [])
                return {
                    'format': 'apache_ossie',
                    'version_id': record.version_id,
                    'files': bundle,
                }
            if format == 'owl_turtle':
                return {
                    'format': 'owl_turtle',
                    'version_id': record.version_id,
                    'content_type': 'text/turtle',
                    'content': export_owl_turtle(record.spec),
                }
            return {
                'format': 'owl_jsonld',
                'version_id': record.version_id,
                'content_type': 'application/ld+json',
                'content': export_owl_jsonld(record.spec),
            }

    @app.post('/api/projects/{pid}/ontology/import')
    def import_ontology(
        pid: str,
        data: ImportOntologyRequest,
        x_workbench_session: str | None = Depends(project_session),
        if_match: str | None = Header(default=None),
    ):
        with workspace.lock(pid):
            mutable(pid)
            workspace.require_config_revision(pid, if_match)
            config = workspace.result_config(pid)
            store = OntologyStore(ontology_db_path(config.output_dir))
            active = store.get_active(pid)

            if data.format == 'ossie':
                if not data.ontology_yaml:
                    raise AutoDataGraphError('invalid_ossie_ontology')
                spec = import_ossie_bundle(
                    ontology_yaml=data.ontology_yaml,
                    mapping_yaml=data.mapping_yaml,
                    model_yaml=data.model_yaml,
                )
                origin = 'ossie_import'
            else:
                if not data.content:
                    raise AutoDataGraphError('empty_owl_document')
                fmt_map = {'owl': 'auto', 'owl_turtle': 'turtle', 'owl_jsonld': 'jsonld'}
                spec = import_owl(data.content, format=fmt_map[data.format], name=data.name)  # type: ignore[arg-type]
                origin = 'owl_import'

            created = store.create_version(
                pid,
                spec,
                parent_version_id=active.version_id if active else None,
                status='draft',
                origin=origin,
                access_fingerprint=access_fingerprint(config),
                activate=(not data.auto_materialize and not spec.mappings),
            )
            materialization = None
            if data.auto_materialize and spec.mappings:
                sources, _ = resolved_credentials(pid, x_workbench_session, include_model=False)
                materialization = materialize_ontology_version(
                    pid,
                    config,
                    version_id=created.version_id,
                    source_credentials=sources or None,
                    activate=True,
                )
                created = store.get_version(pid, created.version_id)

            return versioned(pid, {
                'ontology': created.model_dump(mode='json', by_alias=True),
                'summary': created.summary(),
                'materialization': materialization,
                'versions': store.list_versions(pid),
            })

    @app.post('/api/projects/{pid}/ontology/retrieve')
    def retrieve_project_ontology(
        pid: str,
        data: RetrieveOntologyRequest,
        x_workbench_session: str | None = Depends(project_session),
    ):
        from auto_data_graph.retrieval import retrieve_ontology, resolve_embedder
        with workspace.lock(pid):
            workspace.get(pid)
            config = workspace.result_config(pid)
            store = OntologyStore(ontology_db_path(config.output_dir))
            record = store.get_version(pid, data.version) if data.version else ensure_project_ontology(pid, config)
            if record is None:
                raise AutoDataGraphError('ontology_version_not_found')
            meta = read_metadata(workspace, pid)
            embedder = None
            if resolve_api_key is not None and config.embedding.provider != 'none':
                try:
                    emb_key = resolve_api_key(pid, x_workbench_session, config)
                    embedder = resolve_embedder(config.embedding, api_key=emb_key)
                except Exception:
                    embedder = None
            return retrieve_ontology(
                record.spec,
                data.query,
                version_id=record.version_id,
                top_k_concepts=data.top_k_concepts,
                max_hops=data.max_hops,
                include_mappings=data.include_mappings,
                tables=meta.get('tables') or [],
                embedder=embedder,
            )

    @app.post('/api/projects/{pid}/retrieval/dual-context')
    def retrieve_project_dual_context(
        pid: str,
        data: DualContextRequest,
        x_workbench_session: str | None = Depends(project_session),
    ):
        from auto_data_graph.retrieval import retrieve_dual_graph_context
        from .construction_graph import project_retriever
        with workspace.lock(pid):
            workspace.get(pid)
            config = workspace.result_config(pid)
            emb_key = resolve_api_key(pid, x_workbench_session, config) if resolve_api_key is not None else None
            retriever, _ = project_retriever(
                config,
                embedding_api_key=emb_key,
                **({'expected_version': data.version} if data.version is not None else {}),
            )
            ont_ver = data.ontology_version
            if ont_ver is None:
                active_ont = ensure_project_ontology(pid, config)
                ont_ver = active_ont.version_id if active_ont else None
            return retrieve_dual_graph_context(
                retriever,
                data.query,
                scopes=config.scopes,
                version=getattr(retriever, 'version_id', None) or data.version,
                ontology_version=ont_ver,
                meta_paths=data.meta_paths,
                hops=data.hops,
                limit=data.limit,
                semantic_top_k=data.semantic_top_k,
                cooccurrence_top_k=data.cooccurrence_top_k,
                method=data.method,
                business_context=data.business_context,
                sources=config.sources,
            )

    @app.post('/api/projects/{pid}/schema/tables')
    def read_project_table_schema(pid: str, data: TableSchemaRequest | None = None):
        from auto_data_graph.retrieval import get_table_schema
        req = data or TableSchemaRequest()
        with workspace.lock(pid):
            workspace.get(pid)
            return get_table_schema(
                workspace,
                pid,
                tables=req.tables,
                include_ontology_bindings=req.include_ontology_bindings,
                include_documents=req.include_documents,
                ontology_version=req.ontology_version,
            )

    @app.post('/api/projects/{pid}/sql/validate')
    def validate_sql_slot(pid: str, data: SqlValidateRequest):
        from auto_data_graph.mcp.sql_slot import validate_project_sql
        with workspace.lock(pid):
            workspace.get(pid)
            return validate_project_sql(
                workspace,
                pid,
                source_id=data.source_id,
                sql=data.sql,
                parameters=data.parameters,
            )

    @app.post('/api/projects/{pid}/sql/execute')
    def execute_sql_slot(
        pid: str,
        data: SqlExecuteRequest,
        x_workbench_session: str | None = Depends(project_session),
    ):
        from auto_data_graph.mcp.sql_slot import execute_project_readonly_sql
        with workspace.lock(pid):
            workspace.get(pid)
            sources, _ = resolved_credentials(pid, x_workbench_session, include_model=False)
            return execute_project_readonly_sql(
                workspace,
                pid,
                source_id=data.source_id,
                sql=data.sql,
                parameters=data.parameters,
                max_rows=data.max_rows,
                source_credentials=sources or None,
            )
