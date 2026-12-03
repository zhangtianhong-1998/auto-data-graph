"""Decoupled ontology graph retrieval returning pruned Apache Ossie slices and Meta-paths."""
from __future__ import annotations

from collections import defaultdict, deque
import math
import re
from typing import Any, Sequence

from auto_data_graph.ontology.models import OntologySpec
from auto_data_graph.ontology.ossie import export_ossie_slice

from .store_sqlite import normalize_term

_TOKEN_RE = re.compile(r'[A-Za-z0-9_]+|[\u4e00-\u9fff]+')


def _tokenize(text: str) -> list[str]:
    norm = normalize_term(text)
    if not norm:
        return []
    tokens: list[str] = []
    for part in _TOKEN_RE.findall(norm):
        tokens.append(part)
        # Add Chinese 2-grams for partial phrase recall without external tokenizers.
        if len(part) > 2 and any('\u4e00' <= ch <= '\u9fff' for ch in part):
            for idx in range(len(part) - 1):
                tokens.append(part[idx:idx + 2])
    return list(dict.fromkeys(tokens))


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _score_concept_lexical(
    query_norm: str,
    query_tokens: list[str],
    concept,
    mappings_for_concept: list[Any],
    rules_for_concept: list[Any],
) -> tuple[float, list[str]]:
    score = 0.0
    reasons: list[str] = []

    cname_norm = normalize_term(concept.name)
    if cname_norm and (cname_norm == query_norm or cname_norm in query_norm or query_norm in cname_norm):
        score += 5.0
        reasons.append(f'concept_name:{concept.name}')

    for alias in concept.surface_names:
        anorm = normalize_term(alias)
        if anorm and (anorm == query_norm or anorm in query_norm or query_norm in anorm):
            score += 4.5
            reasons.append(f'surface_name:{alias}')

    for prop in concept.properties:
        pnorm = normalize_term(prop.name)
        if pnorm and len(pnorm) >= 2 and (pnorm in query_norm or any(tok == pnorm for tok in query_tokens)):
            score += 2.5
            reasons.append(f'property:{prop.name}')

    for rule in rules_for_concept:
        for kw in rule.trigger_keywords:
            kwn = normalize_term(kw)
            if kwn and kwn in query_norm:
                score += 2.5
                reasons.append(f'rule_keyword:{kw}')

    # Token overlap over full concept document text (name + aliases + description + props + mapped tables/cols)
    bag_parts = [
        concept.name,
        concept.description,
        *concept.surface_names,
        *concept.key_names,
        *(p.name + ' ' + p.description for p in concept.properties),
        *(r.name + ' ' + r.description + ' ' + ' '.join(r.trigger_keywords) for r in rules_for_concept),
        *(f'{m.table} {" ".join(m.key_columns)} {" ".join(m.properties_map.values())}' for m in mappings_for_concept),
    ]
    doc_norm = normalize_term(' '.join(bag_parts))
    doc_tokens = set(_tokenize(doc_norm))
    overlap = [tok for tok in query_tokens if tok in doc_tokens or (len(tok) >= 2 and tok in doc_norm)]
    if overlap:
        score += min(4.0, len(overlap) * 0.9)
        if not reasons:
            reasons.append('token_overlap:' + ','.join(overlap[:4]))

    return round(score, 4), list(dict.fromkeys(reasons))


