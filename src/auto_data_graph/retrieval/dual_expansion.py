"""Dual-path instance graph retrieval: structural expansion + isolated semantic/co-occurrence clues.

Produces `auto-data-graph.agent-context.v2`, strictly separating:
- `structural_evidence`: observed entities, edges, bridge paths, and row-level
  provenance from the materialized graph (optionally guided by ontology meta-paths).
- `semantic_expansions`: supplementary clues from vector similarity and
  co-table / co-document co-occurrence, capped by independent quotas and
  explicitly tagged `evidence_level = "semantic_clue"` so downstream Agents
  never confuse associative clues with verified structural graph edges.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
from typing import Any, Sequence

from auto_data_graph.runtime.token_estimation import estimate_tokens

from .agent_context import agent_context
from .retriever import SubgraphRetriever

_SEMANTIC_CLUE_MAX_BYTES = 16000


def _meta_path_allowed_relations(meta_paths: Sequence[dict[str, Any]] | None) -> set[str]:
    if not meta_paths:
        return set()
    return {str(item.get('relation') or '').strip() for item in meta_paths if isinstance(item, dict) and item.get('relation')}


def _meta_path_allowed_types(meta_paths: Sequence[dict[str, Any]] | None) -> set[str]:
    if not meta_paths:
        return set()
    kinds: set[str] = set()
    for item in meta_paths:
        if not isinstance(item, dict):
            continue
        for key in ('source_concept', 'target_concept'):
            val = str(item.get(key) or '').strip()
            if val:
                kinds.add(val)
    return kinds


def _node_tables_and_docs(conn, cohorts: Sequence[str], node_ids: Sequence[str]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Read authorized source tables and cited document IDs for anchor nodes."""
    if not cohorts or not node_ids:
        return {}, {}
    c_marks = ','.join('?' for _ in cohorts)
    n_marks = ','.join('?' for _ in node_ids)
    rows = conn.execute(
        f"""
        SELECT node_id, source_tables_json, observations_json
        FROM kg_node_scope_views
        WHERE scope_ref IN ({c_marks}) AND node_id IN ({n_marks})
        """,
        [*cohorts, *node_ids],
    ).fetchall()
    tables_by_node: dict[str, set[str]] = defaultdict(set)
    docs_by_node: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        nid = row['node_id']
        for tbl in json.loads(row['source_tables_json'] or '[]'):
            if isinstance(tbl, str) and tbl:
                tables_by_node[nid].add(tbl)
        for obs in json.loads(row['observations_json'] or '[]'):
            if not isinstance(obs, dict):
                continue
            for ref in obs.get('evidence_refs') or []:
                if isinstance(ref, str) and ref.startswith('document:'):
                    docs_by_node[nid].add(ref)
            prov = obs.get('provenance') or {}
            src = prov.get('source') or {}
            if src.get('table'):
                qname = f"{src.get('source_id', '')}:{src.get('schema', 'public')}.{src['table']}"
                tables_by_node[nid].add(qname)
    return tables_by_node, docs_by_node


