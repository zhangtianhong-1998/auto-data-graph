"""Workflow runtime bridge for ``merge_mode == 'ontology_merge'``.

Enforces the Ontology-First parallel lifecycle:
  1. Upstream extract branches run in lightweight structure/ontology discovery
     mode and precipitate ``branch_ontology.yaml`` + ``branch_dossier.json``
     (skipping wasted branch-level full instance materialization).
  2. The ``ontology_merge`` node fuses all branch ontologies + evidence dossiers
     (M1 matrix + automated P01–P08 pitfalls + M2 Merge Agent + empirical link
     verification + M3 deterministic compilation) into one clean unified
     ``OntologySpec`` persisted in the 6 relational SQLite tables.
  3. Only AFTER the final unified ontology is persisted does the runtime invoke
     ``materialize_ontology_version`` ONCE (zero LLM, Fail-Closed) to build the
     published instance graph.
"""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from auto_data_graph.construction.access import access_fingerprint
from auto_data_graph.construction.models import GraphDraft
from auto_data_graph.construction.paths import io_path
from auto_data_graph.construction.workspace import GraphWorkspace, read_internal_yaml, write_yaml
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.runtime.config import RunConfig, WorkflowConfig, WorkflowMergeNodeConfig, open_sources

from .compiler import (
    build_display_schema,
    ontology_from_drafts,
    ontology_from_published_graph,
    ontology_to_draft,
)
from .dossier import build_branch_dossier, load_branch_dossier, save_branch_dossier
from .materialize import materialize_ontology_version
from .merge_agent import run_ontology_merge
from .models import OntologySpec
from .store import OntologyStore, ontology_db_path


def ontology_merge_only_units(wf: WorkflowConfig, plan) -> set[str]:
    """Return extract unit IDs whose outputs feed ONLY ``ontology_merge`` merge nodes.

    Such branches skip full branch-level instance materialization and instead
    produce candidate ontologies + lightweight evidence dossiers.
    """
    merge_by_id = {m.node_id: m for m in (wf.merge_nodes or [])}
    if not any(m.merge_mode == 'ontology_merge' for m in merge_by_id.values()):
        return set()
    outgoing: dict[str, set[str]] = {}
    for edge in wf.edges or []:
        outgoing.setdefault(edge.source, set()).add(edge.target)
    terminals = set(plan.terminal_ids or [])
    result: set[str] = set()
    for uid in plan.extract_ids:
        if uid in terminals:
            continue
        targets = outgoing.get(uid) or set()
        if targets and all(t in merge_by_id and merge_by_id[t].merge_mode == 'ontology_merge' for t in targets):
            result.add(uid)
    return result


def _load_draft_from_rel(construction_dir: Path, rel: Any) -> GraphDraft | None:
    if not isinstance(rel, str) or not rel:
        return None
    root = construction_dir.resolve()
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        return None
    try:
        raw = read_internal_yaml(path)
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    # Workspace files store GraphDraft inside a DraftRecord or structure artifact envelope (`raw['draft']`).
    payload = raw['draft'] if isinstance(raw.get('draft'), dict) else raw
    try:
        return GraphDraft.model_validate(payload)
    except Exception:
        return None


