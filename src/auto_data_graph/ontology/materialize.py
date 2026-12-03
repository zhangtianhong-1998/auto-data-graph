"""Ontology-version-driven deterministic materialization and workspace capture.

Bridges the versioned relational OntologyStore and the existing zero-LLM
deterministic execution engine (`execute_draft` + `GraphWorkspace.publish`):
- Captures a unified `ont_vN` version automatically whenever a construction
  run or parallel workflow publishes a graph.
- Re-materializes any ontology version with zero LLM calls (single-table
  `SELECT DISTINCT` projections + in-memory hash merge).
- Enforces Fail-Closed semantics: if an edited ontology fails validation
  (null key, FD violation, dangling endpoint, unauthorized column), the active
  ontology and active published graph remain untouched and diagnostics are
  persisted on the failed ontology version.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import Any, Sequence

from auto_data_graph.construction.access import access_fingerprint
from auto_data_graph.construction.executor import execute_draft
from auto_data_graph.construction.models import GraphDraft, draft_evidence_refs
from auto_data_graph.construction.paths import io_path
from auto_data_graph.construction.snapshot_registry import register_access_context
from auto_data_graph.construction.workspace import GraphWorkspace, read_internal_yaml
from auto_data_graph.contracts import digest
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.runtime.config import RunConfig, open_sources

from .compiler import (
    build_display_schema,
    identity_contract_diff,
    ontology_from_drafts,
    ontology_from_published_graph,
    ontology_to_draft,
)
from .models import OntologySpec, OntologyVersionRecord
from .store import OntologyStore, ontology_db_path


def published_graph_type_counts(output_dir: str | Path) -> dict[str, Any]:
    """Fast read of materialized instance counts per concept and relation type.

    Uses columnar Arrow reads on `parquet_v1` snapshots (reading only the `type`
    column, never deserializing full node/edge payloads) so 20k+ node snapshots
    compute in milliseconds.
    """
    out = io_path(Path(output_dir))
    root_construction = out / 'construction'
    manifest_path = root_construction / 'manifest.yaml'
    empty: dict[str, Any] = {
        'graph_version': None,
        'total_nodes': 0,
        'total_edges': 0,
        'entity_counts': {},
        'concept_counts': {},
        'relation_counts': {},
        'definition_conflicts_count': 0,
    }
    if not manifest_path.is_file():
        return empty
    try:
        manifest = read_internal_yaml(manifest_path)
    except Exception:
        return empty
    head = manifest.get('current_graph') if isinstance(manifest, dict) else None
    if not isinstance(head, dict) or not head.get('path'):
        return empty

    empty['graph_version'] = str(head['version_id']) if head.get('version_id') else None
    snapshot_path = io_path(root_construction / str(head['path']))
    if head.get('storage_layout') == 'parquet_v1' or snapshot_path.is_dir():
        try:
            from collections import Counter
            import pyarrow.parquet as pq
            from auto_data_graph.construction.graph_storage import read_graph_record_header

            header = read_graph_record_header(snapshot_path)
            gmeta = header.get('graph_metadata') or {}
            empty['definition_conflicts_count'] = len(gmeta.get('definition_conflicts') or [])
            nodes_pq = snapshot_path / 'nodes.parquet'
            edges_pq = snapshot_path / 'edges.parquet'
            if nodes_pq.is_file():
                tbl = pq.read_table(nodes_pq, columns=['type'])
                vals = tbl.column('type').to_pylist()
                counts = dict(Counter(v for v in vals if v))
                empty['entity_counts'] = counts
                empty['concept_counts'] = counts
                empty['total_nodes'] = len(vals)
            if edges_pq.is_file():
                tbl = pq.read_table(edges_pq, columns=['type'])
                vals = tbl.column('type').to_pylist()
                empty['relation_counts'] = dict(Counter(v for v in vals if v))
                empty['total_edges'] = len(vals)
            return empty
        except Exception:
            pass

    try:
        from collections import Counter

        ws = GraphWorkspace(root_construction, str(head.get('context_fingerprint') or 'capture'))
        graph = ws.read_published_graph()
        nodes = graph.get('nodes') or []
        edges = graph.get('edges') or []
        empty['total_nodes'] = len(nodes)
        empty['total_edges'] = len(edges)
        counts = dict(Counter(n.get('type') for n in nodes if isinstance(n, dict) and n.get('type')))
        empty['entity_counts'] = counts
        empty['concept_counts'] = counts
        empty['relation_counts'] = dict(Counter(e.get('type') for e in edges if isinstance(e, dict) and e.get('type')))
        empty['definition_conflicts_count'] = len(graph.get('definition_conflicts') or [])
    except Exception:
        pass
    return empty


def _collect_workspace_drafts(output_dir: Path) -> list[GraphDraft]:
    """Collect published drafts from root construction workspace and/or unit workspaces."""
    drafts: list[GraphDraft] = []
    seen_fingerprints: set[str] = set()

    def harvest(construction_dir: Path) -> None:
        manifest_path = io_path(construction_dir / 'manifest.yaml')
        if not manifest_path.is_file():
            return
        try:
            manifest = read_internal_yaml(manifest_path)
        except Exception:
            return
        if not isinstance(manifest, dict):
            return
        ws = GraphWorkspace(construction_dir, str((manifest.get('current_graph') or {}).get('context_fingerprint') or 'capture'))
        publications = manifest.get('publications') or {}
        struct_pubs = manifest.get('structure_publications') or {}
        draft_ids = (
            list(publications.keys())
            if publications
            else list(struct_pubs.keys())
            if struct_pubs
            else list((manifest.get('drafts') or {}).keys())
        )
        for did in draft_ids:
            try:
                rec = ws.get_draft(did)
            except Exception:
                continue
            if rec.fingerprint not in seen_fingerprints:
                seen_fingerprints.add(rec.fingerprint)
                drafts.append(rec.draft)

    root_construction = io_path(output_dir / 'construction')
    harvest(root_construction)

    units_dir = io_path(output_dir / 'units')
    if units_dir.is_dir():
        for child in sorted(units_dir.iterdir()):
            if child.is_dir():
                harvest(child / 'construction')

    return drafts


def _current_graph_version(output_dir: Path) -> str | None:
    manifest_path = io_path(output_dir / 'construction' / 'manifest.yaml')
    if not manifest_path.is_file():
        return None
    try:
        manifest = read_internal_yaml(manifest_path)
    except Exception:
        return None
    head = manifest.get('current_graph') if isinstance(manifest, dict) else None
    if isinstance(head, dict) and head.get('version_id'):
        return str(head['version_id'])
    return None


def capture_ontology_from_workspace(
    project_id: str,
    output_dir: str | Path,
    config: RunConfig,
    *,
    drafts: Sequence[GraphDraft | dict[str, Any]] = (),
    graph: dict[str, Any] | None = None,
    graph_version: str | None = None,
    origin: str = 'discovered',
) -> OntologyVersionRecord | None:
    """Capture/sync the active ontology version from published drafts & graph definitions."""
    out = io_path(Path(output_dir))
    collected = list(drafts) if drafts else _collect_workspace_drafts(out)

    published_graph = graph
    if published_graph is None:
        root_construction = out / 'construction'
        manifest_path = root_construction / 'manifest.yaml'
        if manifest_path.is_file():
            try:
                manifest = read_internal_yaml(manifest_path)
                head = manifest.get('current_graph') if isinstance(manifest, dict) else None
                if isinstance(head, dict) and head.get('path'):
                    ws = GraphWorkspace(root_construction, str(head.get('context_fingerprint') or 'capture'))
                    published_graph = ws.read_published_graph()
            except Exception:
                published_graph = None

    if not collected and not (published_graph and (published_graph.get('definitions') or {}).get('entities')):
        return None

    spec = ontology_from_published_graph(
        published_graph or {},
        drafts=collected,
        name=f'{project_id}_ontology',
        purpose=config.goal.purpose if config.goal else '',
    )
    if not spec.concepts:
        return None

    gver = graph_version or _current_graph_version(out)
    fp = access_fingerprint(config)
    store = OntologyStore(ontology_db_path(out))
    active = store.get_active(project_id)
    if active is not None and active.ontology_digest == spec.ontology_digest():
        if gver and active.materialized_graph_version != gver:
            return store.mark_status(
                project_id,
                active.version_id,
                'active',
                materialized_graph_version=gver,
                access_fingerprint=fp,
                activate=True,
            )
        return active

    return store.create_version(
        project_id,
        spec,
        parent_version_id=active.version_id if active else None,
        status='active',
        origin=origin,
        access_fingerprint=fp,
        materialized_graph_version=gver,
        activate=True,
    )


def ensure_project_ontology(
    project_id: str,
    config: RunConfig,
) -> OntologyVersionRecord | None:
    """Return active ontology version, lazily capturing or upgrading legacy empty-mapping versions."""
    store = OntologyStore(ontology_db_path(config.output_dir))
    active = store.get_active(project_id)
    if active is not None:
        needs_mapping_backfill = (
            active.origin == 'discovered'
            and active.spec.concepts
            and (
                not active.spec.mappings
                or any(not c.display_name for c in active.spec.concepts)
            )
        )
        if needs_mapping_backfill:
            upgraded = capture_ontology_from_workspace(project_id, config.output_dir, config)
            if upgraded is not None:
                return upgraded
        return active
    latest = store.get_latest(project_id)
    if latest is not None:
        return latest
    return capture_ontology_from_workspace(project_id, config.output_dir, config)


def materialize_ontology_version(
    project_id: str,
    config: RunConfig,
    *,
    version_id: str | None = None,
    adapters: Sequence[Any] | None = None,
    source_credentials: dict[str, dict[str, Any]] | None = None,
    activate: bool = True,
) -> dict[str, Any]:
    """Deterministically materialize an ontology version with ZERO LLM calls.

    Fail-closed: validation errors mark the target version `failed` without
    modifying the currently active ontology version or published graph.
    """
    out = io_path(Path(config.output_dir))
    store = OntologyStore(ontology_db_path(out))
    prev_active = store.get_active(project_id)

    if version_id is not None:
        record = store.get_version(project_id, version_id)
    else:
        record = prev_active or store.get_latest(project_id)
        if record is None:
            raise AutoDataGraphError('ontology_version_not_found')

    contract_diff = (
        identity_contract_diff(prev_active.spec, record.spec)
        if prev_active is not None and prev_active.version_id != record.version_id
        else {
            'unchanged_identity_types': [c.name for c in record.spec.concepts if c.kind == 'entity'],
            'breaking_identity_types': [],
            'added_types': [],
            'removed_types': [],
            'modified_mapping_types': [],
        }
    )

    try:
        draft = ontology_to_draft(
            record.spec,
            draft_id=f'ontology_{record.version_id}',
            only_materialized=True,
        )
    except Exception as exc:
        from pydantic import ValidationError
        from .yaml_codec import _pydantic_diagnostics

        diags = (
            [{'code': 'ontology_draft_compile_failed', **item} for item in _pydantic_diagnostics(exc)]
            if isinstance(exc, ValidationError)
            else [{'code': 'ontology_draft_compile_failed', 'detail': type(exc).__name__}]
        )
        failed_rec = store.mark_status(
            project_id, record.version_id, 'failed', diagnostics=diags, activate=False
        )
        return {
            'status': 'validation_failed',
            'passed': False,
            'version_id': failed_rec.version_id,
            'active_version_id': prev_active.version_id if prev_active else None,
            'graph_version': prev_active.materialized_graph_version if prev_active else None,
            'diagnostics': diags,
            'identity_contract_diff': contract_diff,
            'nodes': 0,
            'edges': 0,
            'llm_calls': 0,
        }
    if not draft.entities:
        diags = [{'code': 'ontology_has_no_materializable_mappings'}]
        failed_rec = store.mark_status(
            project_id, record.version_id, 'failed', diagnostics=diags, activate=False
        )
        return {
            'status': 'validation_failed',
            'passed': False,
            'version_id': failed_rec.version_id,
            'active_version_id': prev_active.version_id if prev_active else None,
            'graph_version': prev_active.materialized_graph_version if prev_active else None,
            'diagnostics': diags,
            'identity_contract_diff': contract_diff,
            'nodes': 0,
            'edges': 0,
            'llm_calls': 0,
        }

    store.mark_status(project_id, record.version_id, 'validating', activate=False)

    with ExitStack() as stack:
        if adapters is None:
            opened = open_sources(config, metadata_only=False, source_credentials=source_credentials)
            for adapter in opened:
                stack.callback(adapter.close)
            active_adapters = opened
        else:
            active_adapters = list(adapters)

        tables = [t for adapter in active_adapters for t in adapter.describe()]
        result = execute_draft(
            draft,
            active_adapters,
            tables,
            goal=config.goal,
            max_working_bytes=config.max_working_bytes,
            scope_bindings=config.scope_bindings,
            enable_co_projection=bool(getattr(config, 'enable_co_projection', False)),
            label_conflict_policy=config.fusion_policy.label_conflict_policy,
        )

    if not result.get('passed'):
        diags = list(result.get('diagnostics') or [{'code': 'ontology_materialization_failed'}])
        failed_rec = store.mark_status(
            project_id, record.version_id, 'failed', diagnostics=diags, activate=False
        )
        return {
            'status': 'validation_failed',
            'passed': False,
            'version_id': failed_rec.version_id,
            'active_version_id': prev_active.version_id if prev_active else None,
            'graph_version': prev_active.materialized_graph_version if prev_active else None,
            'diagnostics': diags,
            'identity_contract_diff': contract_diff,
            'nodes': 0,
            'edges': 0,
            'llm_calls': 0,
        }

    fp = access_fingerprint(config)
    graph = dict(result['graph'])
    graph['access_fingerprint'] = fp
    graph['ontology_version'] = record.version_id
    graph['ontology_digest'] = record.ontology_digest
    graph['display_schema'] = build_display_schema(record.spec)

    construction_dir = out / 'construction'
    construction_dir.mkdir(parents=True, exist_ok=True)
    policy_id = register_access_context(construction_dir, config)
    ctx_fp = digest('ontology_materialization/v1', fp, record.version_id, record.ontology_digest)
    ws = GraphWorkspace(construction_dir, ctx_fp)
    ws.result_policy_id = policy_id

    # Register carried evidence references from branch/merged specs in this materialization context
    # so GraphWorkspace.save_draft never rejects cross-branch or cross-version evidence refs.
    for ref in sorted(draft_evidence_refs(draft)):
        ws.issue_evidence(
            'ontology_version_evidence',
            details={
                'ontology_version': record.version_id,
                'ontology_digest': record.ontology_digest,
                'origin': record.origin,
            },
            ref=ref,
        )

    saved = ws.save_draft(draft)
    ws.record_validation(
        draft.draft_id,
        revision=saved.revision,
        passed=True,
        diagnostics=result.get('diagnostics') or [],
        metrics=result.get('metrics') or {},
        graph=graph,
        read_window=result.get('read_window') or {},
    )
    ws.publish(
        draft.draft_id,
        revision=saved.revision,
        graph=graph,
        fusion_policy=config.fusion_policy,
    )

    graph_version = _current_graph_version(out)
    updated_rec = store.mark_status(
        project_id,
        record.version_id,
        'active' if activate else 'draft',
        materialized_graph_version=graph_version,
        diagnostics=[],
        access_fingerprint=fp,
        activate=activate,
    )

    return {
        'status': 'materialized',
        'passed': True,
        'version_id': updated_rec.version_id,
        'active_version_id': updated_rec.version_id if activate else (prev_active.version_id if prev_active else None),
        'graph_version': graph_version,
        'ontology_digest': updated_rec.ontology_digest,
        'nodes': len(graph.get('nodes') or []),
        'edges': len(graph.get('edges') or []),
        'metrics': result.get('metrics') or {},
        'diagnostics': [],
        'identity_contract_diff': contract_diff,
        'llm_calls': 0,
    }