def retrieve_ontology(
    spec: OntologySpec,
    query: str,
    *,
    version_id: str | None = None,
    top_k_concepts: int = 8,
    max_hops: int = 1,
    include_mappings: bool = True,
    tables: Sequence[dict[str, Any]] = (),
    embedder: Any = None,
) -> dict[str, Any]:
    """Recall relevant concepts/relations/constraints and return a pruned Apache Ossie slice."""
    top_k = max(1, min(int(top_k_concepts), 64))
    hops = max(0, min(int(max_hops), 3))
    qtext = str(query or '').strip()
    qnorm = normalize_term(qtext)
    qtokens = _tokenize(qtext)

    entity_concepts = [c for c in spec.concepts if c.kind == 'entity']
    if not entity_concepts:
        return {
            'ontology_version': version_id,
            'query': qtext,
            'matched_concepts': [],
            'meta_paths': [],
            'constraints': [],
            'referenced_tables': [],
            'ontology_slice': export_ossie_slice(spec, concept_names=set(), include_mappings=include_mappings, tables=tables),
        }

    mappings_by_concept: dict[str, list[Any]] = defaultdict(list)
    for m in spec.mappings:
        if m.target_kind in {'entity', 'metadata_column'}:
            mappings_by_concept[m.target_id].append(m)

    rules_by_target: dict[str | None, list[Any]] = defaultdict(list)
    for rule in spec.rules:
        rules_by_target[rule.target_id].append(rule)

    # 1. Lexical ranking (or full overview when query is empty)
    scored: list[dict[str, Any]] = []
    if not qnorm:
        for c in entity_concepts[:top_k]:
            scored.append({'concept': c.name, 'score': 1.0, 'reasons': ['all_concepts']})
    else:
        lex_scores: dict[str, tuple[float, list[str]]] = {}
        for c in entity_concepts:
            s, reasons = _score_concept_lexical(
                qnorm, qtokens, c, mappings_by_concept.get(c.name, []), rules_by_target.get(c.name, [])
            )
            # Also boost if a relation name/verbalization mentioning this concept matches the query
            for rel in spec.relations:
                if rel.source_concept == c.name or rel.target_concept == c.name:
                    rtext = normalize_term(f'{rel.name} {rel.description} {" ".join(rel.verbalizes)}')
                    if any(len(tok) >= 2 and tok in rtext for tok in qtokens):
                        s += 1.0
                        reasons.append(f'relation:{rel.name}')
            if s > 0:
                lex_scores[c.name] = (round(s, 4), list(dict.fromkeys(reasons)))

        # Optional vector RRF blending when embedder is active
        vec_ranks: dict[str, tuple[int, float]] = {}
        if embedder is not None and entity_concepts:
            try:
                texts = [
                    ' '.join([
                        c.name,
                        c.description,
                        *c.surface_names,
                        *(p.name for p in c.properties),
                    ])
                    for c in entity_concepts
                ]
                vecs = embedder.embed([qtext, *texts])
                if len(vecs) == len(texts) + 1:
                    qvec = vecs[0]
                    sims = sorted(
                        [(entity_concepts[i].name, _cosine(qvec, vecs[i + 1])) for i in range(len(entity_concepts))],
                        key=lambda item: (-item[1], item[0]),
                    )
                    for rank, (cname, sim) in enumerate(sims, 1):
                        if sim >= 0.35:
                            vec_ranks[cname] = (rank, round(float(sim), 4))
            except Exception:
                vec_ranks = {}

        lex_order = sorted(lex_scores.items(), key=lambda item: (-item[1][0], item[0]))
        lex_rank_map = {cname: idx + 1 for idx, (cname, _) in enumerate(lex_order)}
        candidates = set(lex_scores.keys()) | set(vec_ranks.keys())

        for cname in sorted(candidates):
            lr = lex_rank_map.get(cname)
            vr_info = vec_ranks.get(cname)
            rrf = (1.2 / (20 + lr) if lr is not None else 0.0) + (1.0 / (20 + vr_info[0]) if vr_info else 0.0)
            lscore, reasons = lex_scores.get(cname, (0.0, []))
            if vr_info is not None:
                reasons = [*reasons, f'vector_sim:{vr_info[1]}']
            scored.append({
                'concept': cname,
                'score': round(rrf + lscore * 0.01, 6),
                'lexical_score': lscore,
                'vector_score': vr_info[1] if vr_info else None,
                'reasons': reasons,
            })
        scored.sort(key=lambda item: (-item['score'], item['concept']))
        scored = scored[:top_k]

    seed_names = {item['concept'] for item in scored}

    # 2. Bounded ontology-graph hop expansion (relations + extends)
    adj: dict[str, set[str]] = defaultdict(set)
    for rel in spec.relations:
        adj[rel.source_concept].add(rel.target_concept)
        adj[rel.target_concept].add(rel.source_concept)
    concept_map = spec.concept_map()
    for c in entity_concepts:
        for parent in c.extends:
            if parent in concept_map:
                adj[c.name].add(parent)
                adj[parent].add(c.name)

    selected_concepts = set(seed_names)
    queue: deque[tuple[str, int]] = deque((name, 0) for name in sorted(seed_names))
    while queue:
        current, depth = queue.popleft()
        if depth >= hops:
            continue
        for nxt in sorted(adj.get(current, ())):
            if nxt not in selected_concepts:
                selected_concepts.add(nxt)
                queue.append((nxt, depth + 1))

    # 3. Collect meta-paths, constraints, and referenced physical tables
    meta_paths: list[dict[str, Any]] = []
    selected_relations: set[str] = set()
    for rel in spec.relations:
        if rel.source_concept in selected_concepts and rel.target_concept in selected_concepts:
            selected_relations.add(rel.name)
            meta_paths.append({
                'source_concept': rel.source_concept,
                'relation': rel.name,
                'target_concept': rel.target_concept,
                'relation_role': rel.relation_role,
                'hierarchy_orientation': rel.hierarchy_orientation,
                'multiplicity': rel.multiplicity,
                'is_transitive': rel.is_transitive,
                'is_symmetric': rel.is_symmetric,
                'inverse_of': rel.inverse_of,
                'verbalizes': list(rel.verbalizes),
            })

    constraints = []
    for rule in spec.rules:
        if rule.target_id is None or rule.target_id in selected_concepts or rule.target_id in selected_relations:
            constraints.append(rule.model_dump(mode='json'))

    ref_tables_seen: set[tuple[str, str, str]] = set()
    referenced_tables: list[dict[str, str]] = []
    for m in spec.mappings:
        included = (
            (m.target_kind in {'entity', 'metadata_column'} and m.target_id in selected_concepts)
            or (m.target_kind == 'relation' and m.target_id in selected_relations)
        )
        if not included:
            continue
        for src_id, sch, tbl in (
            (m.source_id, m.schema_name, m.table),
            *((lk.source_id, lk.schema_name, lk.table) for lk in (m.source_lookup, m.target_lookup)
              if lk is not None and lk.source_id != '__base_graph__'),
        ):
            tkey = (src_id, sch, tbl)
            if tkey not in ref_tables_seen:
                ref_tables_seen.add(tkey)
                referenced_tables.append({'source_id': src_id, 'schema': sch, 'table': tbl})

    ontology_slice = export_ossie_slice(
        spec,
        concept_names=selected_concepts,
        relation_names=selected_relations,
        include_mappings=include_mappings,
        tables=tables,
    )

    return {
        'ontology_version': version_id,
        'query': qtext,
        'matched_concepts': scored,
        'expanded_concepts': sorted(selected_concepts - seed_names),
        'meta_paths': meta_paths,
        'constraints': constraints,
        'referenced_tables': referenced_tables,
        'ontology_slice': ontology_slice,
    }