def _read_unit_drafts(construction_dir: Path) -> list[GraphDraft]:
    """Read candidate/published GraphDrafts from a branch's GraphWorkspace manifest.

    Supports both ``construction_target='structure'`` (``structure_publications`` /
    ``structure_checks``) and standard draft/publication layouts (``publications`` /
    ``drafts[id]['current']`` wrapping ``DraftRecord``).
    """
    manifest_path = construction_dir / 'manifest.yaml'
    if not manifest_path.is_file():
        return []
    manifest = read_internal_yaml(manifest_path)
    if not isinstance(manifest, dict):
        return []

    drafts: list[GraphDraft] = []
    seen_ids: set[str] = set()

    def add_draft(draft: GraphDraft | None) -> None:
        if draft is not None and draft.draft_id not in seen_ids:
            seen_ids.add(draft.draft_id)
            drafts.append(draft)

    # Priority 1: officially published structures (construction_target='structure')
    for pub in (manifest.get('structure_publications') or {}).values():
        if isinstance(pub, dict):
            add_draft(_load_draft_from_rel(construction_dir, pub.get('path')))

    # Priority 2: officially published instance drafts
    drafts_index = manifest.get('drafts') or {}
    for did in (manifest.get('publications') or {}).keys():
        entry = drafts_index.get(did)
        if isinstance(entry, dict):
            add_draft(_load_draft_from_rel(construction_dir, entry.get('current') or entry.get('path')))

    # Priority 3: passed structure checks (if agent validated before stopping)
    if not drafts:
        for entry in (manifest.get('structure_checks') or {}).values():
            current = entry.get('current') if isinstance(entry, dict) else None
            if not isinstance(current, dict):
                continue
            rel = current.get('path')
            if not isinstance(rel, str) or not rel:
                continue
            root = construction_dir.resolve()
            path = (root / rel).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                continue
            try:
                raw = read_internal_yaml(path)
            except Exception:
                continue
            if isinstance(raw, dict) and raw.get('passed') and isinstance(raw.get('draft'), dict):
                try:
                    add_draft(GraphDraft.model_validate(raw['draft']))
                except Exception:
                    continue

    # Priority 4: latest saved candidate drafts (handles completed_with_gaps branches)
    if not drafts:
        for entry in drafts_index.values():
            if isinstance(entry, dict):
                add_draft(_load_draft_from_rel(construction_dir, entry.get('current') or entry.get('path')))

    return drafts


def _open_readonly_sources(
    config: RunConfig,
    source_credentials: dict[str, Any] | None = None,
) -> tuple[ExitStack, dict[str, Any], list]:
    stack = ExitStack()
    try:
        opened = open_sources(
            config,
            metadata_only=False,
            source_credentials=source_credentials or None,
            isolate_database_failures=True,
        )
        adapters_by_id: dict[str, Any] = {}
        tables = []
        for adapter in opened:
            stack.callback(adapter.close)
            try:
                described = list(adapter.describe())
            except Exception:
                continue
            tables.extend(described)
            for t in described:
                adapters_by_id[t.source_id] = adapter
            sid = getattr(adapter, 'source_id', None)
            if sid:
                adapters_by_id.setdefault(str(sid), adapter)
        return stack, adapters_by_id, tables
    except Exception:
        stack.close()
        return ExitStack(), {}, []


def _definitions_from_spec(spec: OntologySpec) -> dict[str, list[dict[str, Any]]]:
    return {
        'entities': [
            {
                'type': c.name,
                'display_name': c.display_name,
                'description': c.description,
                'key_names': list(c.key_names),
                'identity_scope': c.identity_scope,
                'identity_domain': c.identity_domain,
                'surface_names': list(c.surface_names),
                'display_mode': c.display_mode,
                'materialization_mode': c.materialization_mode,
            }
            for c in spec.concepts
        ],
        'relations': [
            {
                'type': r.name,
                'display_name': r.display_name,
                'source_type': r.source_concept,
                'target_type': r.target_concept,
                'description': r.description,
                'relation_role': r.relation_role,
                'hierarchy_orientation': r.hierarchy_orientation,
                'allow_self_links': r.allow_self_links,
                'acyclic': r.acyclic,
            }
            for r in spec.relations
        ],
    }