def _cooccurrence_clues(
    retriever: SubgraphRetriever,
    cohorts: Sequence[str],
    anchor_ids: Sequence[str],
    exclude_ids: set[str],
    *,
    limit: int,
    preferred_types: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Find authorized nodes co-occurring in the same source tables or cited documents as anchors."""
    if not cohorts or not anchor_ids or limit <= 0:
        return []
    with closing(retriever.index._connect()) as conn:
        anchor_tables, anchor_docs = _node_tables_and_docs(conn, cohorts, anchor_ids)
        table_to_anchors: dict[str, list[str]] = defaultdict(list)
        doc_to_anchors: dict[str, list[str]] = defaultdict(list)
        for nid, tbls in anchor_tables.items():
            for t in tbls:
                table_to_anchors[t].append(nid)
        for nid, docs in anchor_docs.items():
            for d in docs:
                doc_to_anchors[d].append(nid)

        if not table_to_anchors and not doc_to_anchors:
            return []

        c_marks = ','.join('?' for _ in cohorts)
        # Bounded scan over authorized scope views (never crosses unauthorized cohorts)
        rows = conn.execute(
            f"""
            SELECT v.node_id, n.kind, n.identity_json, v.display_name, v.chinese_name,
                   v.english_name, v.source_tables_json, v.observations_json
            FROM kg_node_scope_views v
            JOIN kg_nodes n ON n.node_id = v.node_id
            WHERE v.scope_ref IN ({c_marks})
            LIMIT 4000
            """,
            list(cohorts),
        ).fetchall()

    candidates: dict[str, dict[str, Any]] = {}
    for row in rows:
        nid = row['node_id']
        if nid in exclude_ids:
            continue
        node_tables = set(json.loads(row['source_tables_json'] or '[]'))
        node_docs: set[str] = set()
        for obs in json.loads(row['observations_json'] or '[]'):
            if not isinstance(obs, dict):
                continue
            for ref in obs.get('evidence_refs') or []:
                if isinstance(ref, str) and ref.startswith('document:'):
                    node_docs.add(ref)
            src = (obs.get('provenance') or {}).get('source') or {}
            if src.get('table'):
                node_tables.add(f"{src.get('source_id', '')}:{src.get('schema', 'public')}.{src['table']}")

        shared_tables = sorted(node_tables & table_to_anchors.keys())
        shared_docs = sorted(node_docs & doc_to_anchors.keys())
        if not shared_tables and not shared_docs:
            continue

        entry = candidates.get(nid)
        if entry is None:
            entry = {
                'node_id': nid,
                'kind': row['kind'],
                'label': row['chinese_name'] or row['display_name'] or row['english_name'] or nid,
                'identity': json.loads(row['identity_json'] or '{}'),
                'shared_tables': set(),
                'shared_docs': set(),
                'anchor_ids': set(),
            }
            candidates[nid] = entry
        for t in shared_tables:
            entry['shared_tables'].add(t)
            entry['anchor_ids'].update(table_to_anchors[t])
        for d in shared_docs:
            entry['shared_docs'].add(d)
            entry['anchor_ids'].update(doc_to_anchors[d])

    scored: list[tuple[float, dict[str, Any]]] = []
    for entry in candidates.values():
        score = len(entry['shared_docs']) * 2.0 + len(entry['shared_tables']) * 1.2 + len(entry['anchor_ids']) * 0.5
        if preferred_types and entry['kind'] in preferred_types:
            score += 0.8
        channel = 'co_document' if entry['shared_docs'] and not entry['shared_tables'] else (
            'co_table_and_document' if entry['shared_docs'] and entry['shared_tables'] else 'co_table'
        )
        clue = {
            'node_id': entry['node_id'],
            'kind': entry['kind'],
            'label': entry['label'],
            'identity': entry['identity'],
            'evidence_level': 'semantic_clue',
            'expansion_channel': channel,
            'score': round(score, 4),
            'anchor_node_ids': sorted(entry['anchor_ids']),
            'clue_basis': {
                'shared_tables': sorted(entry['shared_tables']),
                'shared_documents': sorted(entry['shared_docs']),
            },
        }
        scored.append((score, clue))

    scored.sort(key=lambda item: (-item[0], item[1]['node_id']))
    return [item[1] for item in scored[:limit]]


def _vector_neighbor_clues(
    retriever: SubgraphRetriever,
    cohorts: Sequence[str],
    query: str,
    anchor_ids: Sequence[str],
    exclude_ids: set[str],
    *,
    limit: int,
    min_score: float = 0.45,
) -> list[dict[str, Any]]:
    """Find authorized semantic nearest-neighbor entities via local vector store when available."""
    if (
        limit <= 0
        or not cohorts
        or retriever.embedder is None
        or retriever.vectors is None
        or not query.strip()
    ):
        return []
    try:
        qvec = retriever.embedder.embed([query])[0]
        raw_hits = retriever.vectors.search(qvec, cohorts=list(cohorts), top_k=limit + len(exclude_ids) + 8)
    except Exception:
        return []

    filtered = [h for h in raw_hits if h.get('node_id') not in exclude_ids and float(h.get('score', 0.0)) >= min_score]
    if not filtered:
        return []
    hit_ids = [h['node_id'] for h in filtered[:limit]]
    node_meta: dict[str, dict[str, Any]] = {}
    with closing(retriever.index._connect()) as conn:
        c_marks = ','.join('?' for _ in cohorts)
        n_marks = ','.join('?' for _ in hit_ids)
        rows = conn.execute(
            f"""
            SELECT v.node_id, n.kind, n.identity_json, v.display_name, v.chinese_name, v.english_name
            FROM kg_node_scope_views v
            JOIN kg_nodes n ON n.node_id = v.node_id
            WHERE v.scope_ref IN ({c_marks}) AND v.node_id IN ({n_marks})
            """,
            [*cohorts, *hit_ids],
        ).fetchall()
        for r in rows:
            node_meta.setdefault(r['node_id'], {
                'kind': r['kind'],
                'label': r['chinese_name'] or r['display_name'] or r['english_name'] or r['node_id'],
                'identity': json.loads(r['identity_json'] or '{}'),
            })

    clues: list[dict[str, Any]] = []
    for h in filtered[:limit]:
        nid = h['node_id']
        meta = node_meta.get(nid)
        if not meta:
            continue
        clues.append({
            'node_id': nid,
            'kind': meta['kind'],
            'label': meta['label'],
            'identity': meta['identity'],
            'evidence_level': 'semantic_clue',
            'expansion_channel': 'vector_neighbor',
            'score': round(float(h['score']), 4),
            'anchor_node_ids': list(anchor_ids[:4]),
            'clue_basis': {'vector_similarity': round(float(h['score']), 4)},
        })
    return clues


def _bound_semantic_clues(clues: list[dict[str, Any]], max_bytes: int = _SEMANTIC_CLUE_MAX_BYTES) -> tuple[list[dict[str, Any]], bool]:
    kept: list[dict[str, Any]] = []
    used = 0
    truncated = False
    for item in clues:
        encoded = len(json.dumps(item, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        if kept and used + encoded > max_bytes:
            truncated = True
            break
        kept.append(item)
        used += encoded
    return kept, truncated


def retrieve_dual_graph_context(
    retriever: SubgraphRetriever,
    query: str,
    *,
    scopes: Sequence[str],
    version: str | None = None,
    ontology_version: str | None = None,
    meta_paths: Sequence[dict[str, Any]] | None = None,
    hops: int = 2,
    limit: int = 24,
    semantic_top_k: int = 8,
    cooccurrence_top_k: int = 8,
    method: str = 'hybrid',
    business_context: Any = None,
    sources: Sequence[Any] = (),
) -> dict[str, Any]:
    """Execute dual-path retrieval (structural expansion + isolated semantic/co-occurrence clues)."""
    cohorts = retriever.authorized_cohorts(scopes, business_context=business_context)
    effective_method = method
    if effective_method in {'hybrid', 'vector'} and (retriever.embedder is None or retriever.vectors is None):
        effective_method = 'keyword'

    # Path A: Structural retrieval & expansion through existing proven SubgraphRetriever
    answer = retriever.retrieve(
        query,
        scopes=list(scopes),
        hops=hops,
        max_nodes=limit,
        method=effective_method,
        business_context=business_context,
    )

    allowed_rels = _meta_path_allowed_relations(meta_paths)
    allowed_types = _meta_path_allowed_types(meta_paths)
    meta_path_filtered_edges = 0
    if allowed_rels and answer.get('edges'):
        original_edges = list(answer['edges'])
        matched_edges = [e for e in original_edges if e.get('relation') in allowed_rels]
        if matched_edges:
            meta_path_filtered_edges = len(original_edges) - len(matched_edges)
            answer = {**answer, 'edges': matched_edges}

    structural_ctx = agent_context(answer, version=version, sources=sources)
    structural_node_ids = {n['id'] for n in structural_ctx.get('nodes') or [] if n.get('id')}
    anchor_ids = [
        seed['node_id']
        for slot in (answer.get('slots') or [])
        for seed in (slot.get('seeds') or [])
        if seed.get('node_id')
    ]
    if not anchor_ids:
        anchor_ids = [n['id'] for n in (structural_ctx.get('nodes') or [])[:6] if n.get('id')]

    # Path B: Semantic & Co-occurrence expansion (strictly isolated with independent quotas)
    vec_clues = _vector_neighbor_clues(
        retriever,
        cohorts,
        query,
        anchor_ids,
        structural_node_ids,
        limit=semantic_top_k,
    )
    seen_clue_ids = structural_node_ids | {c['node_id'] for c in vec_clues}
    co_clues = _cooccurrence_clues(
        retriever,
        cohorts,
        anchor_ids,
        seen_clue_ids,
        limit=cooccurrence_top_k,
        preferred_types=allowed_types or None,
    )
    all_clues = vec_clues + co_clues
    bounded_clues, semantic_truncated = _bound_semantic_clues(all_clues)

    payload = {
        'format': 'auto-data-graph.agent-context.v2',
        'ontology_version': ontology_version,
        'graph_version': version,
        'question': query,
        'access_scopes': list(scopes),
        'retrieval_method': effective_method,
        'meta_path_guided': bool(allowed_rels),
        'meta_path_filtered_edges': meta_path_filtered_edges,
        'structural_evidence': structural_ctx,
        'semantic_expansions': {
            'notice': 'Supplementary vector-similarity and co-table/co-document clues only; NOT verified structural graph edges.',
            'truncated': semantic_truncated,
            'counts': {
                'vector_neighbor': sum(1 for c in bounded_clues if c['expansion_channel'] == 'vector_neighbor'),
                'co_occurrence': sum(1 for c in bounded_clues if c['expansion_channel'] != 'vector_neighbor'),
                'total': len(bounded_clues),
            },
            'clues': bounded_clues,
        },
    }
    payload['estimated_tokens'] = estimate_tokens(json.dumps(payload, ensure_ascii=False, separators=(',', ':')))
    return payload
