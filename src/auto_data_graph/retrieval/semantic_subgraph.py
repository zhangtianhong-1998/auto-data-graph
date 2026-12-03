"""General multi-anchor pruned semantic subgraph retrieval with Top-K candidates,
hub-safe shortest bridging, hierarchy drill-down summaries, and deliverable context packs."""
from __future__ import annotations

from collections import defaultdict, deque
from itertools import combinations
import math
import re
from typing import Any, Sequence

import yaml

from .locales import LanguagePack, default_legacy_compat_enabled, get_language_pack
from .retriever import QuerySlot, is_literal_span
from .store_sqlite import normalize_term

_DEF_VARIANT_RE = re.compile(r'__def_[0-9a-f]{16,64}$', re.I)


def clean_type_name(name: str | None) -> str:
    """Strip internal merge definition-variant hash suffixes from user-facing type/relation names."""
    return _DEF_VARIANT_RE.sub('', str(name or ''))


_CLAUSE_SPLIT = re.compile(r'[，。！？；、,;!?/\n\t\r]+| {2,}')
_SCRIPT_BOUNDARY = re.compile(r'(\d+号[\u4e00-\u9fff]+|[A-Za-z0-9][A-Za-z0-9_+.\-]*|[\u4e00-\u9fff]+)')
_ASCII_WORD_RE = re.compile(r'^[a-z][a-z0-9_\-]{1,31}')

# Tight semantic acceptance gates for residual chunks without lexical matches.
_RESIDUAL_VECTOR_THRESHOLD_MULTI = 0.65
_RESIDUAL_VECTOR_THRESHOLD_SOLE = 0.56
_CHINESE_RE = re.compile(r'[\u4e00-\u9fff]')


def _english_singular(word: str) -> str:
    w = (word or '').strip().casefold()
    if len(w) <= 3 or not w.isascii():
        return w
    if w.endswith('ies') and len(w) >= 5:
        return w[:-3] + 'y'
    if w.endswith(('ses', 'xes', 'zes', 'ches', 'shes')) and len(w) >= 5:
        return w[:-2]
    if w.endswith('s') and not w.endswith('ss'):
        return w[:-1]
    return w


def _ordered_subsequence_match(query_norm: str, target_norm: str) -> bool:
    """Domain-agnostic non-contiguous ordered subsequence abbreviation matcher
    (e.g. short abbreviated form -> full entity name, excluding plain contiguous prefixes/substrings)."""
    qlen, tlen = len(query_norm), len(target_norm)
    if qlen < 3 or tlen <= qlen or tlen > qlen * 2 + 2 or query_norm in target_norm:
        return False
    positions: list[int] = []
    cursor = 0
    for ch in query_norm:
        pos = target_norm.find(ch, cursor)
        if pos < 0:
            return False
        positions.append(pos)
        cursor = pos + 1
    max_gap = max((positions[i + 1] - positions[i] - 1 for i in range(qlen - 1)), default=0)
    if max_gap > 3:
        return False
    span = positions[-1] - positions[0] + 1
    if target_norm.startswith(query_norm[:2]):
        return (qlen / tlen) >= 0.45
    return positions[0] <= 2 and (qlen / span) >= 0.55 and (qlen / tlen) >= 0.45


def _resolve_hub_degree_limit(retriever, requested_limit: int | None) -> int:
    if requested_limit is not None:
        return max(10, int(requested_limit))
    stats = retriever.index.graph_stats() if hasattr(retriever.index, 'graph_stats') else {}
    node_count = int(stats.get('node_count') or 0)
    deg_p95 = int(stats.get('degree_p95') or 0)
    if node_count >= 500 and deg_p95 > 60:
        return min(500, max(250, deg_p95 * 3))
    return 250