def capture_branch_ontology_contributor(
    unit_output_dir: str | Path,
    unit_id: str,
    unit_config: RunConfig,
    *,
    source_credentials: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Capture a branch's candidate OntologySpec + privacy-safe Evidence Dossier."""
    out = io_path(Path(unit_output_dir))
    construction_dir = out / 'construction'
    manifest_path = construction_dir / 'manifest.yaml'
    if not manifest_path.is_file():
        return None
    manifest = read_internal_yaml(manifest_path)
    drafts = _read_unit_drafts(construction_dir)
    graph: dict[str, Any] | None = None
    head = manifest.get('current_graph') if isinstance(manifest, dict) else None
    if isinstance(head, dict) and head.get('path'):
        try:
            ws = GraphWorkspace(construction_dir, head['context_fingerprint'])
            graph = ws.read_published_graph()
        except Exception:
            graph = None

    if not drafts and graph is None:
        return None

    if graph is not None:
        spec = ontology_from_published_graph(graph, drafts=drafts, name=f'{unit_id}_ontology')
    else:
        spec = ontology_from_drafts(drafts, name=f'{unit_id}_ontology')

    stack, adapters, tables = _open_readonly_sources(unit_config, source_credentials)
    with stack:
        dossier = build_branch_dossier(unit_id, spec, adapters=adapters, tables=tables)
    save_branch_dossier(out, spec, dossier)

    from auto_data_graph.construction.workflow import _read_workspace_evidence_map

    envelope_graph = graph if graph is not None else {
        'format_version': 1,
        'target': 'graph',
        'status': 'published',
        'semantic_origin': 'agent_authored',
        'access_fingerprint': access_fingerprint(unit_config),
        'purpose': spec.purpose,
        'definitions': _definitions_from_spec(spec),
        'display_schema': build_display_schema(spec),
        'nodes': [],
        'edges': [],
        'evidence_refs': list(spec.evidence_refs),
    }
    return {
        'contributor_id': unit_id,
        'kind': 'unit',
        'graph': envelope_graph,
        'branch_ontology': spec.model_dump(mode='json', by_alias=True),
        'branch_dossier': dossier,
        'evidence_records': _read_workspace_evidence_map(construction_dir),
    }


def _extract_branch_tuple(
    contrib: dict[str, Any],
    *,
    unit_output_dir: Path | None = None,
    adapters: dict[str, Any] | None = None,
    tables: list | None = None,
) -> tuple[str, OntologySpec, dict[str, Any]]:
    bid = str(contrib.get('contributor_id') or 'branch')
    if contrib.get('branch_ontology') and contrib.get('branch_dossier'):
        spec = OntologySpec.model_validate(contrib['branch_ontology'])
        return bid, spec, dict(contrib['branch_dossier'])
    if unit_output_dir is not None:
        loaded = load_branch_dossier(unit_output_dir)
        if loaded is not None:
            return bid, loaded[0], loaded[1]
    graph = contrib.get('graph') or {}
    spec = ontology_from_published_graph(graph, name=f'{bid}_ontology')
    dossier = build_branch_dossier(bid, spec, adapters=adapters, tables=tables)
    return bid, spec, dossier


def _record_merge_failure(report_path: Path, stage: str, exc: Exception) -> None:
    """Persist a privacy-safe structural failure record (zero raw business values)."""
    try:
        from pydantic import ValidationError
        from .yaml_codec import _pydantic_diagnostics

        payload: dict[str, Any] = {
            'status': 'failed',
            'failed_stage': stage,
            'exception_type': type(exc).__name__,
            'error_code': getattr(exc, 'code', None),
        }
        if isinstance(exc, ValidationError):
            payload['validation_diagnostics'] = _pydantic_diagnostics(exc)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        write_yaml(report_path, payload)
    except Exception:
        pass


def execute_ontology_merge_node(
    project_id: str,
    config: RunConfig,
    mnode: WorkflowMergeNodeConfig,
    node_inputs: list[dict[str, Any]],
    *,
    output_dir: str | Path,
    unit_dirs: dict[str, Path] | None = None,
    source_credentials: dict[str, Any] | None = None,
    model_api_key: str | None = None,
    check_cancelled: Callable[[], None] | None = None,
    on_model_call: Callable[[], None] | None = None,
    remaining_seconds: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Run M1+M2+M3 ontology merge, persist to 6 SQLite tables, then materialize ONCE (zero LLM)."""
    out = io_path(Path(output_dir))
    report_path = out / 'ontology' / 'ontology_merge_report.yaml'
    stage = 'open_sources'
    try:
        stack, adapters, tables = _open_readonly_sources(config, source_credentials)
        with stack:
            stage = 'extract_branches'
            branches = [
                _extract_branch_tuple(
                    contrib,
                    unit_output_dir=(unit_dirs or {}).get(str(contrib.get('contributor_id') or '')),
                    adapters=adapters,
                    tables=tables,
                )
                for contrib in node_inputs
            ]
            goal_text = (
                getattr(config, 'goal_markdown', None)
                or getattr(getattr(config, 'goal', None), 'purpose', None)
                or ''
            )
            stage = 'run_ontology_merge'
            unified_spec, merge_report = run_ontology_merge(
                branches,
                config=config,
                name=f'{project_id}_ontology',
                purpose=str(goal_text)[:2000],
                adapters=adapters,
                tables=tables,
                api_key=model_api_key,
                check_cancelled=check_cancelled,
                on_model_call=on_model_call,
                max_calls=mnode.max_calls,
                remaining_seconds=remaining_seconds,
            )

        stage = 'store_version'
        store = OntologyStore(ontology_db_path(out))
        active_before = store.get_active(project_id)
        structure_only = getattr(config, 'construction_target', 'instances') == 'structure'
        created = store.create_version(
            project_id,
            unified_spec,
            parent_version_id=active_before.version_id if active_before else None,
            status='active' if structure_only else 'draft',
            origin='workflow_merge',
            access_fingerprint=access_fingerprint(config),
            activate=structure_only,
        )

        merge_report['ontology_version_id'] = created.version_id
        report_path.parent.mkdir(parents=True, exist_ok=True)
        write_yaml(report_path, merge_report)
    except AutoDataGraphError as exc:
        _record_merge_failure(report_path, stage, exc)
        raise
    except Exception as exc:
        _record_merge_failure(report_path, stage, exc)
        raise AutoDataGraphError(f'ontology_merge_{stage}_failed') from None

    if structure_only:
        structure_graph = {
            'format_version': 1,
            'target': 'graph',
            'status': 'validated',
            'semantic_origin': 'agent_authored',
            'access_fingerprint': access_fingerprint(config),
            'purpose': unified_spec.purpose,
            'definitions': _definitions_from_spec(unified_spec),
            'display_schema': build_display_schema(unified_spec),
            'nodes': [],
            'edges': [],
            'evidence_refs': list(unified_spec.evidence_refs),
        }
        return structure_graph, merge_report, False

    # Single final deterministic zero-LLM materialization from the unified ontology!
    mat_config = config.model_copy(update={'output_dir': str(out)})
    try:
        mat_result = materialize_ontology_version(
            project_id,
            mat_config,
            version_id=created.version_id,
            source_credentials=source_credentials or None,
            activate=True,
        )
    except AutoDataGraphError as exc:
        _record_merge_failure(report_path, 'materialize', exc)
        raise
    except Exception as exc:
        _record_merge_failure(report_path, 'materialize', exc)
        raise AutoDataGraphError('ontology_materialization_failed') from None

    merge_report['materialization'] = mat_result
    write_yaml(report_path, merge_report)

    if not mat_result.get('passed'):
        raise AutoDataGraphError('ontology_materialization_failed')

    root_construction = out / 'construction'
    manifest = read_internal_yaml(root_construction / 'manifest.yaml')
    head = manifest.get('current_graph') or {}
    ws = GraphWorkspace(root_construction, head['context_fingerprint'])
    materialized_graph = ws.read_published_graph()
    materialized_graph['access_fingerprint'] = access_fingerprint(config)
    return materialized_graph, merge_report, True