def _narrow_contexts(
    active: list[dict[str, Any]],
    incoming: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Intersect active business_context slices with incoming candidate contexts via _join_contexts."""
    from auto_data_graph.contracts import canonical
    from .retriever import _join_contexts

    if not incoming:
        return active
    next_active: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    for prev in active:
        for ctx in incoming:
            merged = _join_contexts(prev, ctx)
            if merged is not None:
                tok = canonical(merged)
                if tok not in seen_tokens:
                    seen_tokens.add(tok)
                    next_active.append(merged)
    return next_active[:64]


def _obs_context_slices(observations: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    from auto_data_graph.construction.contexts import support_business_context
    from auto_data_graph.contracts import canonical

    slices: list[dict[str, Any]] = []
    seen: set[str] = set()
    for obs in observations or ():
        if not isinstance(obs, dict):
            continue
        norm_ctx = support_business_context(obs)
        compact = {k: norm_ctx[k] for k in ('status', 'dimensions', 'value_types')}
        tok = canonical(compact)
        if tok not in seen:
            seen.add(tok)
            slices.append(compact)
    return slices


def _edge_context_slices(retriever, edge: dict[str, Any]) -> list[dict[str, Any]]:
    cohort_map = getattr(retriever, 'cohort_contexts', None) or {}
    edge_cohorts = edge.get('cohorts') or ()
    if cohort_map and edge_cohorts:
        mapped = [cohort_map[c] for c in edge_cohorts if c in cohort_map]
        if mapped:
            return mapped
    return _obs_context_slices(edge.get('observations') or ())


def _edges_context_compatible(retriever, edges: Sequence[dict[str, Any]]) -> bool:
    """Verify that multi-hop edges share at least one mutually compatible business_context slice."""
    if len(edges) < 2:
        return True
    active: list[dict[str, Any]] = [{'status': 'global', 'dimensions': {}, 'value_types': {}}]
    for edge in edges:
        edge_contexts = _edge_context_slices(retriever, edge)
        if not edge_contexts:
            continue
        active = _narrow_contexts(active, edge_contexts)
        if not active:
            return False
    return True


def _cohorts_compatible_with_contexts(
    retriever,
    cohorts: Sequence[str],
    active_contexts: Sequence[dict[str, Any]],
) -> list[str]:
    """Restrict authorized cohorts to those compatible with the active plan's business_context slice."""
    from .retriever import _join_contexts

    cohort_map = getattr(retriever, 'cohort_contexts', None) or {}
    if not cohort_map or not active_contexts:
        return list(cohorts)
    filtered = [
        tok for tok in cohorts
        if tok not in cohort_map or any(_join_contexts(ctx, cohort_map[tok]) is not None for ctx in active_contexts)
    ]
    return filtered


def _overlaps_protected(start: int, end: int, protected: Sequence[tuple[int, int]]) -> bool:
    return any(not (end <= p_start or start >= p_end) for p_start, p_end in protected)


def _short_chinese_label(raw_type: str, description: str | None) -> str:
    clean = clean_type_name(raw_type)
    if _CHINESE_RE.search(clean):
        return clean
    desc = ' '.join((description or '').split())
    if desc and _CHINESE_RE.search(desc):
        opening = re.split(r'[：:，,；;。\n]', desc, maxsplit=1)[0].strip()
        title = opening if 1 <= len(opening) <= 20 else desc[:20]
        return title
    return clean


def _build_type_vocab(
    index,
    cohorts: Sequence[str],
    *,
    permission_cohorts: Sequence[str] | None = None,
) -> tuple[dict[str, str], dict[str, str], dict[str, str], dict[str, str]]:
    """Build clean label & description lookups for authorized entity and relation types."""
    entity_labels: dict[str, str] = {}
    entity_descs: dict[str, str] = {}
    relation_labels: dict[str, str] = {}
    relation_descs: dict[str, str] = {}
    perm = permission_cohorts if permission_cohorts is not None else cohorts

    if hasattr(index, 'entity_type_descriptions'):
        try:
            ent_items = index.entity_type_descriptions(cohorts, permission_scopes=perm)
        except TypeError:
            ent_items = index.entity_type_descriptions(cohorts)
        for item in ent_items:
            raw = item.get('type') or ''
            desc = (item.get('description') or '').strip()
            if not raw:
                continue
            clean = clean_type_name(raw)
            label = _short_chinese_label(raw, desc)
            entity_labels[raw] = label
            entity_labels.setdefault(clean, label)
            if desc:
                entity_descs[raw] = desc
                entity_descs.setdefault(clean, desc)

    if hasattr(index, 'relation_type_descriptions'):
        try:
            rel_items = index.relation_type_descriptions(cohorts, permission_scopes=perm)
        except TypeError:
            rel_items = index.relation_type_descriptions(cohorts)
        for item in rel_items:
            raw = item.get('type') or ''
            desc = (item.get('description') or '').strip()
            if not raw:
                continue
            clean = clean_type_name(raw)
            label = _short_chinese_label(raw, desc)
            relation_labels[raw] = label
            relation_labels.setdefault(clean, label)
            if desc:
                relation_descs[raw] = desc
                relation_descs.setdefault(clean, desc)

    return entity_labels, entity_descs, relation_labels, relation_descs


def _kind_hint_map(
    index,
    cohorts: Sequence[str],
    *,
    permission_cohorts: Sequence[str] | None = None,
    lang_pack: LanguagePack | None = None,
) -> dict[str, set[str]]:
    """Map normalized entity kind names, declared surface_names, and concise type-definition tokens to authorized kinds."""
    pack = lang_pack or get_language_pack()
    kinds = index.authorized_kinds(cohorts)
    mapping: dict[str, set[str]] = defaultdict(set)
    perm = permission_cohorts if permission_cohorts is not None else cohorts

    def _register(raw_token: str, kind_name: str) -> None:
        norm_tok = normalize_term(raw_token)
        if not norm_tok:
            return
        mapping[norm_tok].add(kind_name)
        singular = _english_singular(norm_tok)
        if singular and singular != norm_tok:
            mapping[singular].add(kind_name)

    for kind in kinds:
        clean = clean_type_name(kind)
        _register(clean, kind)
        norm = normalize_term(clean)
        if norm:
            for part in re.split(r'[_\-\s]+', norm):
                if len(part) >= 3:
                    _register(part, kind)
    if hasattr(index, 'entity_type_descriptions'):
        try:
            defs = index.entity_type_descriptions(cohorts, permission_scopes=perm)
        except TypeError:
            defs = index.entity_type_descriptions(cohorts)
        for item in defs:
            kind = item.get('type')
            if not kind:
                continue
            for surface in (item.get('surface_names') or ()):
                _register(str(surface), kind)
            raw_desc = (item.get('description') or '').strip()
            if not raw_desc:
                continue
            # Only index the primary head title before parenthetical notes/examples.
            head_title = normalize_term(re.split(r'[（(：:，,；;。\n]', raw_desc, maxsplit=1)[0])
            if not head_title:
                continue
            # Also apply locale prefix/suffix stripping to multi-word English titles before splitting.
            stripped_title = head_title[:48].strip()
            for pat in pack.kind_prefix_res:
                stripped_title = pat.sub('', stripped_title).strip()
            for pat in pack.kind_suffix_res:
                stripped_title = pat.sub('', stripped_title).strip()
            if 2 <= len(stripped_title) <= 24 and stripped_title != head_title[:48].strip():
                _register(stripped_title, kind)
            for part in re.split(r'[、/\s与和及或的]+', head_title[:48]):
                part = part.strip()
                if 2 <= len(part) <= 24:
                    _register(part, kind)
                if 3 <= len(part) <= 24:
                    stem = part
                    for pat in pack.kind_prefix_res:
                        stem = pat.sub('', stem).strip()
                    for pat in pack.kind_suffix_res:
                        stem = pat.sub('', stem).strip()
                    if 2 <= len(stem) <= 16 and stem != part:
                        _register(stem, kind)
    return dict(mapping)


def _match_kind_hint_tail(
    tail: str,
    kind_hints: dict[str, set[str]],
) -> tuple[int, set[str]]:
    """Match a drill-down tail phrase against authorized entity kind hints (CJK or English)."""
    if not tail:
        return 0, set()
    # English / ASCII type word (e.g. 'sensors', 'production_lines', 'equipment')
    ascii_m = _ASCII_WORD_RE.match(tail)
    if ascii_m:
        word = ascii_m.group(0)
        for cand in (word, _english_singular(word)):
            if cand in kind_hints:
                return len(word), set(kind_hints[cand])
        return 0, set()

    # CJK exact kind hint lookup (longest first)
    max_len = min(8, len(tail))
    for length in range(max_len, 1, -1):
        candidate = tail[:length]
        if candidate in kind_hints:
            return length, set(kind_hints[candidate])

    # Domain-agnostic CJK head/substring match against longer description hints
    # (e.g. a concise entity noun matching a qualified type description).
    for length in range(min(6, len(tail)), 2, -1):
        candidate = tail[:length]
        if not re.fullmatch(r'[\u4e00-\u9fff]+', candidate):
            continue
        matched: set[str] = set()
        for hint_key, hint_kinds in kind_hints.items():
            if (len(hint_key) > length and len(hint_key) <= length * 2 + 2
                    and re.fullmatch(r'[\u4e00-\u9fff]+', hint_key)
                    and (hint_key.startswith(candidate) or hint_key.endswith(candidate))):
                matched.update(hint_kinds)
        if matched:
            return length, matched
    return 0, set()


def _extract_drill_targets_and_strip_modifiers(
    query: str,
    known_terms: Sequence[str],
    kind_hints: dict[str, set[str]],
    *,
    lang_pack: LanguagePack | None = None,
) -> tuple[str, list[str], dict[str, set[str]]]:
    """Detect domain-agnostic drill-down targets and strip temporal/analytical modifiers
    unless they belong to a real graph term."""
    pack = lang_pack or get_language_pack()
    # Preserve line boundaries so multi-line clauses stay separated for downstream clause splitting.
    raw_lines = [normalize_term(line) for line in (query or '').splitlines()]
    norm_query = '\n'.join(line for line in raw_lines if line)
    if not norm_query:
        return '', [], {}

    known_norm_set = {normalize_term(t) for t in known_terms if len(normalize_term(t)) >= 2}
    sorted_terms = sorted(
        {(normalize_term(t), t) for t in known_terms if len(normalize_term(t)) >= 2},
        key=lambda pair: (-len(pair[0]), pair[0]),
    )

    removed_mask = [False] * len(norm_query)
    drill_targets: dict[str, set[str]] = {}
    modifiers: list[str] = []
    seen_mod: set[str] = set()

    # 1. Detect explicit drill-down phrases using declarative LanguagePack drill triggers (zh/en).
    for trig_re in pack.drill_triggers:
        for match in trig_re.finditer(norm_query):
            trig_start, after_trig = match.span()
            if any(removed_mask[trig_start:after_trig]):
                continue
            tail = norm_query[after_trig:after_trig + 32]
            matched_len, matched_kinds = _match_kind_hint_tail(tail, kind_hints)
            if matched_len:
                end = after_trig + matched_len
                full_phrase = norm_query[trig_start:end].strip()
                # Only treat as drill-down if the combined phrase itself isn't a real entity name.
                if full_phrase not in known_norm_set:
                    drill_targets.setdefault(full_phrase, set()).update(matched_kinds)
                    for k in range(trig_start, end):
                        removed_mask[k] = True

    # 2. Protect remaining spans covered by exact authorized terms so modifiers never delete entity names.
    protected: list[tuple[int, int]] = []
    occupied = list(removed_mask)
    for tnorm, _ in sorted_terms:
        if tnorm.isdigit() and len(tnorm) <= 2:
            continue
        pos = 0
        while True:
            idx = norm_query.find(tnorm, pos)
            if idx < 0:
                break
            end = idx + len(tnorm)
            if is_literal_span(norm_query, idx, end) and not any(occupied[idx:end]):
                for k in range(idx, end):
                    occupied[k] = True
                protected.append((idx, end))
                pos = end
            else:
                pos = idx + 1

    # 3. Strip temporal and analytical framing modifiers outside protected spans.
    for pattern in (*pack.temporal_patterns, *pack.framing_patterns):
        for match in pattern.finditer(norm_query):
            s, e = match.span()
            if s == e or _overlaps_protected(s, e, protected) or any(removed_mask[s:e]):
                continue
            token = norm_query[s:e].strip()
            if not token:
                continue
            for k in range(s, e):
                removed_mask[k] = True
            if token not in seen_mod:
                seen_mod.add(token)
                modifiers.append(token)

    # Use newline as clause delimiter where modifiers/drill-triggers were stripped so single spaces
    # inside multi-token entity names stay intact.
    kept_chars = ['\n' if removed_mask[i] else ch for i, ch in enumerate(norm_query)]
    cleaned = re.sub(r'[ \t]*\n+[ \t]*', '\n', ''.join(kept_chars)).strip()
    return cleaned, modifiers, drill_targets


def _extract_clause_slots(
    clause: str,
    *,
    sorted_terms: list[tuple[str, str]],
    retriever,
    cohorts: Sequence[str],
    kind_hints: dict[str, set[str]],
    lang_pack: LanguagePack | None = None,
) -> tuple[list[QuerySlot], set[str], list[str]]:
    """Extract clean entity slots from one clause using fast local lexical checks (zero per-slot HTTP calls)."""
    pack = lang_pack or get_language_pack()
    if not clause:
        return [], set(), []
    occupied = [False] * len(clause)
    matches: list[tuple[int, int, str, str]] = []
    for tnorm, traw in sorted_terms:
        if tnorm.isdigit() and len(tnorm) <= 2:
            continue
        pos = 0
        while True:
            idx = clause.find(tnorm, pos)
            if idx < 0:
                break
            end = idx + len(tnorm)
            if is_literal_span(clause, idx, end) and not any(occupied[idx:end]):
                for k in range(idx, end):
                    occupied[k] = True
                matches.append((idx, end, traw, 'exact_term'))
                pos = end
            else:
                pos = idx + 1

    segments: list[tuple[int, int, str, str]] = []
    matches.sort(key=lambda item: item[0])
    cursor = 0
    for s, e, raw, src in matches:
        if s > cursor:
            segments.append((cursor, s, clause[cursor:s], 'residual'))
        segments.append((s, e, raw, src))
        cursor = e
    if cursor < len(clause):
        segments.append((cursor, len(clause), clause[cursor:], 'residual'))

    # Local index-driven compound-term protection: merge an exact CJK head with immediately
    # following characters ONLY when the combined span matches an indexed name (exact/prefix)
    # or is a verified ordered-subsequence abbreviation of an indexed entity name.
    merged_segments: list[tuple[int, int, str, str]] = []
    idx = 0
    while idx < len(segments):
        cur = segments[idx]
        if (idx + 1 < len(segments)
                and cur[3] == 'exact_term' and segments[idx + 1][3] == 'residual'
                and cur[1] == segments[idx + 1][0]):
            nxt = segments[idx + 1]
            left_text = cur[2]
            right_raw = nxt[2]
            right_cjk = re.match(r'^[\u4e00-\u9fff]{1,6}', right_raw)
            chosen_len = 0
            if right_cjk and right_raw[0] not in pack.trailing_conjunctions and re.fullmatch(r'[\u4e00-\u9fff]{1,3}', left_text):
                raw_suffix = right_cjk.group(0)[:4]
                left_candidates: list[str] | None = None
                for cand_len in range(len(raw_suffix), 0, -1):
                    cand_suf = raw_suffix[:cand_len]
                    if cand_suf[-1] in pack.trailing_conjunctions:
                        continue
                    compound = left_text + cand_suf
                    if cand_len == 1:
                        lex_hits = retriever.index.search_lexical(compound, scopes=cohorts, limit=4, field='name')
                        if any(h.get('match_type') == 'exact_name' for h in lex_hits):
                            chosen_len = 1
                            break
                        if left_candidates is None:
                            stem_hits = retriever.index.search_lexical(left_text, scopes=cohorts, limit=16, field='name')
                            stem_ids = [h['node_id'] for h in stem_hits]
                            stem_meta = retriever.index.load_authorized_nodes(stem_ids, scopes=cohorts) if stem_ids else {}
                            left_candidates = [
                                normalize_term(m.get('display_name') or '')
                                for m in stem_meta.values()
                                if normalize_term(m.get('display_name') or '')
                            ]
                        norm_comp = normalize_term(compound)
                        if any(_ordered_subsequence_match(norm_comp, cand_disp) for cand_disp in left_candidates):
                            chosen_len = 1
                            break
                        # Opt-in legacy compat fallback for single-char admin suffixes without longer target name.
                        if pack.legacy_domain_compat and cand_suf in pack.admin_suffix_chars and (
                            len(right_raw) == 1
                            or right_raw[1] in (pack.trailing_conjunctions | {'各', '每', '哪', '什', '所', '全'})
                            or not retriever.index.search_lexical(right_raw[:2], scopes=cohorts, limit=1, field='name')
                        ):
                            chosen_len = 1
                            break
                    elif cand_len >= 2:
                        lex_hits = retriever.index.search_lexical(compound, scopes=cohorts, limit=4, field='name')
                        if any(h.get('match_type') in {'exact_name', 'prefix'} for h in lex_hits):
                            chosen_len = cand_len
                            break
            elif right_cjk and len(right_cjk.group(0)) >= 3 and len(left_text) <= 6 and right_raw[0] in {'与', '和', '及'}:
                # Protect true compound entity names containing internal conjunctions ONLY when exact/prefix matched.
                raw_suffix = right_cjk.group(0)
                for cand_len in range(len(raw_suffix), 2, -1):
                    cand_suf = raw_suffix[:cand_len]
                    if cand_suf[-1] in pack.trailing_conjunctions:
                        continue
                    compound = left_text + cand_suf
                    lex_hits = retriever.index.search_lexical(compound, scopes=cohorts, limit=4, field='name')
                    if any(h.get('match_type') in {'exact_name', 'prefix'} for h in lex_hits):
                        chosen_len = cand_len
                        break
            if chosen_len > 0:
                compound = left_text + right_raw[:chosen_len]
                merged_segments.append((cur[0], cur[1] + chosen_len, compound, 'compound_term'))
                remainder = right_raw[chosen_len:]
                if remainder:
                    merged_segments.append((nxt[0] + chosen_len, nxt[1], remainder, 'residual'))
                idx += 2
                continue
        merged_segments.append(cur)
        idx += 1

    slots: list[QuerySlot] = []
    hinted_kinds: set[str] = set()
    ignored: list[str] = []

    for _, _, raw, src in merged_segments:
        if src in {'exact_term', 'compound_term'}:
            norm = normalize_term(raw)
            slots.append(QuerySlot(surface=raw, normalized=norm, source=src))
            continue

        # Split residual fragments at CJK / ASCII boundaries so mixed tokens cleanly separate.
        for token_match in _SCRIPT_BOUNDARY.finditer(raw):
            part = pack.edge_fillers_re.sub('', token_match.group(0)).strip()
            if len(part) >= 3 and part[-1] in {'里', '内'} and re.fullmatch(r'[\u4e00-\u9fff]+', part):
                if not retriever.index.exact_names([part], scopes=cohorts, limit_per_term=1).get(normalize_term(part)):
                    part = part[:-1]
            norm = normalize_term(part)
            if not norm or norm in pack.stopwords:
                continue
            if len(norm) == 1 and (norm in pack.single_char_noise or norm.isdigit()):
                ignored.append(part)
                continue
            if re.fullmatch(r'[\d\-~./]+', norm):
                ignored.append(part)
                continue
            singular_norm = _english_singular(norm)
            if norm in kind_hints or (singular_norm != norm and singular_norm in kind_hints):
                hinted_kinds.update(kind_hints.get(norm) or kind_hints.get(singular_norm) or ())
                exact = retriever.index.exact_names([norm], scopes=cohorts, limit_per_term=2)
                if not exact.get(norm):
                    continue
            # Only split a 4-8 char residual CJK span on a leading/trailing type word if the full
            # compound has no lexical hit AND the remaining stem matches a real lexical term.
            split_done = False
            if re.fullmatch(r'[\u4e00-\u9fff]{4,8}', norm):
                full_lex = retriever.index.search_lexical(part, scopes=cohorts, limit=2, field='name')
                if not full_lex:
                    for prefix_len in (2, 3):
                        head, tail = norm[:prefix_len], norm[prefix_len:]
                        if head in kind_hints and len(tail) >= 2 and tail not in pack.stopwords:
                            if retriever.index.search_lexical(part[prefix_len:], scopes=cohorts, limit=2, field='name'):
                                hinted_kinds.update(kind_hints[head])
                                slots.append(QuerySlot(surface=part[prefix_len:], normalized=tail, source='residual_chunk'))
                                split_done = True
                                break
                        tail_head, tail_end = norm[:-prefix_len], norm[-prefix_len:]
                        if tail_end in kind_hints and len(tail_head) >= 2 and tail_head not in pack.stopwords:
                            if retriever.index.search_lexical(part[:-prefix_len], scopes=cohorts, limit=2, field='name'):
                                hinted_kinds.update(kind_hints[tail_end])
                                slots.append(QuerySlot(surface=part[:-prefix_len], normalized=tail_head, source='residual_chunk'))
                                split_done = True
                                break
            if not split_done:
                slots.append(QuerySlot(surface=part, normalized=norm, source='residual_chunk'))

    return slots, hinted_kinds, ignored


def _score_slot_candidates(
    slot: QuerySlot,
    lex_hits: list[dict[str, Any]],
    vec_hits: list[dict[str, Any]],
    node_meta: dict[str, dict[str, Any]],
    limit: int,
    *,
    lang_pack: LanguagePack | None = None,
) -> list[dict[str, Any]]:
    """Combine lexical + vector scores cleanly while avoiding short code collisions over real names."""
    pack = lang_pack or get_language_pack()
    norm = slot.normalized
    lex_by_id = {h['node_id']: (rank, h) for rank, h in enumerate(lex_hits, 1)}
    vec_by_id = {h['node_id']: (rank, h) for rank, h in enumerate(vec_hits, 1)}
    all_ids = list(dict.fromkeys([*(h['node_id'] for h in lex_hits), *(h['node_id'] for h in vec_hits)]))

    scored: list[dict[str, Any]] = []
    for nid in all_ids:
        meta = node_meta.get(nid)
        if not meta:
            continue
        lr, lh = lex_by_id.get(nid, (None, None))
        vr, vh = vec_by_id.get(nid, (None, None))
        match_type = lh['match_type'] if lh else None
        vec_score = float(vh['score']) if vh else None
        disp_norm = normalize_term(meta.get('display_name') or '')
        cn_norm = normalize_term(meta.get('chinese_name') or '')
        en_norm = normalize_term(meta.get('english_name') or '')
        primary_names = [n for n in (disp_norm, cn_norm, en_norm) if n]
        alias_names = [normalize_term(a) for a in (meta.get('aliases') or ()) if normalize_term(a)]

        primary_exact = norm in primary_names
        level_head_exact = False
        if not primary_exact and len(norm) >= 2:
            for pname in primary_names:
                stripped_head = re.sub(
                    r'\s*[（(](?:[lL]\d+|\d+级|[一二三四五六七八九十]+级|level\s*\d+)[)）]$',
                    '',
                    pname,
                )
                if stripped_head != pname and stripped_head == norm:
                    level_head_exact = True
                    break
        subsequence_exact = False
        if not primary_exact and not level_head_exact and len(norm) >= 3:
            subsequence_exact = any(_ordered_subsequence_match(norm, pname) for pname in primary_names)

        # Opt-in legacy compat fallback for single-char admin suffixes without longer target name.
        stem_exact_match = False
        if (pack.legacy_domain_compat and not primary_exact and not subsequence_exact
                and len(norm) >= 3 and norm[-1] in pack.admin_suffix_chars and disp_norm):
            stem = norm[:-1]
            stem_exact_match = disp_norm == stem

        corroborated_alias = (
            norm in alias_names
            and len(norm) >= 2
            and (norm in disp_norm or (len(disp_norm) >= 2 and disp_norm in norm))
        )
        opaque_alias = norm in alias_names and not corroborated_alias
        exact_name = primary_exact or level_head_exact or subsequence_exact or corroborated_alias or stem_exact_match
        name_contains = any(norm in n for n in primary_names) if len(norm) >= 2 else False

        if primary_exact:
            rel = 1.06 + (0.08 * (vec_score or 0.0))
            confidence = 'exact'
        elif level_head_exact or subsequence_exact:
            rel = 1.05 + (0.08 * (vec_score or 0.0))
            confidence = 'exact'
        elif corroborated_alias or stem_exact_match:
            rel = 1.02 + (0.08 * (vec_score or 0.0))
            confidence = 'exact'
        elif opaque_alias:
            rel = 0.90 + (0.08 * (vec_score or 0.0))
            confidence = 'high'
        elif name_contains:
            extra_chars = min((len(n) - len(norm) for n in primary_names if norm in n), default=0)
            rel = (0.88 if extra_chars <= 3 else 0.82) + (0.12 * (vec_score or 0.0))
            confidence = 'high'
        elif match_type == 'exact_code':
            looks_like_code = bool(re.search(r'[\d_]', norm)) or len(norm) >= 5
            rel = (0.98 if looks_like_code else 0.74) + (0.06 * (vec_score or 0.0))
            confidence = 'exact' if looks_like_code else 'high'
        elif match_type == 'prefix':
            rel = 0.80 + (0.12 * (vec_score or 0.0))
            confidence = 'high'
        elif vec_score is not None:
            is_sub = match_type in {'substring', 'contains'}
            rel = (0.82 * vec_score) + (0.03 if is_sub else 0.0)
            confidence = 'high' if vec_score >= 0.78 else 'approximate'
        elif match_type in {'substring', 'contains'}:
            rel = 0.58
            confidence = 'approximate'
        else:
            rel = 0.45
            confidence = 'approximate'

        degree = int(meta.get('degree') or 0)
        if degree > 0:
            rel += 0.025 + min(0.03, 0.004 * math.log1p(degree))
        rrf = (1.0 / (60 + lr) if lr is not None else 0.0) + (1.0 / (60 + vr) if vr is not None else 0.0)
        rel += 0.15 * rrf

        scored.append({
            'node_id': nid,
            'kind': meta['kind'],
            'clean_kind': clean_type_name(meta['kind']),
            'display_name': meta.get('display_name') or nid,
            'degree': degree,
            'relevance': round(rel, 6),
            'rrf_score': round(rrf, 6),
            'vec_rank': vr,
            'vec_score': round(vec_score, 4) if vec_score is not None else None,
            'lex_rank': lr,
            'match_type': match_type or ('vector' if vec_score is not None else None),
            'match_confidence': confidence,
            'exact_name': exact_name,
            'name_contains': name_contains,
            'opaque_alias': opaque_alias,
        })

    scored.sort(key=lambda item: (-item['relevance'], -item['degree'], item['node_id']))
    has_exact = any(item['exact_name'] for item in scored)
    has_name_sub = any(item['name_contains'] for item in scored)
    if has_exact:
        # Keep exact matches, short name containment, exact codes, and authorized aliases;
        # avoid unrelated partial lexical/vector hits hijacking an exact slot.
        scored = [
            item for item in scored
            if (
                item['exact_name']
                or (item['name_contains'] and len(norm) <= 6)
                or item['match_type'] == 'exact_code'
                or item['opaque_alias']
            )
        ]
    elif has_name_sub:
        strong = [item for item in scored if item['name_contains'] or item['lex_rank'] is not None]
        vec_extras = [
            item for item in scored
            if item['lex_rank'] is None and item['vec_score'] is not None and item['vec_score'] >= 0.62
        ][:2]
        scored = strong[:max(1, limit - len(vec_extras))] + vec_extras
        scored.sort(key=lambda item: (-item['relevance'], -item['degree'], item['node_id']))

    # Diversify across (clean_kind, display_name) so duplicate clones of one type never crowd out sibling types.
    diversified: list[dict[str, Any]] = []
    overflow: list[dict[str, Any]] = []
    kind_name_counts: dict[tuple[str, str], int] = defaultdict(int)
    for item in scored:
        kn = (item['clean_kind'], item['display_name'])
        if kind_name_counts[kn] < 2:
            kind_name_counts[kn] += 1
            diversified.append(item)
        else:
            overflow.append(item)
    return (diversified + overflow)[:limit]


def _node_filter_values(
    node: dict[str, Any],
    key_columns: Sequence[str],
    obs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bind physical table key_columns to exact observed values without guessing composite key order."""
    cols = [str(c) for c in key_columns if c]
    if not cols:
        return {}
    observation = obs or {}
    orig = observation.get('original_key_values')
    if isinstance(orig, dict) and all(col in orig for col in cols):
        return {col: orig[col] for col in cols}
    src_id = observation.get('source_identity')
    if isinstance(src_id, dict) and isinstance(src_id.get('values'), list) and len(src_id['values']) == len(cols):
        return dict(zip(cols, src_id['values']))
    row_vals = (observation.get('row_context') or {}).get('values')
    if isinstance(row_vals, dict) and all(col in row_vals for col in cols):
        return {col: row_vals[col] for col in cols}
    identity = node.get('identity') or {}
    if not isinstance(identity, dict) or not identity:
        return {}
    knames = observation.get('identity_key_names')
    if isinstance(knames, list) and len(knames) == len(cols) and all(kn in identity for kn in knames):
        return {col: identity[kn] for col, kn in zip(cols, knames)}
    if all(col in identity for col in cols):
        return {col: identity[col] for col in cols}
    if len(cols) == 1 and len(identity) == 1:
        return {cols[0]: next(iter(identity.values()))}
    # For multi-column keys without explicit ordered key_names, match only unambiguous column/key names.
    matched: dict[str, Any] = {}
    used_keys: set[str] = set()
    for col in cols:
        col_low = col.casefold()
        candidates = [
            k for k in identity
            if k not in used_keys and (
                k.casefold() == col_low
                or col_low.endswith('_' + k.casefold())
                or k.casefold().endswith('_' + col_low)
            )
        ]
        if len(candidates) != 1:
            return {}
        chosen_k = candidates[0]
        used_keys.add(chosen_k)
        matched[col] = identity[chosen_k]
    return matched


def _build_related_tables(
    nodes: Sequence[dict[str, Any]],
    edges: Sequence[dict[str, Any]],
    *,
    total_connected_slots: int = 0,
    total_query_slots: int = 0,
    entity_labels: dict[str, str] | None = None,
    relation_labels: dict[str, str] | None = None,
    has_unapplied_constraints: bool = False,
) -> list[dict[str, Any]]:
    """Aggregate physical tables, exact column=value filter bindings, relations, and property columns."""
    from auto_data_graph.contracts import canonical

    elabels = entity_labels or {}
    rlabels = relation_labels or {}
    by_table: dict[str, dict[str, Any]] = {}

    def entry(table_name: str) -> dict[str, Any]:
        return by_table.setdefault(table_name, {
            'table': table_name,
            'covered_slots': set(),
            'bound_slots': set(),
            'slot_nodes': defaultdict(set),
            'slot_contexts': defaultdict(list),  # slot -> list of compatible context slices on this table
            'edge_contexts': [],
            'table_edges': [],
            'covered_node_ids': set(),
            'covered_nodes': {},
            'filter_bindings': {},  # (nid, tuple(cols)) -> binding dict
            'relations': set(),
            'relation_labels': set(),
            'key_columns': set(),
            'property_columns': set(),
            'edge_count': 0,
        })

    node_lookup = {n['id']: n for n in nodes}
    for node in nodes:
        nid = node['id']
        disp = node.get('display_name') or nid
        clean_kind = clean_type_name(node.get('kind'))
        kind_label = elabels.get(node.get('kind', ''), elabels.get(clean_kind, clean_kind))
        slots = node.get('matched_slots') or []
        tables = set(node.get('source_tables') or ())
        obs_by_table: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for obs in node.get('observations') or ():
            prov = obs.get('provenance') or {}
            src = prov.get('source') or {}
            obs_tables = set(obs.get('source_tables') or ())
            if src.get('table'):
                sid = src.get('source_id') or ''
                sch = src.get('schema') or 'public'
                obs_tables.add(f'{sid}.{sch}.{src["table"]}' if sid else f'{sch}.{src["table"]}')
            tables.update(obs_tables)
            for tbl in obs_tables:
                obs_by_table[tbl].append(obs)
                rec = entry(tbl)
                rec['key_columns'].update(prov.get('key_columns') or ())
                rec['property_columns'].update((prov.get('property_columns') or {}).values())
        for tbl in tables:
            rec = entry(tbl)
            rec['covered_node_ids'].add(nid)
            rec['covered_nodes'][nid] = disp
            rec['covered_slots'].update(slots)
            for sl in slots:
                rec['slot_nodes'][sl].add(nid)
            obs_list = obs_by_table.get(tbl) or []
            if slots and obs_list:
                obs_slices = _obs_context_slices(obs_list)
                for sl in slots:
                    rec['slot_contexts'][sl].extend(obs_slices)
            if node.get('is_seed') or slots:
                grouped_kcols: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
                for o in (obs_list or [{}]):
                    prov = o.get('provenance') or {}
                    kcols = tuple(str(c) for c in (prov.get('key_columns') or ()) if c)
                    grouped_kcols[kcols].append(o)
                # Prefer explicit key_columns groups over empty-column fallback.
                non_empty_groups = {k: v for k, v in grouped_kcols.items() if k}
                target_groups = non_empty_groups or grouped_kcols
                for kcols_tuple, group_obs in target_groups.items():
                    kcols = list(kcols_tuple)
                    distinct_by_canon: dict[str, dict[str, Any]] = {}
                    label_col: str | None = None
                    for o in group_obs:
                        prov = o.get('provenance') or {}
                        if not label_col and prov.get('label_column'):
                            label_col = prov['label_column']
                        vals = _node_filter_values(node, kcols, o)
                        if vals:
                            distinct_by_canon[canonical(vals)] = vals
                    if not distinct_by_canon:
                        continue
                    ordered_sets = [distinct_by_canon[ck] for ck in sorted(distinct_by_canon)]
                    bkey = (nid, kcols_tuple)
                    if len(ordered_sets) == 1:
                        values_payload: dict[str, Any] = ordered_sets[0]
                        extra_meta: dict[str, Any] = {}
                    elif len(kcols) == 1:
                        col0 = kcols[0]
                        values_payload = {col0: [vs[col0] for vs in ordered_sets]}
                        extra_meta = {'operator': 'in', 'value_sets': ordered_sets}
                    else:
                        values_payload = {
                            col: [vs[col] for vs in ordered_sets]
                            for col in kcols
                        }
                        extra_meta = {'operator': 'or_tuples', 'value_sets': ordered_sets}
                    rec['filter_bindings'][bkey] = {
                        'slot': '、'.join(slots) if slots else disp,
                        'entity': disp,
                        'kind': clean_kind,
                        'kind_label': kind_label,
                        'columns': kcols or list(ordered_sets[0].keys()),
                        'values': values_payload,
                        **extra_meta,
                        **({'label_column': label_col} if label_col else {}),
                    }
                    rec['bound_slots'].update(slots)

    for edge in edges:
        src_node = node_lookup.get(edge['source'])
        dst_node = node_lookup.get(edge['target'])
        clean_rel = clean_type_name(edge['relation'])
        rel_lbl = rlabels.get(edge['relation'], rlabels.get(clean_rel, clean_rel))
        tables = set(edge.get('source_tables') or ())
        edge_obs_by_tbl: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for obs in edge.get('observations') or ():
            tables.update(obs.get('source_tables') or ())
            prov = obs.get('provenance') or {}
            for tbl in obs.get('source_tables') or ():
                edge_obs_by_tbl[tbl].append(obs)
                rec = entry(tbl)
                rec['key_columns'].update(prov.get('source_key_columns') or ())
                rec['key_columns'].update(prov.get('target_key_columns') or ())
                rec['property_columns'].update((prov.get('property_columns') or {}).values())
                rec['property_columns'].update(prov.get('context_columns') or ())
        for tbl in tables:
            rec = entry(tbl)
            rec['edge_count'] += 1
            rec['table_edges'].append({'source': edge['source'], 'target': edge['target']})
            rec['relations'].add(clean_rel)
            rec['relation_labels'].add(rel_lbl)
            if edge_obs_by_tbl.get(tbl):
                rec['edge_contexts'].append(_obs_context_slices(edge_obs_by_tbl[tbl]))
            for ep in (src_node, dst_node):
                if ep:
                    rec['covered_node_ids'].add(ep['id'])
                    rec['covered_nodes'][ep['id']] = ep.get('display_name') or ep['id']
                    ep_slots = ep.get('matched_slots') or ()
                    rec['covered_slots'].update(ep_slots)
                    for sl in ep_slots:
                        rec['slot_nodes'][sl].add(ep['id'])

    def _table_contexts_compatible(item: dict[str, Any]) -> bool:
        active: list[dict[str, Any]] = [{'status': 'global', 'dimensions': {}, 'value_types': {}}]
        for sl in sorted(item['covered_slots']):
            slices = item['slot_contexts'].get(sl) or ()
            if slices:
                active = _narrow_contexts(active, slices)
                if not active:
                    return False
        for e_slices in item['edge_contexts']:
            if e_slices:
                active = _narrow_contexts(active, e_slices)
                if not active:
                    return False
        return True

    target_total = max(
        total_query_slots,
        total_connected_slots,
        max((len(v['covered_slots']) for v in by_table.values()), default=0),
    )

    def _table_connects_all_slots(item: dict[str, Any]) -> bool:
        if target_total <= 1:
            return True
        if not item['table_edges']:
            return False
        comps = _connected_components(list(item['covered_node_ids']), item['table_edges'])
        for comp in comps:
            comp_set = set(comp)
            if all(item['slot_nodes'].get(sl, set()) & comp_set for sl in item['covered_slots']):
                return True
        return False

    def _is_single_table_sufficient(item: dict[str, Any]) -> bool:
        return bool(
            not has_unapplied_constraints
            and target_total > 0
            and (total_query_slots == 0 or total_connected_slots >= total_query_slots)
            and len(item['covered_slots']) >= target_total
            and len(item['bound_slots']) >= target_total
            and (item['edge_count'] > 0 or target_total == 1)
            and _table_connects_all_slots(item)
            and _table_contexts_compatible(item)
        )

    ranked = sorted(
        by_table.values(),
        key=lambda item: (
            -int(_is_single_table_sufficient(item)),
            -len(item['bound_slots']),
            -len(item['covered_slots']),
            -item['edge_count'],
            -len(item['covered_node_ids']),
            item['table'],
        ),
    )
    return [
        {
            'table': item['table'],
            'covered_slots': sorted(item['covered_slots']),
            'coverage': f"{len(item['covered_slots'])}/{target_total}" if target_total else '0/0',
            'single_table_sufficient': _is_single_table_sufficient(item),
            'covered_node_ids': sorted(item['covered_node_ids']),
            'covered_nodes': [item['covered_nodes'][nid] for nid in sorted(item['covered_node_ids'])],
            'filter_bindings': sorted(item['filter_bindings'].values(), key=lambda b: (b['slot'], b['entity'])),
            'relations': sorted(item['relations']),
            'relation_labels': sorted(item['relation_labels']),
            'key_columns': sorted(item['key_columns']),
            'property_columns': sorted(item['property_columns'] - item['key_columns']),
            'node_count': len(item['covered_node_ids']),
            'edge_count': item['edge_count'],
        }
        for item in ranked
    ]


def _connected_components(node_ids: Sequence[str], edges: Sequence[dict[str, Any]]) -> list[list[str]]:
    id_set = set(node_ids)
    adj: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        adj[edge['source']].add(edge['target'])
        adj[edge['target']].add(edge['source'])
    visited: set[str] = set()
    components: list[list[str]] = []
    for nid in sorted(node_ids):
        if nid in visited:
            continue
        comp = []
        queue = deque([nid])
        visited.add(nid)
        while queue:
            cur = queue.popleft()
            comp.append(cur)
            for nxt in sorted(adj.get(cur, ())):
                if nxt not in visited and nxt in id_set:
                    visited.add(nxt)
                    queue.append(nxt)
        components.append(sorted(comp))
    components.sort(key=lambda c: (-len(c), c[0]))
    return components


def _format_identity_inline(identity: dict[str, Any]) -> str:
    if not identity:
        return ''
    parts = [f'{k}={v}' for k, v in identity.items() if v not in (None, '')]
    return '，'.join(parts[:3])


def _render_narrative(pack: dict[str, Any]) -> str:
    """Deterministic template-based Chinese summary derived strictly from visible subgraph fields."""
    entities = pack.get('entities') or []
    relations = pack.get('relations') or []
    expansions = pack.get('hierarchy_expansions') or []
    gaps = pack.get('gaps') or {}
    if not entities:
        return '当前授权范围内未命中与问句匹配的图谱实体。'

    ent_by_id = {e['id']: e for e in entities}
    anchors = [e for e in entities if e['role'] == 'anchor']
    bridges = [e for e in entities if e['role'] == 'bridge']

    # Anchor summary clause
    sentences: list[str] = []
    anchor_desc_parts = []
    for e in anchors:
        id_str = _format_identity_inline(e.get('identity') or {})
        type_part = e['kind_label'] if e['kind_label'] == e['kind'] else f"{e['kind_label']}({e['kind']})"
        detail = f"{type_part}，编码 {id_str}" if id_str else type_part
        anchor_desc_parts.append(f"「{e['name']}」（{detail}）")
    if anchor_desc_parts:
        sentences.append('本次定位到核心实体：' + '、'.join(anchor_desc_parts) + '。')

    if bridges:
        bridge_parts = [f"「{b['name']}」（{b['kind_label']}）" for b in bridges]
        sentences.append('上述实体通过桥接节点 ' + '、'.join(bridge_parts) + ' 建立拓扑关联。')

    # Topology relations (deduplicated by clean pair + relation)
    if relations:
        seen_rel: set[tuple[str, str, str]] = set()
        rel_clauses: list[str] = []
        for r in relations:
            sig = (r['source_name'], r['relation_label'], r['target_name'])
            if sig in seen_rel:
                continue
            seen_rel.add(sig)
            rel_clauses.append(f"「{r['source_name']}」经【{r['relation_label']}】关联「{r['target_name']}」")
            if len(rel_clauses) >= 6:
                break
        sentences.append('逻辑连接：' + '；'.join(rel_clauses) + '。')
    elif len(anchors) > 1:
        sentences.append('提示：已命中多个实体，但当前跳数与授权范围内未找到将其连通的关系边。')

    # Hierarchy / drill-down expansions
    for exp in expansions:
        target_lbl = exp['target_kind_label']
        if exp.get('scoped_to_anchors') is False:
            sentences.append(
                f"维度分组轴：「{exp['from_name']}」支持按【{target_lbl}】分组展开（全库共 {exp['total_count']} 项，需结合已选实体条件在表内过滤）。"
            )
        else:
            sample_names = [s['name'] for s in (exp.get('samples') or ())[:5]]
            sample_str = f"（例如：{'、'.join(sample_names)}等）" if sample_names else ''
            sentences.append(
                f"层级/维度展开：「{exp['from_name']}」下关联【{target_lbl}】共 {exp['total_count']} 个{sample_str}。"
            )

    # Approximate / gap notices
    approx = gaps.get('approximate_matches') or []
    if approx:
        approx_str = '、'.join(f"“{a['slot']}”→「{a['matched_entity']}」" for a in approx)
        sentences.append(f"语义近似提示（建议确认口径）：{approx_str}。")
    if gaps.get('unconnected_slots'):
        sentences.append(f"未连通项：{'、'.join(gaps['unconnected_slots'])}（未接入主连通子图）。")
    if gaps.get('unresolved_terms'):
        sentences.append(f"图谱未覆盖词：{'、'.join(gaps['unresolved_terms'])}。")
    if gaps.get('modifiers'):
        sentences.append(f"时间/分析修饰（需在查询计算阶段处理）：{'、'.join(gaps['modifiers'])}。")

    # Check if single table suffices (only if data_bindings attached)
    bindings = pack.get('data_bindings') or []
    if bindings:
        top_tbl = bindings[0]
        if top_tbl.get('single_table_sufficient'):
            sentences.append(f"数据落点：表 {top_tbl['table']} 单表覆盖 {top_tbl['coverage']} 个核心实体，可直接按列条件过滤取数。")
        else:
            sentences.append(f"数据落点：主候选表为 {top_tbl['table']}（覆盖 {top_tbl['coverage']}），完整取数可能需要跨表关联。")

    return ' '.join(sentences)


def _minimal_yaml_payload(
    query: str,
    subgraphs: Sequence[dict[str, Any]],
    *,
    include_data_bindings: bool,
    selection: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Strip internal IDs into a compact structure for YAML/JSON export while preserving active selection."""
    clean_subs = []
    for sg in subgraphs:
        entry: dict[str, Any] = {
            'rank': sg['rank'],
            'label': sg['label'],
            **({'difference': sg['difference_note']} if sg.get('difference_note') else {}),
            'connectivity': sg['connectivity'],
            'narrative': sg['narrative'],
            'entities': [
                {
                    'name': e['name'],
                    'type': e['kind'],
                    **({'type_label': e['kind_label']} if e['kind_label'] != e['kind'] else {}),
                    **({'identity': e['identity']} if e.get('identity') else {}),
                    'role': e['role'],
                    **({'matched_slot': e['matched_slots']} if e.get('matched_slots') else {}),
                    **({'confidence': e['match_confidence']} if e.get('match_confidence') else {}),
                    **({'description': e['description']} if e.get('description') else {}),
                }
                for e in sg['entities']
            ],
            'relations': [
                {
                    'from': r['source_name'],
                    'relation': r['relation'],
                    **({'relation_label': r['relation_label']} if r['relation_label'] != r['relation'] else {}),
                    'to': r['target_name'],
                }
                for r in sg['relations']
            ],
        }
        if sg.get('hierarchy_expansions'):
            entry['hierarchy_expansions'] = [
                {
                    'from': exp['from_name'],
                    'relation': exp['relation'],
                    'target_type': exp['target_kind'],
                    **({'target_type_label': exp['target_kind_label']} if exp['target_kind_label'] != exp['target_kind'] else {}),
                    'total_count': exp['total_count'],
                    **({'scoped_to_anchors': False} if exp.get('scoped_to_anchors') is False else {}),
                    **(
                        {
                            'samples': [
                                {'name': s['name'], **({'identity': s['identity']} if s.get('identity') else {})}
                                for s in exp.get('samples') or ()
                            ]
                        }
                        if exp.get('samples') else {}
                    ),
                }
                for exp in sg['hierarchy_expansions']
            ]
        gaps = {k: v for k, v in (sg.get('gaps') or {}).items() if v}
        if gaps:
            entry['gaps'] = gaps
        if include_data_bindings and sg.get('data_bindings'):
            entry['data_bindings'] = [
                {
                    'table': tbl['table'],
                    'coverage': tbl['coverage'],
                    'single_table_sufficient': tbl['single_table_sufficient'],
                    'filters': [
                        {
                            'entity': fb['entity'],
                            'values': fb['values'],
                            **({'operator': fb['operator']} if fb.get('operator') else {}),
                            **({'value_sets': fb['value_sets']} if fb.get('value_sets') else {}),
                            **({'label_column': fb['label_column']} if fb.get('label_column') else {}),
                        }
                        for fb in tbl.get('filter_bindings') or ()
                    ],
                    **({'property_columns': tbl['property_columns'][:16]} if tbl.get('property_columns') else {}),
                }
                for tbl in sg['data_bindings'][:4]
            ]
        clean_subs.append(entry)
    return {
        'query': query,
        **({'business_context': dict(selection)} if selection else {}),
        'subgraphs': clean_subs,
    }


def _render_yaml_context(
    query: str,
    subgraphs: Sequence[dict[str, Any]],
    *,
    include_data_bindings: bool,
    selection: dict[str, Any] | None = None,
) -> str:
    payload = _minimal_yaml_payload(
        query, subgraphs, include_data_bindings=include_data_bindings, selection=selection,
    )
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=120).strip()


def _render_markdown_context(
    query: str,
    subgraphs: Sequence[dict[str, Any]],
    *,
    include_data_bindings: bool,
    selection: dict[str, Any] | None = None,
) -> str:
    lines = [f'# 语义子图上下文：{query}']
    if selection:
        scope_str = ', '.join(f'{k}={v}' for k, v in sorted(selection.items()))
        lines.append(f'适用业务范围：`{scope_str}`')
    lines.append('')
    if not subgraphs:
        lines.append('未命中与当前查询匹配的授权图谱实体。')
        return '\n'.join(lines)
    for sg in subgraphs:
        header = f"## 候选子图 {sg['rank']}：{sg['label']}"
        if sg.get('difference_note'):
            header += f"（{sg['difference_note']}）"
        lines.append(header)
        lines.append(sg['narrative'])
        lines.append('')
        lines.append('**核心实体与编码**')
        for e in sg['entities']:
            id_str = _format_identity_inline(e.get('identity') or {})
            role_cn = {'anchor': '锚点', 'bridge': '桥接', 'expansion': '示例'}.get(e['role'], e['role'])
            lines.append(f"- [{role_cn}] **{e['name']}**（`{e['kind']}`" + (f" / {e['kind_label']}" if e['kind_label'] != e['kind'] else '') + (f"，`{id_str}`" if id_str else '') + '）')
        if sg['relations']:
            lines.append('')
            lines.append('**逻辑关系**')
            for r in sg['relations']:
                lbl = f"{r['relation_label']} (`{r['relation']}`)" if r['relation_label'] != r['relation'] else f"`{r['relation']}`"
                lines.append(f"- {r['source_name']} —[{lbl}]→ {r['target_name']}")
        if sg.get('hierarchy_expansions'):
            lines.append('')
            lines.append('**层级/维度展开**')
            for exp in sg['hierarchy_expansions']:
                if exp.get('scoped_to_anchors') is False:
                    lines.append(
                        f"- {exp['from_name']} → **{exp['target_kind_label']}**（全库共 {exp['total_count']} 项，需结合过滤条件在表内分组取数）"
                    )
                else:
                    names = '、'.join(s['name'] for s in (exp.get('samples') or ())[:6])
                    suffix = f'：{names}' if names else ''
                    lines.append(f"- {exp['from_name']} → **{exp['target_kind_label']}**（共 {exp['total_count']} 个{suffix}）")
        if include_data_bindings and sg.get('data_bindings'):
            lines.append('')
            lines.append('**数据落点与过滤条件**')
            for tbl in sg['data_bindings'][:4]:
                tag = '单表可出数' if tbl['single_table_sufficient'] else f"覆盖 {tbl['coverage']}"
                lines.append(f"- `{tbl['table']}`（{tag}）")
                for fb in tbl.get('filter_bindings') or ():
                    if fb.get('operator') == 'or_tuples' and fb.get('value_sets'):
                        cond = ' OR '.join(
                            '(' + ', '.join(f"`{k} = {v!r}`" for k, v in vs.items()) + ')'
                            for vs in fb['value_sets']
                        )
                    else:
                        cond = ', '.join(
                            f"`{k} IN ({', '.join(repr(x) for x in v)})`" if isinstance(v, list) else f"`{k} = {v!r}`"
                            for k, v in fb['values'].items()
                        )
                    lines.append(f"  - {fb['entity']}：{cond}")
                if tbl.get('property_columns'):
                    cols = ', '.join(f"`{c}`" for c in tbl['property_columns'][:10])
                    lines.append(f"  - 可用属性/时间列：{cols}")
        lines.append('')
    return '\n'.join(lines).strip()


def retrieve_semantic_subgraph(
    retriever,
    query: str,
    scopes: Sequence[str] | set[str],
    *,
    business_context: dict[str, Any] | None = None,
    method: str = 'hybrid',
    top_p_seeds: int = 8,
    max_depth: int = 3,
    hub_degree_limit: int | None = None,
    max_nodes: int = 32,
    max_edges: int = 64,
    include_data_bindings: bool = True,
    include_debug: bool = False,
    max_subgraphs: int = 3,
    legacy_domain_compat: bool | None = None,
) -> dict[str, Any]:
    """Extract clean semantic anchors from a short or multi-clause query and return Top-K minimal pruned subgraphs."""
    from auto_data_graph.construction.contexts import normalize_context_selection

    compat_enabled = default_legacy_compat_enabled() if legacy_domain_compat is None else bool(legacy_domain_compat)
    lang_pack = get_language_pack(legacy_domain_compat=compat_enabled)
    hub_degree_limit = _resolve_hub_degree_limit(retriever, hub_degree_limit)

    scope_list = sorted({str(s) for s in scopes})
    selection = normalize_context_selection(business_context)
    cohorts = retriever.authorized_cohorts(scope_list, selection)
    effective_method = method if (retriever.embedder is not None and retriever.vectors is not None) else 'keyword'
    max_hops = max(1, min(3, int(max_depth or 3)))
    candidate_limit = max(4, min(14, int(top_p_seeds or 8)))
    k_subgraphs = max(1, min(5, int(max_subgraphs or 3)))

    empty: dict[str, Any] = {
        'query': query,
        'scopes': scope_list,
        'business_context': selection,
        'include_data_bindings': bool(include_data_bindings),
        'slots': [],
        'nodes': [],
        'edges': [],
        'bridge_nodes': [],
        'connected_components': [],
        'related_tables': [],
        'subgraphs': [],
        'narrative': '当前授权范围内未命中与问句匹配的图谱实体。',
        'markdown_context': _render_markdown_context(
            query, [], include_data_bindings=include_data_bindings, selection=selection,
        ),
        'yaml_context': _render_yaml_context(
            query, [], include_data_bindings=include_data_bindings, selection=selection,
        ),
        'subgraph': {
            'status': 'empty',
            'connectivity': 'none',
            'connected_slots': [],
            'unconnected_slots': [],
            'query_modifiers': [],
            'dropped_phrases': [],
            'unresolved_terms': [],
            'requested_kinds': [],
            'selected_anchors': {},
            'hierarchy_expansions': [],
            'candidate_count': 0,
            'pruned': True,
        },
        'truncated': False,
        'truncation_reasons': [],
    }
    if not query.strip() or not cohorts:
        return empty

    # 1. Domain-agnostic drill-down detection, modifier stripping, and clause-aware anchor extraction.
    known_terms = retriever.index.terms_in_text(query, cohorts, field='all')
    known_norm_set = {normalize_term(t) for t in known_terms if len(normalize_term(t)) >= 2}
    sorted_terms = sorted(
        {(normalize_term(t), t) for t in known_terms if len(normalize_term(t)) >= 2},
        key=lambda pair: (-len(pair[0]), pair[0]),
    )
    permission_cohorts = retriever.authorized_cohorts(scope_list, None)
    kind_hints = _kind_hint_map(
        retriever.index, cohorts, permission_cohorts=permission_cohorts, lang_pack=lang_pack,
    )
    entity_labels, entity_descs, relation_labels, relation_descs = _build_type_vocab(
        retriever.index, cohorts, permission_cohorts=permission_cohorts,
    )
    cleaned_query, query_modifiers, drill_targets = _extract_drill_targets_and_strip_modifiers(
        query, known_terms, kind_hints, lang_pack=lang_pack,
    )

    raw_slots: list[QuerySlot] = []
    hinted_kinds: set[str] = set().union(*drill_targets.values()) if drill_targets else set()
    drill_kinds: set[str] = set(hinted_kinds)
    dropped_phrases: list[str] = []
    unresolved_terms: list[str] = []
    excluded_terms_norms: set[str] = set()
    seen_norm: set[str] = set()

    for clause in _CLAUSE_SPLIT.split(cleaned_query):
        clause = clause.strip()
        if not clause:
            continue
        if normalize_term(clause) not in known_norm_set:
            stripped_clause = clause
            for neg_pat in lang_pack.inline_negation_patterns:
                def _drop_neg_span(match):
                    span = match.group(0).strip()
                    if normalize_term(span) in known_norm_set:
                        return span
                    dropped_phrases.append(span)
                    if span not in query_modifiers:
                        query_modifiers.append(span)
                    inner = lang_pack.negation_strip_re.sub('', span.strip('()（）')).strip()
                    norm_inner = normalize_term(inner)
                    if norm_inner:
                        excluded_terms_norms.add(norm_inner)
                    return ' '
                stripped_clause = neg_pat.sub(_drop_neg_span, stripped_clause)
            clause = ' '.join(stripped_clause.split()).strip()
            if not clause:
                continue
            if normalize_term(clause) not in known_norm_set and any(
                pat.match(clause) for pat in lang_pack.standalone_negation_patterns
            ):
                dropped_phrases.append(clause)
                if clause not in query_modifiers:
                    query_modifiers.append(clause)
                inner = lang_pack.negation_strip_re.sub('', clause.strip('()（）')).strip()
                norm_inner = normalize_term(inner)
                if norm_inner:
                    excluded_terms_norms.add(norm_inner)
                continue
        c_slots, c_kinds, c_ignored = _extract_clause_slots(
            clause,
            sorted_terms=sorted_terms,
            retriever=retriever,
            cohorts=cohorts,
            kind_hints=kind_hints,
            lang_pack=lang_pack,
        )
        hinted_kinds.update(c_kinds)
        dropped_phrases.extend(c_ignored)
        for slot in c_slots:
            if slot.normalized not in seen_norm:
                seen_norm.add(slot.normalized)
                raw_slots.append(slot)

    # Best-effort LLM mention/equivalent enrichment (never blocks when unavailable or unconfigured).
    equivalents_by_slot: dict[str, list[str]] = defaultdict(list)
    if retriever.mention_extractor is not None:
        try:
            parsed = retriever.mention_extractor(query)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            excluded_norms: set[str] = set(excluded_terms_norms)
            for item in (parsed.get('exclusions') or ()):
                norm_item = normalize_term(item)
                if norm_item:
                    excluded_norms.add(norm_item)
                    excluded_terms_norms.add(norm_item)
                    stripped_item = normalize_term(lang_pack.negation_strip_re.sub('', str(item or '')).strip())
                    if stripped_item:
                        excluded_norms.add(stripped_item)
                        excluded_terms_norms.add(stripped_item)
            background_norms: set[str] = set()
            for item in (parsed.get('background') or ()):
                norm_bg = normalize_term(item)
                if norm_bg:
                    background_norms.add(norm_bg)
            drop_norms = excluded_norms | background_norms
            if drop_norms:
                kept_slots: list[QuerySlot] = []
                for slot in raw_slots:
                    if slot.normalized in drop_norms:
                        dropped_phrases.append(slot.surface)
                        seen_norm.discard(slot.normalized)
                    else:
                        kept_slots.append(slot)
                raw_slots = kept_slots
            for entry in parsed.get('equivalents') or ():
                if isinstance(entry, dict) and entry.get('text') and entry.get('names'):
                    equivalents_by_slot[normalize_term(entry['text'])].extend(entry['names'][:3])
            for mention in parsed.get('mentions') or ():
                norm = normalize_term(mention)
                if norm and norm not in drop_norms and norm not in seen_norm and norm not in lang_pack.stopwords:
                    if not any(norm in s or s in norm for s in seen_norm):
                        seen_norm.add(norm)
                        raw_slots.append(QuerySlot(surface=mention, normalized=norm, source='model_mention'))
            for constraint in (parsed.get('constraints') or ()):
                c_text = str(constraint or '').strip()
                if c_text and c_text not in query_modifiers:
                    query_modifiers.append(c_text)

    excluded_node_ids: set[str] = set()
    if excluded_terms_norms:
        ex_hits = retriever.index.exact_names(sorted(excluded_terms_norms), scopes=cohorts, limit_per_term=8, include_codes=True)
        for hits_list in ex_hits.values():
            for h in hits_list:
                excluded_node_ids.add(h['node_id'])

    if not raw_slots:
        norm_full = normalize_term(query)
        if norm_full:
            raw_slots.append(QuerySlot(surface=query.strip(), normalized=norm_full, source='full_query'))

    raw_slots = raw_slots[:16]

    # 2. Retrieve Top-K hybrid candidates per slot via ONE single batched embedding call.
    lex_per_slot: list[list[dict[str, Any]]] = []
    vec_per_slot: list[list[dict[str, Any]]] = []
    all_candidate_ids: set[str] = set()

    vec_queries: list[str] = []
    vec_query_slot_map: list[int] = []
    lex_limit = max(48, candidate_limit * 6)
    for idx, slot in enumerate(raw_slots):
        lex_hits = (
            retriever.index.search_lexical(slot.surface, scopes=cohorts, limit=lex_limit, field='all')
            if effective_method in {'hybrid', 'keyword'} else []
        )
        stem_query: str | None = None
        if (effective_method in {'hybrid', 'keyword'} and len(slot.normalized) >= 3
                and not any(h.get('match_type') == 'exact_name' for h in lex_hits)
                and _CHINESE_RE.search(slot.normalized)):
            # Domain-agnostic abbreviation recall: probe short 2-char lexical anchors from the slot
            # and retain ONLY candidates verified by ordered-subsequence matching (zero false positives).
            probes = [slot.surface[:2]]
            if len(slot.surface) >= 4:
                probes.append(slot.surface[-2:])
            probe_candidates: dict[str, dict[str, Any]] = {}
            for probe in dict.fromkeys(p for p in probes if len(p.strip()) >= 2):
                for ph in retriever.index.search_lexical(probe, scopes=cohorts, limit=min(24, lex_limit), field='name'):
                    probe_candidates.setdefault(ph['node_id'], ph)
            if probe_candidates:
                probe_meta = retriever.index.load_authorized_nodes(probe_candidates.keys(), scopes=cohorts)
                for nid, ph in probe_candidates.items():
                    meta = probe_meta.get(nid)
                    if not meta:
                        continue
                    names = [
                        normalize_term(v)
                        for v in (
                            meta.get('display_name'),
                            meta.get('chinese_name'),
                            meta.get('english_name'),
                            *(meta.get('aliases') or ()),
                        )
                        if v
                    ]
                    if any(_ordered_subsequence_match(slot.normalized, cand_n) for cand_n in names if cand_n):
                        lex_hits.append({**ph, 'match_type': 'subsequence'})
            if lang_pack.legacy_domain_compat and slot.surface[-1] in lang_pack.admin_suffix_chars:
                stem_query = slot.surface[:-1]
                lex_hits.extend(retriever.index.search_lexical(stem_query, scopes=cohorts, limit=lex_limit, field='all'))
        for eq in equivalents_by_slot.get(slot.normalized, ()):
            lex_hits.extend(retriever.index.search_lexical(eq, scopes=cohorts, limit=12, field='all'))
        dedup_lex: dict[str, dict[str, Any]] = {}
        for h in lex_hits:
            nid = h['node_id']
            if nid not in dedup_lex or float(h.get('score') or 0.0) > float(dedup_lex[nid].get('score') or 0.0):
                dedup_lex[nid] = h
        lex_list = list(dedup_lex.values())
        lex_per_slot.append(lex_list)
        all_candidate_ids.update(dedup_lex)
        vec_per_slot.append([])
        if effective_method in {'hybrid', 'vector'}:
            vec_queries.append(slot.surface)
            vec_query_slot_map.append(idx)
            if stem_query:
                vec_queries.append(stem_query)
                vec_query_slot_map.append(idx)
            for eq in equivalents_by_slot.get(slot.normalized, ())[:2]:
                vec_queries.append(eq)
                vec_query_slot_map.append(idx)

    if vec_queries and retriever.embedder is not None and retriever.vectors is not None:
        try:
            q_vectors = (
                retriever.embedder.embed_queries(vec_queries)
                if hasattr(retriever.embedder, 'embed_queries')
                else retriever.embedder.embed(vec_queries)
            )
        except Exception:
            if method == 'vector':
                raise
            q_vectors = None
        if q_vectors is not None and not (retriever.vector_dim > 0 and q_vectors.ndim == 2 and q_vectors.shape[1] != retriever.vector_dim):
            per_slot_vec: list[dict[str, dict[str, Any]]] = [{} for _ in raw_slots]
            for field in ('name', 'all'):
                batches = retriever.vectors.search_batch(q_vectors, scopes=cohorts, top_k=max(12, candidate_limit), field=field)
                for q_idx, hits in enumerate(batches):
                    s_idx = vec_query_slot_map[q_idx]
                    bucket = per_slot_vec[s_idx]
                    for hit in hits:
                        nid = hit['node_id']
                        if nid not in bucket or hit['score'] > bucket[nid]['score']:
                            bucket[nid] = hit
            for s_idx, bucket in enumerate(per_slot_vec):
                ranked_vec = sorted(bucket.values(), key=lambda x: (-x['score'], x['node_id']))[:max(12, candidate_limit)]
                vec_per_slot[s_idx] = ranked_vec
                all_candidate_ids.update(h['node_id'] for h in ranked_vec)

    node_meta = retriever.index.load_authorized_nodes(all_candidate_ids, scopes=cohorts) if all_candidate_ids else {}

    # Score all slots first, then apply strict noise gating for pure-vector residual chunks.
    prelim_slots: list[tuple[QuerySlot, list[dict[str, Any]]]] = []
    for slot, lex_hits, vec_hits in zip(raw_slots, lex_per_slot, vec_per_slot):
        candidates = _score_slot_candidates(
            slot, lex_hits, vec_hits, node_meta, candidate_limit, lang_pack=lang_pack,
        )
        prelim_slots.append((slot, candidates))

    has_strong_lexical_slot = any(
        cands and (cands[0]['lex_rank'] is not None or slot.source in {'exact_term', 'compound_term'})
        for slot, cands in prelim_slots
    )
    vec_floor = _RESIDUAL_VECTOR_THRESHOLD_MULTI if has_strong_lexical_slot else _RESIDUAL_VECTOR_THRESHOLD_SOLE

    active_slots: list[dict[str, Any]] = []
    for slot, candidates in prelim_slots:
        if not candidates:
            dropped_phrases.append(slot.surface)
            if len(slot.normalized) >= 2 and slot.normalized not in lang_pack.stopwords:
                unresolved_terms.append(slot.surface)
            continue
        best = candidates[0]
        if (slot.source in {'residual_chunk', 'full_query'}
                and best['lex_rank'] is None
                and (best['vec_score'] is None or best['vec_score'] < vec_floor)):
            dropped_phrases.append(slot.surface)
            if len(slot.normalized) >= 2 and slot.normalized not in lang_pack.stopwords:
                unresolved_terms.append(slot.surface)
            continue
        active_slots.append({
            'surface': slot.surface,
            'normalized': slot.normalized,
            'role_hint': slot.role_hint,
            'source': slot.source,
            'candidates': candidates,
        })

    unresolved_terms = list(dict.fromkeys(unresolved_terms))
    dropped_phrases = list(dict.fromkeys(dropped_phrases))

    if not active_slots:
        empty['subgraph'].update(
            query_modifiers=query_modifiers,
            dropped_phrases=dropped_phrases,
            unresolved_terms=unresolved_terms,
            requested_kinds=sorted(hinted_kinds),
        )
        return empty

    # 3. Hub-safe multi-anchor bridge discovery & Top-K Steiner candidate generation.
    # Plan tuple: (score, chosen_by_slot, selected_edge_ids, raw_mids, raw_bridges, active_contexts)
    ranked_plans: list[tuple[tuple, dict[int, str], set[str], set[str], list[tuple], list[dict[str, Any]]]] = []
    edge_by_id: dict[str, dict[str, Any]] = {}

    if len(active_slots) == 1:
        cands = active_slots[0]['candidates']
        seen_kinds: set[str] = set()
        seen_names: set[str] = set()
        seen_node_ids: set[str] = set()
        best_rel = cands[0]['relevance']
        for cand in cands:
            if len(ranked_plans) >= k_subgraphs:
                break
            ck = cand['clean_kind']
            cname = str(cand.get('display_name') or cand['node_id'])
            if ranked_plans:
                is_caliber_alt = (
                    cand['node_id'] not in seen_node_ids
                    and (cname not in seen_names or cand['exact_name'])
                    and (cand['exact_name'] or cand['name_contains'])
                    and cand['relevance'] >= best_rel - 0.08
                )
                if (ck in seen_kinds and not is_caliber_alt) or cand['relevance'] < best_rel - 0.16:
                    continue
            seen_kinds.add(ck)
            seen_names.add(cname)
            seen_node_ids.add(cand['node_id'])
            chosen_map = {0: cand['node_id']}
            rep_budget = min(max_edges, 10)
            node_budget = min(max_nodes, 10)
            anchor_obs = (node_meta.get(cand['node_id']) or {}).get('observations') or ()
            anchor_ctx = _narrow_contexts(
                [{'status': 'global', 'dimensions': {}, 'value_types': {}}],
                _obs_context_slices(anchor_obs),
            ) or [{'status': 'global', 'dimensions': {}, 'value_types': {}}]
            anchor_cohorts = _cohorts_compatible_with_contexts(retriever, cohorts, anchor_ctx)
            one_hop = retriever.index.one_hop_neighbors([cand['node_id']], scopes=anchor_cohorts, max_per_node=96).get(cand['node_id'], [])
            seen_rel_tbl: dict[tuple[str, str], int] = defaultdict(int)
            kept_edges: set[str] = set()
            kept_neighbors: set[str] = {cand['node_id']}
            for edge in one_hop:
                if len(kept_edges) >= rep_budget or len(kept_neighbors) >= node_budget:
                    break
                ec = _edge_context_slices(retriever, edge)
                if ec and not _narrow_contexts(anchor_ctx, ec):
                    continue
                rel = clean_type_name(edge['relation'])
                tbl = edge['source_tables'][0] if edge['source_tables'] else ''
                if seen_rel_tbl[rel, tbl] >= 1:
                    continue
                seen_rel_tbl[rel, tbl] += 1
                edge_by_id[edge['id']] = edge
                kept_edges.add(edge['id'])
                kept_neighbors.add(edge['neighbor'])
            sc = (1, 1, int(cand['exact_name'] or cand['name_contains']), round(cand['relevance'], 3), -len(kept_edges), 0, 0)
            ranked_plans.append((sc, chosen_map, kept_edges, set(), [], anchor_ctx))
    else:
        slot_cand_ids: list[set[str]] = [{c['node_id'] for c in s['candidates']} for s in active_slots]
        cand_info: dict[tuple[int, str], dict[str, Any]] = {
            (si, c['node_id']): c for si, s in enumerate(active_slots) for c in s['candidates']
        }
        best_rel_by_slot = [s['candidates'][0]['relevance'] for s in active_slots]
        all_seed_ids = set().union(*slot_cand_ids)

        pair_bridges: dict[tuple[str, str], list[tuple[int, int, tuple[str, ...], tuple[str, ...], frozenset[str]]]] = defaultdict(list)

        def add_bridge(u: str, v: str, hops: int, mid: tuple[str, ...], eids: tuple[str, ...], shared_tbls: int, all_tbls: frozenset[str]):
            if u == v:
                return
            key = (u, v) if u < v else (v, u)
            bucket = pair_bridges[key]
            sig = (hops, mid, eids)
            if any((b[0], b[2], b[3]) == sig for b in bucket):
                return
            bucket.append((hops, shared_tbls, mid, eids, all_tbls))
            bucket.sort(key=lambda b: (b[0], -b[1], b[2], b[3]))
            if len(bucket) > 3:
                del bucket[3:]

        # Step 3a: 1-hop direct edges among ALL anchor candidates (safe for any hub degree!).
        direct_edges = retriever.index.edges_between(all_seed_ids, scopes=cohorts, max_edges=512)
        for edge in direct_edges:
            edge_by_id[edge['id']] = edge
            u, v = edge['source'], edge['target']
            tbls = frozenset(edge['source_tables'])
            add_bridge(u, v, 1, (), (edge['id'],), len(tbls), tbls)

        # Step 3b: 2-hop common bridges via index-fast 1-hop neighborhoods of non-hub anchor candidates.
        low_degree_seeds = [
            nid for nid in sorted(all_seed_ids)
            if int((node_meta.get(nid) or {}).get('degree') or 0) <= hub_degree_limit
        ]
        hub_seeds = sorted(all_seed_ids - set(low_degree_seeds))
        adj_low = retriever.index.one_hop_neighbors(low_degree_seeds, scopes=cohorts, max_per_node=200) if (max_hops >= 2 and low_degree_seeds) else {}
        by_middle: dict[str, list[tuple[int, str, dict[str, Any]]]] = defaultdict(list)
        for si, cids in enumerate(slot_cand_ids):
            for u in cids:
                for edge in adj_low.get(u, ()):
                    if excluded_node_ids and edge['neighbor'] in excluded_node_ids:
                        continue
                    edge_by_id.setdefault(edge['id'], edge)
                    by_middle[edge['neighbor']].append((si, u, edge))

        # Also bridge 2-hop paths between non-hub seeds and hub seeds via low_frontier -> hub_seeds
        # without ever expanding a hub's full neighborhood.
        if max_hops >= 2 and hub_seeds and by_middle:
            hub_seed_set = set(hub_seeds)
            low_frontier_nodes = [nid for nid in sorted(by_middle) if nid not in all_seed_ids][:512]
            if low_frontier_nodes:
                hub_mid_edges = retriever.index.edges_between(
                    set(low_frontier_nodes) | hub_seed_set, scopes=cohorts, max_edges=512
                )
                hub_slots_by_id: dict[str, list[int]] = defaultdict(list)
                for si, cids in enumerate(slot_cand_ids):
                    for h in cids & hub_seed_set:
                        hub_slots_by_id[h].append(si)
                for edge in hub_mid_edges:
                    u, v = edge['source'], edge['target']
                    if u in hub_seed_set and v in by_middle:
                        h_id, mid_id = u, v
                    elif v in hub_seed_set and u in by_middle:
                        h_id, mid_id = v, u
                    else:
                        continue
                    edge_by_id.setdefault(edge['id'], edge)
                    for si in hub_slots_by_id[h_id]:
                        by_middle[mid_id].append((si, h_id, edge))

        for mid_node, arrivals in by_middle.items():
            slots_present = {si for si, _, _ in arrivals}
            if len(slots_present) < 2:
                continue
            by_slot_seed: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
            for si, u, edge in arrivals:
                if len(by_slot_seed[si, u]) < 2:
                    by_slot_seed[si, u].append(edge)
            slot_keys = sorted(slots_present)
            for s1, s2 in combinations(slot_keys, 2):
                left_seeds = [(u, es) for (si, u), es in by_slot_seed.items() if si == s1]
                right_seeds = [(v, es) for (si, v), es in by_slot_seed.items() if si == s2]
                for u, e1s in left_seeds:
                    for v, e2s in right_seeds:
                        if u == v:
                            continue
                        key = (u, v) if u < v else (v, u)
                        if pair_bridges.get(key) and pair_bridges[key][0][0] == 1:
                            continue
                        for e1 in e1s:
                            t1 = frozenset(e1['source_tables'])
                            for e2 in e2s:
                                if not _edges_context_compatible(retriever, (e1, e2)):
                                    continue
                                t2 = frozenset(e2['source_tables'])
                                shared = len(t1 & t2)
                                add_bridge(u, v, 2, (mid_node,), tuple(sorted((e1['id'], e2['id']))), shared, t1 | t2)

        # Step 3c: Optional 3-hop bridges ONLY for slot pairs without 1-hop or 2-hop bridges.
        if max_hops >= 3 and len(active_slots) >= 2:
            connected_slot_pairs: set[tuple[int, int]] = set()
            for (u, v), b_list in pair_bridges.items():
                if not b_list:
                    continue
                for s1, s2 in combinations(range(len(active_slots)), 2):
                    if (u in slot_cand_ids[s1] and v in slot_cand_ids[s2]) or (v in slot_cand_ids[s1] and u in slot_cand_ids[s2]):
                        connected_slot_pairs.add((s1, s2))
            missing_pairs = [pair for pair in combinations(range(len(active_slots)), 2) if pair not in connected_slot_pairs]
            if missing_pairs:
                needed_slots = {si for pair in missing_pairs for si in pair}
                frontier_by_slot: dict[int, dict[str, tuple[str, dict[str, Any]]]] = defaultdict(dict)
                all_frontier_ids: set[str] = set()
                for si in needed_slots:
                    for u in sorted(slot_cand_ids[si]):
                        for edge in adj_low.get(u, ())[:40]:
                            w = edge['neighbor']
                            if w not in all_seed_ids and w not in frontier_by_slot[si] and len(frontier_by_slot[si]) < 48:
                                frontier_by_slot[si][w] = (u, edge)
                                all_frontier_ids.add(w)
                if all_frontier_ids:
                    mid_edges = retriever.index.edges_between(all_frontier_ids, scopes=cohorts, max_edges=256)
                    for edge in mid_edges:
                        edge_by_id[edge['id']] = edge
                        w1, w2 = edge['source'], edge['target']
                        t_mid = frozenset(edge['source_tables'])
                        for s1, s2 in missing_pairs:
                            for left_w, right_w in ((w1, w2), (w2, w1)):
                                if left_w in frontier_by_slot[s1] and right_w in frontier_by_slot[s2]:
                                    u, e1 = frontier_by_slot[s1][left_w]
                                    v, e2 = frontier_by_slot[s2][right_w]
                                    if not _edges_context_compatible(retriever, (e1, edge, e2)):
                                        continue
                                    t1, t2 = frozenset(e1['source_tables']), frozenset(e2['source_tables'])
                                    shared = len(t1 & t_mid & t2) or len((t1 & t_mid) | (t_mid & t2))
                                    add_bridge(
                                        u, v, 3,
                                        tuple(sorted((left_w, right_w))),
                                        tuple(sorted((e1['id'], edge['id'], e2['id']))),
                                        shared,
                                        t1 | t_mid | t2,
                                    )

        node_ctx_cache: dict[str, list[dict[str, Any]]] = {
            nid: _obs_context_slices(meta.get('observations') or ())
            for nid, meta in node_meta.items()
        }
        edge_ctx_cache: dict[str, list[dict[str, Any]]] = {
            eid: _edge_context_slices(retriever, eobj)
            for eid, eobj in edge_by_id.items()
        }

        def best_bridge_between(u: str, v: str, *, slot_u: int, slot_v: int):
            if u == v:
                cu, cv = cand_info.get((slot_u, u)), cand_info.get((slot_v, v))
                if (cu and cv and (cu['exact_name'] or cu['name_contains'])
                        and (cv['exact_name'] or cv['name_contains'])):
                    return [(0, 1, (), (), frozenset())]
                return []
            key = (u, v) if u < v else (v, u)
            return pair_bridges.get(key) or []

        def build_steiner(root_slot: int, root_id: str, *, pinned: dict[int, str] | None = None):
            chosen: dict[int, str] = {root_slot: root_id}
            used_edges: set[str] = set()
            used_mids: set[str] = set()
            used_tables: list[frozenset[str]] = []
            used_bridges: list[tuple[int, int, str, str, tuple[str, ...], tuple[str, ...]]] = []
            tree_contexts: list[dict[str, Any]] = _narrow_contexts(
                [{'status': 'global', 'dimensions': {}, 'value_types': {}}],
                node_ctx_cache.get(root_id, ()),
            ) or [{'status': 'global', 'dimensions': {}, 'value_types': {}}]

            remaining = [si for si in range(len(active_slots)) if si != root_slot]
            while remaining:
                best_attach = None
                best_attach_key = None
                tree_anchors = list(chosen.items())
                for si in remaining:
                    chosen_ids = set(chosen.values())
                    cands_for_slot = (
                        [cand_info[si, pinned[si]]]
                        if (pinned and si in pinned and (si, pinned[si]) in cand_info)
                        else active_slots[si]['candidates']
                    )
                    best_slot_rel = best_rel_by_slot[si]
                    top_slot_cand = active_slots[si]['candidates'][0]
                    for cand in cands_for_slot:
                        cid = cand['node_id']
                        if cid in chosen_ids and not (cand['exact_name'] or cand['name_contains']):
                            continue
                        # Never swap an exact/high-confidence slot entity for a weak approximate distractor just to force connectivity!
                        if cand is not top_slot_cand and best_slot_rel >= 0.95 and (
                            cand['match_confidence'] == 'approximate'
                            or cand['relevance'] < best_slot_rel - 0.22
                        ):
                            continue
                        cand_contexts = _narrow_contexts(tree_contexts, node_ctx_cache.get(cid, ()))
                        if not cand_contexts:
                            continue
                        is_top_tier = int(cand['relevance'] >= best_slot_rel - 0.14)
                        for existing_slot, existing_id in tree_anchors:
                            bridges = best_bridge_between(existing_id, cid, slot_u=existing_slot, slot_v=si)
                            for br in bridges:
                                hops, shared_tbls, mids, eids, tbls = br
                                next_ctx = cand_contexts
                                for eid in eids:
                                    ec = edge_ctx_cache.get(eid)
                                    if ec:
                                        next_ctx = _narrow_contexts(next_ctx, ec)
                                        if not next_ctx:
                                            break
                                if not next_ctx:
                                    continue
                                reuses_mid = int(bool(used_mids and set(mids) & used_mids))
                                reuses_table = int(any(tbls & prev for prev in used_tables)) if used_tables else 0
                                new_edge_cost = len(set(eids) - used_edges)
                                # Anchor semantic tier comes before minor topology tiebreakers.
                                attach_key = (
                                    is_top_tier,
                                    -hops,
                                    reuses_mid,
                                    round(cand['relevance'], 2),
                                    -new_edge_cost,
                                    int(shared_tbls > 0),
                                    reuses_table,
                                )
                                if best_attach_key is None or attach_key > best_attach_key:
                                    best_attach_key = attach_key
                                    best_attach = (si, cid, existing_slot, existing_id, mids, eids, tbls, next_ctx)
                if best_attach is None:
                    break
                si, cid, ex_slot, ex_id, mids, eids, tbls, tree_contexts = best_attach
                chosen[si] = cid
                used_edges.update(eids)
                used_mids.update(mids)
                if tbls:
                    used_tables.append(tbls)
                used_bridges.append((ex_slot, si, ex_id, cid, mids, eids))
                remaining.remove(si)

            covered = len(chosen)
            table_hits = 0
            if len(used_tables) >= 2:
                all_tbl_counts: dict[str, int] = defaultdict(int)
                for ts in used_tables:
                    for t in ts:
                        all_tbl_counts[t] += 1
                table_hits = max(all_tbl_counts.values(), default=0)
            strong_anchors = sum(
                1 for si, nid in chosen.items()
                if cand_info[si, nid]['relevance'] >= best_rel_by_slot[si] - 0.14
            )
            exact_hits = sum(
                1 for si, nid in chosen.items()
                if cand_info[si, nid]['exact_name'] or cand_info[si, nid]['name_contains']
            )
            rel_sum = sum(cand_info[si, nid]['relevance'] for si, nid in chosen.items())
            score = (
                covered,
                strong_anchors,
                exact_hits,
                round(rel_sum, 2),
                -len(used_edges),
                table_hits,
                -len(used_mids - set(chosen.values())),
            )
            return score, chosen, used_edges, used_mids, used_bridges, tree_contexts

        all_plans: list[tuple[tuple, dict[int, str], set[str], set[str], list[tuple], list[dict[str, Any]]]] = []
        for si, s in enumerate(active_slots):
            slot_best_rel = best_rel_by_slot[si]
            for ci, cand in enumerate(s['candidates'][:4]):
                if ci > 0 and slot_best_rel >= 0.95 and (
                    cand['match_confidence'] == 'approximate'
                    or cand['relevance'] < slot_best_rel - 0.22
                ):
                    continue
                all_plans.append(build_steiner(si, cand['node_id']))

        # Explore genuinely distinct dimension-axis or same-kind caliber alternatives for ambiguous slots.
        if all_plans and k_subgraphs > 1:
            all_plans.sort(key=lambda item: item[0], reverse=True)
            top_chosen = all_plans[0][1]
            for si, s in enumerate(active_slots):
                if si not in top_chosen:
                    continue
                top_cand = cand_info[si, top_chosen[si]]
                chosen_kind = top_cand['clean_kind']
                seen_alt_kinds = {chosen_kind}
                seen_alt_names = {str(top_cand.get('display_name') or top_cand['node_id'])}
                seen_alt_ids = {top_cand['node_id']}
                for cand in s['candidates']:
                    cname = str(cand.get('display_name') or cand['node_id'])
                    is_caliber_alt = (
                        cand['node_id'] not in seen_alt_ids
                        and (cname not in seen_alt_names or cand['exact_name'])
                        and (cand['exact_name'] or cand['name_contains'])
                        and cand['relevance'] >= best_rel_by_slot[si] - 0.08
                    )
                    if cand['clean_kind'] in seen_alt_kinds and not is_caliber_alt:
                        continue
                    if cand['relevance'] < best_rel_by_slot[si] - 0.18:
                        continue
                    seen_alt_kinds.add(cand['clean_kind'])
                    seen_alt_names.add(cname)
                    seen_alt_ids.add(cand['node_id'])
                    all_plans.append(build_steiner(si, cand['node_id'], pinned={si: cand['node_id']}))

        all_plans.sort(key=lambda item: item[0], reverse=True)
        # Keep candidate #1 plus up to (k_subgraphs - 1) genuinely distinct alternatives.
        if all_plans:
            best_sc = all_plans[0][0]
            best_edge_count = len(all_plans[0][2])
            seen_sigs: set[tuple] = set()
            for plan in all_plans:
                sc, chosen_map, u_edges, u_mids, u_bridges, _u_ctx = plan
                if ranked_plans:
                    # Only emit genuinely competitive alternatives: same coverage & strong-anchor count,
                    # tight relevance margin, and no bloated extra-hop detours.
                    if (sc[0] < best_sc[0] or sc[1] < best_sc[1]
                            or sc[3] < best_sc[3] - 0.15 or len(u_edges) > best_edge_count + 1):
                        continue
                sig = tuple(sorted((si, nid) for si, nid in chosen_map.items()))
                if sig in seen_sigs:
                    continue
                seen_sigs.add(sig)
                ranked_plans.append(plan)
                if len(ranked_plans) >= k_subgraphs:
                    break

    # 4. Hydrate each kept candidate plan into a clean, minimal deliverable subgraph!
    hydrated_candidates: list[dict[str, Any]] = []
    primary_raw_bundle: dict[str, Any] | None = None
    primary_truncation_reasons: set[str] = set()

    for plan_rank, (plan_score, plan_chosen_raw, plan_edges_raw, plan_mids_raw, plan_bridges_raw, plan_contexts_raw) in enumerate(ranked_plans, 1):
        plan_truncation_reasons: set[str] = set()
        chosen_by_slot = dict(plan_chosen_raw)
        selected_edge_ids = set(plan_edges_raw)
        chosen_node_set = set(chosen_by_slot.values())
        bridge_node_ids = set(plan_mids_raw) - chosen_node_set
        bridge_records: list[dict[str, Any]] = []
        plan_ctx: list[dict[str, Any]] = list(plan_contexts_raw) if plan_contexts_raw else [
            {'status': 'global', 'dimensions': {}, 'value_types': {}}
        ]
        plan_cohorts = _cohorts_compatible_with_contexts(retriever, cohorts, plan_ctx)

        # Tighten direct 1-hop closure between chosen anchors ONLY when mutually context-compatible.
        if len(chosen_node_set) >= 2 and len(selected_edge_ids) < max_edges:
            closure = retriever.index.edges_between(chosen_node_set, scopes=plan_cohorts, max_edges=max(0, max_edges - len(selected_edge_ids)))
            for eid in sorted(selected_edge_ids):
                existing_edge = edge_by_id.get(eid) or next((ce for ce in closure if ce['id'] == eid), None)
                if existing_edge:
                    narrowed = _narrow_contexts(plan_ctx, _edge_context_slices(retriever, existing_edge))
                    if narrowed:
                        plan_ctx = narrowed
            plan_cohorts = _cohorts_compatible_with_contexts(retriever, cohorts, plan_ctx)
            seen_pair_rel: set[tuple[str, str, str]] = set()
            for edge in closure:
                if edge['id'] in selected_edge_ids:
                    pair = tuple(sorted((edge['source'], edge['target'])))
                    seen_pair_rel.add((pair[0], pair[1], clean_type_name(edge['relation'])))
                    continue
                if excluded_node_ids and (edge['source'] in excluded_node_ids or edge['target'] in excluded_node_ids):
                    continue
                ec = _edge_context_slices(retriever, edge)
                trial_ctx = _narrow_contexts(plan_ctx, ec) if ec else plan_ctx
                if not trial_ctx:
                    continue
                # Optional closure edges must not drop active sibling contexts from plan_ctx.
                if len(trial_ctx) < len(plan_ctx):
                    continue
                pair = tuple(sorted((edge['source'], edge['target'])))
                key = (pair[0], pair[1], clean_type_name(edge['relation']))
                if key not in seen_pair_rel and len(selected_edge_ids) < max_edges:
                    seen_pair_rel.add(key)
                    selected_edge_ids.add(edge['id'])
            plan_cohorts = _cohorts_compatible_with_contexts(retriever, cohorts, plan_ctx)

        for ex_slot, si, ex_id, cid, mids, eids in plan_bridges_raw:
            bridge_records.append({
                'slots': [active_slots[ex_slot]['surface'], active_slots[si]['surface']],
                'endpoints': [ex_id, cid],
                'via_nodes': list(mids),
                'edge_ids': list(eids),
            })

        # Fill any truly unconnected slots with their single best candidate (explicit partial connectivity).
        unconnected_fallback_ids: set[str] = set()
        for si, s in enumerate(active_slots):
            if si not in chosen_by_slot:
                cands = s['candidates']
                top_c = cands[0]
                best_cand = next(
                    (
                        c for c in cands
                        if c['degree'] > 0
                        and c['relevance'] >= top_c['relevance'] - 0.10
                        and not (top_c['match_confidence'] == 'exact' and c['match_confidence'] == 'approximate')
                    ),
                    top_c,
                )
                chosen_by_slot[si] = best_cand['node_id']
                unconnected_fallback_ids.add(best_cand['node_id'])

        connected_node_ids = (set(chosen_by_slot.values()) - unconnected_fallback_ids) | bridge_node_ids
        hydrated_edges = retriever.index.load_authorized_edges(selected_edge_ids, scopes=plan_cohorts) if selected_edge_ids else []
        for edge in hydrated_edges:
            connected_node_ids.add(edge['source'])
            connected_node_ids.add(edge['target'])
        all_hydrated_ids = connected_node_ids | unconnected_fallback_ids
        hydrated_nodes = retriever.index.load_authorized_nodes(all_hydrated_ids, scopes=plan_cohorts) if all_hydrated_ids else {}
        missing_unconnected = unconnected_fallback_ids - set(hydrated_nodes)
        if missing_unconnected:
            hydrated_nodes.update(retriever.index.load_authorized_nodes(missing_unconnected, scopes=cohorts))

        # Grouped hierarchy / drill-down expansions ONLY for explicit drill targets!
        existing_kinds = {n['kind'] for n in hydrated_nodes.values()}
        hierarchy_expansions: list[dict[str, Any]] = []
        expansion_kinds = sorted(drill_kinds)
        seed_anchor_ids = [
            nid for nid in sorted(set(chosen_by_slot.values()))
            if nid in hydrated_nodes and int((hydrated_nodes[nid]).get('degree') or 0) <= hub_degree_limit
        ]
        if expansion_kinds and hydrated_nodes and hasattr(retriever.index, 'expand_kind_from_anchors'):
            non_hub_anchors = [
                nid for nid in sorted(hydrated_nodes)
                if int((hydrated_nodes[nid]).get('degree') or 0) <= hub_degree_limit
            ]
            raw_exps = retriever.index.expand_kind_from_anchors(
                seed_anchor_ids or non_hub_anchors or list(hydrated_nodes.keys()),
                expansion_kinds,
                scopes=plan_cohorts,
                sample_limit=6,
            )
            covered_exp_kinds = {exp['target_kind'] for exp in raw_exps}
            rem_exp_kinds = [tk for tk in expansion_kinds if tk not in covered_exp_kinds]
            if rem_exp_kinds:
                fallback_pool = non_hub_anchors if (seed_anchor_ids and len(seed_anchor_ids) < len(non_hub_anchors)) else list(hydrated_nodes.keys())
                raw_exps.extend(retriever.index.expand_kind_from_anchors(
                    fallback_pool,
                    rem_exp_kinds,
                    scopes=plan_cohorts,
                    sample_limit=6,
                ))
                covered_exp_kinds = {exp['target_kind'] for exp in raw_exps}
                rem_exp_kinds = [tk for tk in expansion_kinds if tk not in covered_exp_kinds]
                if rem_exp_kinds and fallback_pool != list(hydrated_nodes.keys()):
                    raw_exps.extend(retriever.index.expand_kind_from_anchors(
                        list(hydrated_nodes.keys()),
                        rem_exp_kinds,
                        scopes=plan_cohorts,
                        sample_limit=6,
                    ))

            # When relation_role is undeclared ('auto'), downgrade slicing descriptions using LanguagePack.
            adjusted_exps: list[tuple[int, dict[str, Any]]] = []
            for exp in raw_exps:
                tier = int(exp.get('hierarchy_tier') or (2 if exp.get('is_hierarchy') else 0))
                rel_role = str(exp.get('relation_role') or 'auto')
                if tier == 1 and rel_role == 'auto':
                    rdesc = relation_descs.get(exp['relation'], '')
                    if lang_pack.is_slice_description(rdesc) and not lang_pack.is_containment_description(rdesc):
                        tier = 0
                adjusted_exps.append((tier, exp))
            adjusted_exps.sort(key=lambda pair: (-pair[0], -int(pair[1]['total_count']), pair[1]['from_entity'], pair[1]['target_kind']))

            winning_axis: dict[str, tuple[int, str]] = {}
            seen_anchor_tk: set[tuple[str, str]] = set()
            chosen_anchor_set = set(chosen_by_slot.values())
            for tier, exp in adjusted_exps:
                tkind = exp['target_kind']
                clean_tk = clean_type_name(tkind)
                from_node = hydrated_nodes.get(exp['from_entity']) or {}
                from_kind = clean_type_name(from_node.get('kind'))
                if clean_tk not in winning_axis:
                    winning_axis[clean_tk] = (tier, from_kind)
                elif (tier, from_kind) != winning_axis[clean_tk]:
                    continue
                if (exp['from_entity'], clean_tk) in seen_anchor_tk:
                    continue
                seen_anchor_tk.add((exp['from_entity'], clean_tk))
                clean_rel = clean_type_name(exp['relation'])
                # When expanding off an unscoped global fact/metric dimension axis while other filter anchors exist,
                # suppress unfiltered global instance samples (e.g. foreign offices under a regional query) to prevent pollution!
                has_other_filters = bool(chosen_anchor_set - {exp['from_entity']})
                unscoped_global_axis = (tier == 0 and has_other_filters and int(exp['total_count']) > 8)
                filtered_samples = [
                    s for s in (exp.get('samples') or ())
                    if not (excluded_node_ids and (s.get('id') in excluded_node_ids or s.get('node_id') in excluded_node_ids))
                ]
                hierarchy_expansions.append({
                    'from_entity': exp['from_entity'],
                    'from_name': from_node.get('display_name') or exp['from_entity'],
                    'from_kind': from_kind,
                    'relation': clean_rel,
                    'relation_label': relation_labels.get(exp['relation'], relation_labels.get(clean_rel, clean_rel)),
                    'target_kind': clean_tk,
                    'target_kind_label': entity_labels.get(tkind, entity_labels.get(clean_tk, clean_tk)),
                    'total_count': exp['total_count'],
                    'scoped_to_anchors': not unscoped_global_axis,
                    'samples': [] if unscoped_global_axis else filtered_samples,
                })

        # Attach at most 1 representative node ONLY for small-cardinality explicit drill kinds (e.g. '什么产品')
        # that are not already covered by a scoped hierarchy expansion or a large global dimension table.
        exp_by_clean_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for exp in hierarchy_expansions:
            exp_by_clean_kind[exp['target_kind']].append(exp)
        small_drill_kinds = [
            tk for tk in sorted(drill_kinds - existing_kinds)
            if not exp_by_clean_kind.get(clean_type_name(tk))
            or (
                all(e.get('scoped_to_anchors', True) and int(e['total_count']) <= 8 for e in exp_by_clean_kind[clean_type_name(tk)])
                and clean_type_name(tk) not in {clean_type_name(k) for k in existing_kinds}
                and len(exp_by_clean_kind[clean_type_name(tk)][0].get('samples') or ()) <= 2
            )
        ]
        if small_drill_kinds and hydrated_nodes and len(hydrated_nodes) < max_nodes and len(hydrated_edges) < max_edges:
            samples = retriever.index.sample_neighbors_by_kind(
                seed_anchor_ids or list(hydrated_nodes.keys()),
                small_drill_kinds,
                scopes=plan_cohorts,
                limit_per_kind=1,
            )
            if not samples and seed_anchor_ids and len(seed_anchor_ids) < len(hydrated_nodes):
                samples = retriever.index.sample_neighbors_by_kind(
                    list(hydrated_nodes.keys()),
                    small_drill_kinds,
                    scopes=plan_cohorts,
                    limit_per_kind=1,
                )
            extra_eids = []
            extra_nids: set[str] = set()
            for sample in samples:
                if len(hydrated_edges) + len(extra_eids) >= max_edges:
                    break
                if excluded_node_ids and sample.get('target_node_id') in excluded_node_ids:
                    continue
                if sample['id'] in selected_edge_ids:
                    continue
                new_nids = {sample['source'], sample['target']} - set(hydrated_nodes) - extra_nids
                if len(hydrated_nodes) + len(extra_nids) + len(new_nids) > max_nodes:
                    continue
                extra_eids.append(sample['id'])
                extra_nids.update(new_nids)
            if extra_eids:
                selected_edge_ids.update(extra_eids)
                hydrated_edges = retriever.index.load_authorized_edges(selected_edge_ids, scopes=plan_cohorts)
                if extra_nids:
                    hydrated_nodes.update(retriever.index.load_authorized_nodes(extra_nids, scopes=plan_cohorts))

        if len(hydrated_edges) > max_edges:
            hydrated_edges.sort(key=lambda e: (0 if e['id'] in plan_edges_raw else 1, e['id']))
            hydrated_edges = hydrated_edges[:max_edges]
            plan_truncation_reasons.add('max_edges_reached')
        if len(hydrated_nodes) > max_nodes:
            edge_endpoints = {nid for e in hydrated_edges for nid in (e['source'], e['target'])}
            seed_anchor_set = set(chosen_by_slot.values())
            prioritized_nids = sorted(
                hydrated_nodes,
                key=lambda nid: (
                    0 if (nid in seed_anchor_set and nid in edge_endpoints) else
                    1 if (nid in bridge_node_ids and nid in edge_endpoints) else
                    2 if nid in seed_anchor_set else
                    3 if nid in edge_endpoints else 4,
                    nid,
                ),
            )[:max_nodes]
            keep_nids = set(prioritized_nids)
            hydrated_nodes = {nid: hydrated_nodes[nid] for nid in prioritized_nids}
            hydrated_edges = [
                e for e in hydrated_edges
                if e['source'] in keep_nids and e['target'] in keep_nids
            ]
            plan_truncation_reasons.add('max_nodes_reached')

        slots_by_node: dict[str, list[str]] = defaultdict(list)
        conf_by_node: dict[str, str] = {}
        approx_matches: list[dict[str, Any]] = []
        seed_ids: set[str] = set()
        selected_anchors_map: dict[str, str] = {}
        for si, nid in chosen_by_slot.items():
            slot_surface = active_slots[si]['surface']
            selected_anchors_map[slot_surface] = nid
            if nid in hydrated_nodes:
                slots_by_node[nid].append(slot_surface)
                seed_ids.add(nid)
                cand_obj = next((c for c in active_slots[si]['candidates'] if c['node_id'] == nid), None)
                if cand_obj:
                    conf_by_node[nid] = cand_obj['match_confidence']
                    if cand_obj['match_confidence'] == 'approximate' or (
                        cand_obj['lex_rank'] is None and cand_obj['vec_score'] is not None
                    ):
                        approx_matches.append({
                            'slot': slot_surface,
                            'matched_entity': cand_obj['display_name'],
                            'kind': cand_obj['clean_kind'],
                            'score': cand_obj['vec_score'],
                        })

        output_nodes: list[dict[str, Any]] = []
        for nid in sorted(hydrated_nodes):
            node = dict(hydrated_nodes[nid])
            clean_k = clean_type_name(node.get('kind'))
            node['kind_clean'] = clean_k
            node['kind_label'] = entity_labels.get(node.get('kind', ''), entity_labels.get(clean_k, clean_k))
            node['matched_slots'] = sorted(set(slots_by_node.get(nid, ())))
            node['is_seed'] = nid in seed_ids
            node['is_bridge'] = nid in bridge_node_ids
            output_nodes.append(node)

        hydrated_edges_out: list[dict[str, Any]] = []
        for raw_edge in hydrated_edges:
            edge = dict(raw_edge)
            clean_r = clean_type_name(edge['relation'])
            edge['relation_clean'] = clean_r
            edge['relation_label'] = relation_labels.get(edge['relation'], relation_labels.get(clean_r, clean_r))
            hydrated_edges_out.append(edge)
        hydrated_edges = hydrated_edges_out

        components = _connected_components(list(hydrated_nodes.keys()), hydrated_edges)
        main_component = set(components[0]) if components else set()
        connected_slots: list[str] = []
        unconnected_slots: list[str] = []
        for si, s in enumerate(active_slots):
            nid = chosen_by_slot.get(si)
            if nid in main_component:
                connected_slots.append(s['surface'])
            else:
                unconnected_slots.append(s['surface'])

        if len(active_slots) == 1:
            connectivity = 'single_anchor'
        elif not unconnected_slots:
            connectivity = 'full'
        elif len(connected_slots) >= 2:
            connectivity = 'partial'
        else:
            connectivity = 'disconnected'

        related_tables_full = _build_related_tables(
            output_nodes,
            hydrated_edges,
            total_connected_slots=len(connected_slots),
            total_query_slots=len(active_slots),
            entity_labels=entity_labels,
            relation_labels=relation_labels,
            has_unapplied_constraints=bool(unresolved_terms or excluded_terms_norms),
        ) if include_data_bindings else []

        if not include_data_bindings:
            for node in output_nodes:
                node.pop('source_tables', None)
                node.pop('observations', None)
            for edge in hydrated_edges:
                edge.pop('source_tables', None)
                edge.pop('observations', None)

        # Build compact entity & relation views with definition-variant suffixes stripped and bounded descriptions.
        def _bounded_desc(raw_text: str) -> str:
            txt = raw_text.strip()
            return (txt[:509] + '…') if len(txt) > 512 else txt

        minimal_entities = [
            {
                'id': n['id'],
                'name': n.get('display_name') or n['id'],
                'kind': n['kind_clean'],
                'kind_label': n['kind_label'],
                'identity': n.get('identity') or {},
                'role': 'anchor' if n['is_seed'] else ('bridge' if n['is_bridge'] else 'expansion'),
                'matched_slots': n['matched_slots'],
                'match_confidence': conf_by_node.get(n['id']) or ('bridge' if n['is_bridge'] else 'expansion'),
                **({'description': _bounded_desc(n.get('description') or entity_descs.get(n['kind']) or '')}
                   if (n.get('description') or entity_descs.get(n['kind'])) else {}),
            }
            for n in output_nodes
        ]
        # Order anchors first, then bridges, then expansions for readability.
        role_order = {'anchor': 0, 'bridge': 1, 'expansion': 2}
        minimal_entities.sort(key=lambda e: (role_order.get(e['role'], 3), e['name']))

        core_node_ids = seed_ids | bridge_node_ids
        ordered_edges = sorted(
            hydrated_edges,
            key=lambda e: (0 if (e['source'] in core_node_ids and e['target'] in core_node_ids) else 1, e['id']),
        )
        node_name_map = {n['id']: (n.get('display_name') or n['id']) for n in output_nodes}
        minimal_relations = [
            {
                'id': e['id'],
                'source': e['source'],
                'source_name': node_name_map.get(e['source'], e['source']),
                'relation': e['relation_clean'],
                'relation_label': e['relation_label'],
                'target': e['target'],
                'target_name': node_name_map.get(e['target'], e['target']),
                **({'raw_relation': e['relation']} if include_debug and e['relation'] != e['relation_clean'] else {}),
            }
            for e in ordered_edges
        ]

        pack: dict[str, Any] = {
            'rank': plan_rank,
            'label': '推荐主子图' if plan_rank == 1 else f'备选子图 {plan_rank}',
            'difference_note': '',
            'connectivity': connectivity,
            'selected_anchors': selected_anchors_map,
            'connected_slots': connected_slots,
            'unconnected_slots': unconnected_slots,
            'entities': minimal_entities,
            'relations': minimal_relations,
            'hierarchy_expansions': hierarchy_expansions,
            'gaps': {
                'modifiers': query_modifiers,
                'unresolved_terms': unresolved_terms,
                'unconnected_slots': unconnected_slots,
                'approximate_matches': approx_matches,
            },
            **({'data_bindings': related_tables_full} if include_data_bindings else {}),
            '_slot_kinds': {
                active_slots[si]['surface']: (
                    clean_type_name(hydrated_nodes[nid]['kind']),
                    entity_labels.get(hydrated_nodes[nid]['kind'], clean_type_name(hydrated_nodes[nid]['kind'])),
                    hydrated_nodes[nid].get('display_name') or nid,
                    nid,
                    hydrated_nodes[nid].get('identity') or {},
                )
                for si, nid in chosen_by_slot.items()
                if nid in hydrated_nodes
            },
            '_top_table': related_tables_full[0]['table'] if (include_data_bindings and related_tables_full) else '',
        }
        pack['narrative'] = _render_narrative(pack)
        hydrated_candidates.append(pack)

        if plan_rank == 1:
            primary_truncation_reasons = set(plan_truncation_reasons)
            bridge_nodes_out: list[dict[str, Any]] = []
            for b_id in sorted(bridge_node_ids):
                if b_id not in hydrated_nodes:
                    continue
                b_node = hydrated_nodes[b_id]
                touched_slots = sorted({
                    slot_name
                    for rec in bridge_records
                    if b_id in rec['via_nodes']
                    for slot_name in rec['slots']
                })
                bridge_nodes_out.append({
                    'node_id': b_id,
                    'kind': clean_type_name(b_node['kind']),
                    'display_name': b_node.get('display_name') or b_id,
                    'bridge_role': 'intermediate_bridge',
                    'matched_slots': touched_slots,
                    'path_semantics': 'minimal_connected_subgraph_bridge',
                })
            primary_raw_bundle = {
                'chosen_by_slot': chosen_by_slot,
                'output_nodes': output_nodes,
                'hydrated_edges': hydrated_edges,
                'bridge_nodes_out': bridge_nodes_out,
                'bridge_records': bridge_records,
                'components': components,
                'connected_slots': connected_slots,
                'unconnected_slots': unconnected_slots,
                'connectivity': connectivity,
                'related_tables': related_tables_full if include_data_bindings else [],
                'selected_anchors': selected_anchors_map,
                'hierarchy_expansions': hierarchy_expansions,
            }

    # Annotate crisp difference_note across Top-K candidate subgraphs, then drop internal helper keys.
    if len(hydrated_candidates) > 1:
        base = hydrated_candidates[0]
        base_kinds = base['_slot_kinds']
        base_table = base['_top_table']
        diff_slots: list[tuple[str, str]] = []
        for alt in hydrated_candidates[1:]:
            diffs = []
            for slot_name, (ak, albl, aname, aid, aident) in alt['_slot_kinds'].items():
                bk, blbl, bname, bid, bident = base_kinds.get(slot_name, ('', '', '', '', {}))
                if ak != bk:
                    alt_desc = f'{albl}({ak})' if albl != ak else ak
                    base_desc = f'{blbl}({bk})' if blbl != bk else bk
                    diff_slots.append((slot_name, f'按【{base_desc}】解释'))
                    diffs.append(f'将「{slot_name}」按【{alt_desc}】解释（主方案按【{base_desc}】）')
                elif aid != bid and aname != bname:
                    diff_slots.append((slot_name, f'解释为「{bname}」'))
                    diffs.append(f'将「{slot_name}」解释为「{aname}」（主方案为「{bname}」）')
                elif aid != bid:
                    a_id_str = ', '.join(f'{k}={v}' for k, v in sorted(aident.items())) if aident else aid
                    b_id_str = ', '.join(f'{k}={v}' for k, v in sorted(bident.items())) if bident else bid
                    diff_slots.append((slot_name, f'对应标识({b_id_str})'))
                    diffs.append(f'将「{slot_name}」解释为「{aname}」({a_id_str})（主方案为 {b_id_str}）')
            if include_data_bindings and not diffs and alt['_top_table'] and alt['_top_table'] != base_table:
                diffs.append(f"主要数据表落于 {alt['_top_table']}")
            alt['difference_note'] = '；'.join(diffs) or '备选连通方案'
        if diff_slots:
            uniq_slot, base_explain = diff_slots[0]
            base['difference_note'] = f'推荐方案：将「{uniq_slot}」{base_explain}'
    for cand in hydrated_candidates:
        cand.pop('_slot_kinds', None)
        cand.pop('_top_table', None)

    assert primary_raw_bundle is not None
    primary_chosen = primary_raw_bundle['chosen_by_slot']
    slots_out = []
    for si, s in enumerate(active_slots):
        chosen_id = primary_chosen.get(si)
        slots_out.append({
            'surface': s['surface'],
            'role_hint': s['role_hint'],
            'source': s['source'],
            'selected_node_id': chosen_id,
            'candidates': [
                {
                    'node_id': c['node_id'],
                    'kind': c['clean_kind'],
                    'display_name': c['display_name'],
                    'degree': c['degree'],
                    'rrf_score': c['rrf_score'],
                    'vec_rank': c['vec_rank'],
                    'vec_score': c['vec_score'],
                    'lex_rank': c['lex_rank'],
                    'match_type': c['match_type'],
                    'match_confidence': c['match_confidence'],
                }
                for c in s['candidates']
            ],
        })

    markdown_context = _render_markdown_context(
        query, hydrated_candidates, include_data_bindings=include_data_bindings, selection=selection,
    )
    yaml_context = _render_yaml_context(
        query, hydrated_candidates, include_data_bindings=include_data_bindings, selection=selection,
    )

    return {
        'query': query,
        'scopes': scope_list,
        'business_context': selection,
        'include_data_bindings': bool(include_data_bindings),
        'slots': slots_out,
        'nodes': primary_raw_bundle['output_nodes'],
        'edges': primary_raw_bundle['hydrated_edges'],
        'bridge_nodes': primary_raw_bundle['bridge_nodes_out'],
        'connected_components': primary_raw_bundle['components'],
        'related_tables': primary_raw_bundle['related_tables'],
        'subgraphs': hydrated_candidates,
        'narrative': hydrated_candidates[0]['narrative'] if hydrated_candidates else '',
        'markdown_context': markdown_context,
        'yaml_context': yaml_context,
        'subgraph': {
            'status': 'found' if primary_raw_bundle['output_nodes'] else 'empty',
            'connectivity': primary_raw_bundle['connectivity'],
            'connected_slots': primary_raw_bundle['connected_slots'],
            'unconnected_slots': primary_raw_bundle['unconnected_slots'],
            'query_modifiers': query_modifiers,
            'dropped_phrases': dropped_phrases,
            'unresolved_terms': unresolved_terms,
            'requested_kinds': sorted(hinted_kinds),
            'selected_anchors': primary_raw_bundle['selected_anchors'],
            'hierarchy_expansions': primary_raw_bundle['hierarchy_expansions'],
            'candidate_count': len(hydrated_candidates),
            'bridges': primary_raw_bundle['bridge_records'],
            'pruned': True,
        },
        'truncated': bool(primary_truncation_reasons),
        'truncation_reasons': sorted(primary_truncation_reasons),
    }
