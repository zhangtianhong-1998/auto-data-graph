"""Deterministic Ontology-Level Merge Engine (Step M1 & M3 of ``ontology_merge``).

Builds a zero-LLM cross-branch evidence matrix (shared tables, exact same-table
key collisions, raw & stripped key sketch overlaps, edit-distance/synonym pairs,
cross-branch FK clues, and automated P01–P08 pitfalls), computes a deterministic
baseline OntologyMergePlan, and compiles any validated OntologyMergePlan into a
single clean unified OntologySpec ready for zero-LLM Fail-Closed materialization.
"""
from __future__ import annotations

from collections import OrderedDict, defaultdict
from typing import Any, Literal

from pydantic import Field, field_validator

from auto_data_graph.construction.fusion import validate_key_normalizers
from auto_data_graph.construction.models import EndpointLookup
from auto_data_graph.contracts import StrictModel, canonical

from .compiler import enrich_ontology_display_names, strip_definition_variant
from .models import (
    OntologyConcept,
    OntologyMapping,
    OntologyProperty,
    OntologyRelation,
    OntologyRule,
    OntologySpec,
)
from .pitfalls import _damerau_levenshtein, _normalize_stem, detect_ontology_pitfalls


class ConceptRef(StrictModel):
    branch_id: str = Field(min_length=1, max_length=80)
    concept_name: str = Field(min_length=1, max_length=160)


class ConceptMergeDecision(StrictModel):
    canonical_name: str = Field(min_length=1, max_length=160)
    display_name: str = Field(default='', max_length=160)
    members: list[ConceptRef] = Field(min_length=1, max_length=64)
    key_names: list[str] = Field(default_factory=list, max_length=32)
    materialization_mode: Literal['materialized', 'virtual'] = 'materialized'
    description: str = Field(default='', max_length=4000)
    surface_names: list[str] = Field(default_factory=list, max_length=64)
    reason: str = Field(default='', max_length=1000)


class KeyNormalizationBinding(StrictModel):
    concept_name: str = Field(min_length=1, max_length=160)
    source_id: str = Field(min_length=1, max_length=128)
    schema_name: str = Field(default='public', alias='schema', max_length=128)
    table: str = Field(min_length=1, max_length=256)
    key_normalizers: dict[str, list[str]] = Field(default_factory=dict, max_length=32)
    reason: str = Field(default='', max_length=1000)

    @field_validator('key_normalizers')
    @classmethod
    def check_normalizers(cls, value):
        return validate_key_normalizers(value)


class CrossBranchRelationMappingSpec(StrictModel):
    source_id: str = Field(min_length=1, max_length=128)
    schema_name: str = Field(default='public', alias='schema', max_length=128)
    table: str = Field(min_length=1, max_length=256)
    source_key_columns: list[str] = Field(min_length=1, max_length=32)
    target_key_columns: list[str] = Field(min_length=1, max_length=32)
    key_normalizers: dict[str, list[str]] = Field(default_factory=dict, max_length=32)
    source_lookup: EndpointLookup | None = None
    target_lookup: EndpointLookup | None = None
    equal_endpoints: Literal['error', 'omit', 'include'] = 'omit'

    @field_validator('key_normalizers')
    @classmethod
    def check_normalizers(cls, value):
        return validate_key_normalizers(value)


class CrossBranchRelationDecision(StrictModel):
    name: str = Field(min_length=1, max_length=160)
    display_name: str = Field(default='', max_length=160)
    source_concept: str = Field(min_length=1, max_length=160)
    target_concept: str = Field(min_length=1, max_length=160)
    relation_role: Literal['auto', 'hierarchy', 'containment', 'dimension_slice', 'reference', 'association'] = 'association'
    hierarchy_orientation: Literal['parent_to_child', 'child_to_parent', 'none'] | None = None
    acyclic: bool = False
    description: str = Field(default='', max_length=4000)
    mapping: CrossBranchRelationMappingSpec
    evidence_overlap_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    reason: str = Field(default='', max_length=1000)


class PitfallResolutionDecision(StrictModel):
    code: str = Field(min_length=2, max_length=16)
    action: Literal['set_virtual', 'drop_relation', 'fix_relation_constraints', 'keep']
    targets: list[str] = Field(min_length=1, max_length=32)
    reason: str = Field(default='', max_length=1000)


class OntologyMergePlan(StrictModel):
    concept_merges: list[ConceptMergeDecision] = Field(default_factory=list, max_length=256)
    key_normalizations: list[KeyNormalizationBinding] = Field(default_factory=list, max_length=256)
    cross_branch_relations: list[CrossBranchRelationDecision] = Field(default_factory=list, max_length=256)
    pitfall_resolutions: list[PitfallResolutionDecision] = Field(default_factory=list, max_length=256)
    rationale: str = Field(default='', max_length=8000)


def _jaccard_and_containment(a: set[str], b: set[str]) -> tuple[float, float]:
    if not a or not b:
        return 0.0, 0.0
    inter = len(a & b)
    if not inter:
        return 0.0, 0.0
    union = len(a | b)
    return round(inter / union, 4), round(inter / min(len(a), len(b)), 4)


def _suggest_normalizers_from_profile(profile: dict[str, Any] | None) -> list[str]:
    if not isinstance(profile, dict):
        return []
    ops: list[str] = ['trim']
    prefixes = profile.get('common_prefixes') or []
    if prefixes:
        ops.append(f'strip_prefix:{prefixes[0]}')
    suffixes = profile.get('common_suffixes') or []
    if suffixes:
        ops.append(f'strip_suffix:{suffixes[0]}')
    if profile.get('has_leading_zeros'):
        ops.append('strip_leading_zeros')
    return ops if len(ops) > 1 else []


def _safe_identifier(base: str, suffix: str, used: set[str], *, max_len: int = 160) -> str:
    """Build a collision-free identifier strictly bounded within max_len."""
    clean_base = (base or 'item').strip() or 'item'
    candidate = clean_base[:max_len]
    if candidate not in used:
        return candidate
    sfx = f'__{suffix}' if suffix else '_2'
    if len(clean_base) + len(sfx) <= max_len:
        candidate = f'{clean_base}{sfx}'
    else:
        candidate = f'{clean_base[: max(1, max_len - len(sfx))]}{sfx}'
    idx = 2
    while candidate in used:
        tail = f'_{idx}'
        candidate = f'{clean_base[: max(1, max_len - len(tail))]}{tail}'
        idx += 1
    return candidate


def _sanitize_concept_identity(concept: OntologyConcept) -> OntologyConcept:
    """Keep identity_scope / identity_context_keys / key_names internally coherent after branch fusion."""
    key_names = _merge_unique([], list(concept.key_names), cap=32)
    key_set = set(key_names)
    scope = concept.identity_scope
    domain = concept.identity_domain.strip() if isinstance(concept.identity_domain, str) and concept.identity_domain.strip() else None
    ctx_keys = [k for k in _merge_unique([], list(concept.identity_context_keys), cap=32) if k in key_set]
    if scope == 'global' and not domain:
        scope = 'unknown'
    if scope == 'scoped':
        if not ctx_keys:
            scope = 'unknown'
    else:
        ctx_keys = []
    return concept.model_copy(
        update={
            'key_names': key_names,
            'identity_scope': scope,
            'identity_domain': domain,
            'identity_context_keys': ctx_keys,
            'surface_names': _merge_unique([], list(concept.surface_names), cap=64),
            'extends': _merge_unique([], list(concept.extends), cap=32),
            'identity_evidence_refs': _merge_unique([], list(concept.identity_evidence_refs), cap=128),
            'properties': list(concept.properties)[:256],
        }
    )


def _merge_unique(left: list[str], right: list[str], *, cap: int = 64) -> list[str]:
    seen = set(left)
    out = list(left)
    for item in right:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
            if len(out) >= cap:
                break
    return out


def analyze_branch_evidence_matrix(
    branches: list[tuple[str, OntologySpec, dict[str, Any]]],
    *,
    high_cardinality_threshold: int = 2000,
) -> dict[str, Any]:
    """Step M1: Zero-LLM cross-branch evidence matrix + automated pitfalls report."""
    table_owners: dict[str, list[str]] = defaultdict(list)
    table_key_groups: dict[tuple[str, str, str, tuple[str, ...]], list[dict[str, Any]]] = defaultdict(list)
    concept_cards: list[dict[str, Any]] = []
    clue_cards: list[dict[str, Any]] = []

    for branch_id, spec, dossier in branches:
        for tbl in dossier.get('tables_covered') or []:
            if branch_id not in table_owners[tbl]:
                table_owners[tbl].append(branch_id)
        dossier_concepts = {c['concept_name']: c for c in (dossier.get('concepts') or []) if isinstance(c, dict)}
        for concept in spec.concepts:
            d_entry = dossier_concepts.get(concept.name) or {}
            raw_set: set[str] = set()
            stripped_set: set[str] = set()
            profiles: list[dict[str, Any]] = []
            max_card = int(d_entry.get('estimated_distinct_keys') or 0)
            for m_entry in d_entry.get('mappings') or []:
                sk = m_entry.get('key_sketch') or {}
                raw_set.update(sk.get('raw_hashes') or [])
                stripped_set.update(sk.get('stripped_hashes') or [])
                if m_entry.get('key_format_profile'):
                    profiles.append({
                        'source_id': m_entry['source_id'],
                        'schema': m_entry['schema'],
                        'table': m_entry['table'],
                        'key_columns': m_entry.get('key_columns') or [],
                        'profile': m_entry['key_format_profile'],
                    })
                if m_entry.get('target_kind') == 'entity' and m_entry.get('key_columns'):
                    tk = (m_entry['source_id'], m_entry['schema'], m_entry['table'], tuple(m_entry['key_columns']))
                    table_key_groups[tk].append({
                        'branch_id': branch_id,
                        'concept_name': concept.name,
                        'display_name': concept.display_name,
                        'key_names': list(concept.key_names),
                    })
            # Fallback to spec mappings when dossier lacked mapping rows
            if not d_entry.get('mappings'):
                for m in spec.mappings:
                    if m.target_kind == 'entity' and m.target_id == concept.name and m.key_columns:
                        tk = (m.source_id, m.schema_name, m.table, tuple(m.key_columns))
                        table_key_groups[tk].append({
                            'branch_id': branch_id,
                            'concept_name': concept.name,
                            'display_name': concept.display_name,
                            'key_names': list(concept.key_names),
                        })

            concept_cards.append({
                'branch_id': branch_id,
                'concept_name': concept.name,
                'family': concept.original_type or strip_definition_variant(concept.name),
                'display_name': concept.display_name,
                'surface_names': list(concept.surface_names),
                'key_names': list(concept.key_names),
                'estimated_distinct_keys': max_card,
                'raw_hashes': raw_set,
                'stripped_hashes': stripped_set,
                'profiles': profiles,
            })

        for clue in dossier.get('unresolved_link_clues') or []:
            sk = clue.get('key_sketch') or {}
            clue_cards.append({
                'branch_id': branch_id,
                **clue,
                'raw_hashes': set(sk.get('raw_hashes') or []),
                'stripped_hashes': set(sk.get('stripped_hashes') or []),
            })

    shared_tables = [
        {'table': tbl, 'branches': owners}
        for tbl, owners in sorted(table_owners.items())
        if len(owners) >= 2
    ]

    exact_table_key_collisions = [
        {
            'source_id': sid,
            'schema': sch,
            'table': tbl,
            'key_columns': list(kcols),
            'members': members,
        }
        for (sid, sch, tbl, kcols), members in sorted(table_key_groups.items())
        if len({(m['branch_id'], m['concept_name']) for m in members}) >= 2
    ]

    # Cross-branch concept similarity & key overlap candidates
    concept_merge_candidates: list[dict[str, Any]] = []
    prefix_mismatch_hints: list[dict[str, Any]] = []
    for i in range(len(concept_cards)):
        a = concept_cards[i]
        stem_a = _normalize_stem(a['concept_name'])
        zh_a = {
            s.strip().lower() for s in [a['display_name'], *a['surface_names']]
            if s and any('\u4e00' <= ch <= '\u9fff' for ch in s) and len(s.strip()) >= 2
        }
        for j in range(i + 1, len(concept_cards)):
            b = concept_cards[j]
            if a['branch_id'] == b['branch_id'] and a['concept_name'] == b['concept_name']:
                continue
            raw_j, raw_c = _jaccard_and_containment(a['raw_hashes'], b['raw_hashes'])
            str_j, str_c = _jaccard_and_containment(a['stripped_hashes'], b['stripped_hashes'])
            stem_b = _normalize_stem(b['concept_name'])
            same_family = a['family'] == b['family']
            edit_dist = (
                _damerau_levenshtein(stem_a, stem_b, max_dist=2)
                if len(stem_a) >= 6 and len(stem_b) >= 6
                else (0 if stem_a == stem_b else 99)
            )
            zh_b = {
                s.strip().lower() for s in [b['display_name'], *b['surface_names']]
                if s and any('\u4e00' <= ch <= '\u9fff' for ch in s) and len(s.strip()) >= 2
            }
            zh_overlap = sorted(zh_a & zh_b)
            prefix_mismatch = bool(raw_c < 0.05 and str_c >= 0.4 and a['raw_hashes'] and b['raw_hashes'])

            if same_family or edit_dist <= 2 or zh_overlap or raw_c >= 0.4 or prefix_mismatch:
                suggested_norms: list[dict[str, Any]] = []
                if prefix_mismatch:
                    for side in (a, b):
                        for prof_entry in side['profiles']:
                            ops = _suggest_normalizers_from_profile(prof_entry['profile'])
                            if ops and prof_entry['key_columns']:
                                suggested_norms.append({
                                    'branch_id': side['branch_id'],
                                    'concept_name': side['concept_name'],
                                    'source_id': prof_entry['source_id'],
                                    'schema': prof_entry['schema'],
                                    'table': prof_entry['table'],
                                    'key_normalizers': {prof_entry['key_columns'][0]: ops},
                                })
                    prefix_mismatch_hints.append({
                        'concept': a['family'],
                        'detail': (
                            f'{a["branch_id"]}:{a["concept_name"]} 与 {b["branch_id"]}:{b["concept_name"]} '
                            f'原始键重合 {raw_c:.0%}，去前缀/前导零后重合 {str_c:.0%}。'
                        ),
                        'suggested_normalizers': suggested_norms,
                    })
                concept_merge_candidates.append({
                    'left': {'branch_id': a['branch_id'], 'concept_name': a['concept_name'], 'display_name': a['display_name']},
                    'right': {'branch_id': b['branch_id'], 'concept_name': b['concept_name'], 'display_name': b['display_name']},
                    'same_family': same_family,
                    'edit_distance': edit_dist if edit_dist <= 2 else None,
                    'shared_chinese': zh_overlap,
                    'raw_overlap_containment': raw_c,
                    'stripped_overlap_containment': str_c,
                    'raw_jaccard': raw_j,
                    'stripped_jaccard': str_j,
                    'prefix_mismatch': prefix_mismatch,
                    'suggested_normalizers': suggested_norms,
                })

    # Cross-branch unresolved FK clue -> target concept primary key matches
    cross_branch_link_candidates: list[dict[str, Any]] = []
    for clue in clue_cards:
        if not (clue['raw_hashes'] or clue['stripped_hashes']):
            continue
        for target in concept_cards:
            if target['branch_id'] == clue['branch_id']:
                continue
            if not (target['raw_hashes'] or target['stripped_hashes']):
                continue
            raw_j, raw_c = _jaccard_and_containment(clue['raw_hashes'], target['raw_hashes'])
            str_j, str_c = _jaccard_and_containment(clue['stripped_hashes'], target['stripped_hashes'])
            if raw_c >= 0.3 or str_c >= 0.45:
                needs_norm = raw_c < 0.1 and str_c >= 0.45
                target_table_info = target['profiles'][0] if target['profiles'] else None
                cross_branch_link_candidates.append({
                    'source_branch': clue['branch_id'],
                    'source_concept': clue['source_concept'],
                    'source_table': f"{clue['source_id']}:{clue['schema']}.{clue['table']}",
                    'source_column': clue['column'],
                    'target_branch': target['branch_id'],
                    'target_concept': target['concept_name'],
                    'target_display_name': target['display_name'],
                    'target_table': (
                        f"{target_table_info['source_id']}:{target_table_info['schema']}.{target_table_info['table']}"
                        if target_table_info
                        else None
                    ),
                    'target_key_columns': target_table_info['key_columns'] if target_table_info else [],
                    'raw_overlap_containment': raw_c,
                    'stripped_overlap_containment': str_c,
                    'needs_key_normalization': needs_norm,
                    'suggested_source_normalizer': (
                        {clue['column']: _suggest_normalizers_from_profile(clue.get('key_format_profile'))}
                        if needs_norm and _suggest_normalizers_from_profile(clue.get('key_format_profile'))
                        else {}
                    ),
                })
    cross_branch_link_candidates.sort(
        key=lambda item: max(item['raw_overlap_containment'], item['stripped_overlap_containment']),
        reverse=True,
    )

    # Build a raw pre-merge union spec solely to run automated P01–P08 pitfalls detection
    union_concepts: list[OntologyConcept] = []
    union_relations: list[OntologyRelation] = []
    union_mappings: list[OntologyMapping] = []
    seen_c: set[str] = set()
    seen_r: set[str] = set()
    concept_distinct: dict[str, int] = {}

    for branch_id, spec, dossier in branches:
        d_map = {c['concept_name']: c for c in (dossier.get('concepts') or []) if isinstance(c, dict)}
        local_c_map: dict[str, str] = {}
        for c in spec.concepts:
            if len(union_concepts) >= 512:
                break
            cname = _safe_identifier(c.name, branch_id, seen_c, max_len=160)
            seen_c.add(cname)
            local_c_map[c.name] = cname
            union_concepts.append(c.model_copy(update={'name': cname, 'concept_id': ''}))
            concept_distinct[cname] = max(
                concept_distinct.get(cname, 0),
                int((d_map.get(c.name) or {}).get('estimated_distinct_keys') or 0),
            )
            for m in spec.mappings:
                if len(union_mappings) >= 4096:
                    break
                if m.target_kind in {'entity', 'metadata_column'} and m.target_id == c.name:
                    union_mappings.append(m.model_copy(update={'target_id': cname, 'mapping_id': ''}))
        for r in spec.relations:
            if len(union_relations) >= 512:
                break
            src_c = local_c_map.get(r.source_concept)
            dst_c = local_c_map.get(r.target_concept)
            if not src_c or not dst_c or src_c not in seen_c or dst_c not in seen_c:
                continue
            rname = _safe_identifier(r.name, branch_id, seen_r, max_len=160)
            seen_r.add(rname)
            union_relations.append(
                r.model_copy(
                    update={
                        'name': rname,
                        'relation_id': '',
                        'source_concept': src_c,
                        'target_concept': dst_c,
                    }
                )
            )
            for m in spec.mappings:
                if len(union_mappings) >= 4096:
                    break
                if m.target_kind == 'relation' and m.target_id == r.name:
                    union_mappings.append(m.model_copy(update={'target_id': rname, 'mapping_id': ''}))

    union_spec = OntologySpec(
        name='PreMergeUnion',
        concepts=union_concepts,
        relations=union_relations,
        mappings=union_mappings,
    )
    pitfalls = detect_ontology_pitfalls(
        union_spec,
        dossier_hints={
            'concept_distinct_keys': concept_distinct,
            'prefix_mismatch_hints': prefix_mismatch_hints,
        },
        high_cardinality_threshold=high_cardinality_threshold,
    )

    return {
        'branch_count': len(branches),
        'shared_tables': shared_tables,
        'exact_table_key_collisions': exact_table_key_collisions,
        'concept_merge_candidates': concept_merge_candidates[:128],
        'cross_branch_link_candidates': cross_branch_link_candidates[:64],
        'pitfalls': pitfalls,
    }


def build_deterministic_merge_plan(
    branches: list[tuple[str, OntologySpec, dict[str, Any]]],
    matrix: dict[str, Any],
) -> OntologyMergePlan:
    """Zero-LLM baseline merge plan: unifies exact table/key & same-family collisions cleanly."""
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(node: tuple[str, str]) -> tuple[str, str]:
        parent.setdefault(node, node)
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(a: tuple[str, str], b: tuple[str, str]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    concept_lookup: dict[tuple[str, str], OntologyConcept] = {}
    for branch_id, spec, _ in branches:
        for c in spec.concepts:
            key = (branch_id, c.name)
            concept_lookup[key] = c
            find(key)

    # 1. Always merge exact same (table, key_columns) bindings across branches (e.g. shared Excel!)
    for col_group in matrix.get('exact_table_key_collisions') or []:
        members = [(m['branch_id'], m['concept_name']) for m in col_group['members']]
        for other in members[1:]:
            if members[0] in concept_lookup and other in concept_lookup:
                union(members[0], other)

    # 2. Always merge exact same canonical family name (collapsing __def_<hash> variants)
    by_family: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for (bid, cname), concept in concept_lookup.items():
        fam = concept.original_type or strip_definition_variant(cname)
        by_family[fam].append((bid, cname))
    for members in by_family.values():
        for other in members[1:]:
            union(members[0], other)

    # 3. High-confidence prefix-mismatched merges when same family or overlapping Chinese name + stripped overlap >= 0.6
    key_normalizations: list[KeyNormalizationBinding] = []
    seen_norm_keys: set[tuple[str, str, str, str]] = set()
    for cand in matrix.get('concept_merge_candidates') or []:
        left = (cand['left']['branch_id'], cand['left']['concept_name'])
        right = (cand['right']['branch_id'], cand['right']['concept_name'])
        if left not in concept_lookup or right not in concept_lookup:
            continue
        high_conf_typo = cand.get('edit_distance') is not None and cand['edit_distance'] <= 1
        high_conf_zh_overlap = bool(cand.get('shared_chinese')) and (
            cand.get('raw_overlap_containment', 0) >= 0.6 or cand.get('stripped_overlap_containment', 0) >= 0.6
        )
        if high_conf_typo or high_conf_zh_overlap:
            union(left, right)
        if cand.get('prefix_mismatch') and (cand.get('same_family') or high_conf_zh_overlap):
            for norm in cand.get('suggested_normalizers') or []:
                nk = (norm['concept_name'], norm['source_id'], norm['schema'], norm['table'])
                if nk not in seen_norm_keys and norm.get('key_normalizers'):
                    seen_norm_keys.add(nk)
                    key_normalizations.append(
                        KeyNormalizationBinding(
                            concept_name=strip_definition_variant(norm['concept_name']),
                            source_id=norm['source_id'],
                            schema=norm['schema'],
                            table=norm['table'],
                            key_normalizers=norm['key_normalizers'],
                            reason='deterministic_prefix_mismatch_alignment',
                        )
                    )

    groups: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for key in concept_lookup:
        groups[find(key)].append(key)

    concept_merges: list[ConceptMergeDecision] = []
    used_canonical: set[str] = set()
    canonical_by_ref: dict[tuple[str, str], str] = {}
    for members in groups.values():
        if len(members) < 2 and strip_definition_variant(members[0][1]) == members[0][1]:
            canonical_by_ref[members[0]] = members[0][1]
            continue
        # Pick cleanest canonical name (prefer shortest non-variant identifier)
        candidates = sorted(
            members,
            key=lambda m: (
                strip_definition_variant(m[1]) != m[1],
                len(strip_definition_variant(m[1])),
                m[1],
            ),
        )
        chosen = strip_definition_variant(candidates[0][1])
        if chosen in used_canonical:
            idx = 2
            while f'{chosen}_{idx}' in used_canonical:
                idx += 1
            chosen = f'{chosen}_{idx}'
        used_canonical.add(chosen)
        for m in members:
            canonical_by_ref[m] = chosen
        primary_concept = concept_lookup[candidates[0]]
        best_zh = next(
            (concept_lookup[m].display_name for m in candidates if concept_lookup[m].display_name),
            '',
        )
        concept_merges.append(
            ConceptMergeDecision(
                canonical_name=chosen,
                display_name=best_zh,
                members=[ConceptRef(branch_id=bid, concept_name=cn) for bid, cn in members],
                key_names=list(primary_concept.key_names),
                description=next((concept_lookup[m].description for m in candidates if concept_lookup[m].description), ''),
                surface_names=_merge_unique(
                    [],
                    [s for m in candidates for s in concept_lookup[m].surface_names],
                ),
                reason='deterministic_cross_branch_unification',
            )
        )

    # 4. Detect table-pair key prefix/zero mismatches inside each unified concept
    dossier_mappings_by_canonical: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for branch_id, _spec, dossier in branches:
        for d_concept in dossier.get('concepts') or []:
            cname = d_concept.get('concept_name')
            canon = canonical_by_ref.get((branch_id, cname))
            if not canon:
                continue
            for m_entry in d_concept.get('mappings') or []:
                if m_entry.get('target_kind') != 'entity' or not m_entry.get('key_columns'):
                    continue
                if m_entry.get('key_normalizers'):
                    continue
                sk = m_entry.get('key_sketch') or {}
                if not sk.get('raw_hashes'):
                    continue
                dossier_mappings_by_canonical[canon].append(m_entry)

    for canon, m_entries in dossier_mappings_by_canonical.items():
        # Deduplicate by physical table + key columns
        by_tkey: dict[tuple[str, str, str, tuple[str, ...]], dict[str, Any]] = {}
        for me in m_entries:
            tk = (me['source_id'], me['schema'], me['table'], tuple(me['key_columns']))
            by_tkey.setdefault(tk, me)
        unique_entries = list(by_tkey.values())
        if len(unique_entries) < 2:
            continue
        for i in range(len(unique_entries)):
            ma = unique_entries[i]
            ra = set(ma['key_sketch'].get('raw_hashes') or [])
            sa = set(ma['key_sketch'].get('stripped_hashes') or [])
            for j in range(i + 1, len(unique_entries)):
                mb = unique_entries[j]
                rb = set(mb['key_sketch'].get('raw_hashes') or [])
                sb = set(mb['key_sketch'].get('stripped_hashes') or [])
                _, raw_c = _jaccard_and_containment(ra, rb)
                _, str_c = _jaccard_and_containment(sa, sb)
                if raw_c < 0.05 and str_c >= 0.5:
                    for side in (ma, mb):
                        ops = _suggest_normalizers_from_profile(side.get('key_format_profile'))
                        if not ops or len(side['key_columns']) != 1:
                            continue
                        nk = (canon, side['source_id'], side['schema'], side['table'])
                        if nk not in seen_norm_keys:
                            seen_norm_keys.add(nk)
                            key_normalizations.append(
                                KeyNormalizationBinding(
                                    concept_name=canon,
                                    source_id=side['source_id'],
                                    schema=side['schema'],
                                    table=side['table'],
                                    key_normalizers={side['key_columns'][0]: ops},
                                    reason='deterministic_table_pair_prefix_alignment',
                                )
                            )

    # Fix hard P08 constraint contradictions automatically
    pitfall_resolutions: list[PitfallResolutionDecision] = []
    for p in (matrix.get('pitfalls') or {}).get('pitfalls') or []:
        if p['code'] == 'P08' and p.get('targets'):
            pitfall_resolutions.append(
                PitfallResolutionDecision(
                    code='P08',
                    action='fix_relation_constraints',
                    targets=list(p['targets'][:1]),
                    reason='auto_fix_contradictory_relation_constraints',
                )
            )

    return OntologyMergePlan(
        concept_merges=concept_merges,
        key_normalizations=key_normalizations,
        cross_branch_relations=[],
        pitfall_resolutions=pitfall_resolutions,
        rationale='Deterministic ontology-level merge of cross-branch candidates and shared bridge tables.',
    )


def apply_ontology_merge_plan(
    branches: list[tuple[str, OntologySpec, dict[str, Any]]],
    plan: OntologyMergePlan,
    *,
    name: str = 'UnifiedOntology',
    purpose: str = '',
) -> tuple[OntologySpec, dict[str, Any]]:
    """Step M3 compiler: deterministically compile branch specs + merge plan into one clean OntologySpec."""
    branch_specs: dict[str, OntologySpec] = {bid: spec for bid, spec, _ in branches}
    remap: dict[tuple[str, str], str] = {}
    decision_by_canonical: dict[str, ConceptMergeDecision] = {}

    for dec in plan.concept_merges:
        clean_target = strip_definition_variant(dec.canonical_name)
        decision_by_canonical[clean_target] = dec
        for ref in dec.members:
            remap[(ref.branch_id, ref.concept_name)] = clean_target

    # Default unmentioned concepts to their clean canonical family name (collapsing __def_ suffixes)
    for bid, spec in branch_specs.items():
        for c in spec.concepts:
            if (bid, c.name) not in remap:
                remap[(bid, c.name)] = c.original_type or strip_definition_variant(c.name)

    merged_concepts: OrderedDict[str, OntologyConcept] = OrderedDict()
    purposes: list[str] = []
    evidence_refs: list[str] = []
    prefixes: dict[str, str] = {}

    for bid, spec in branch_specs.items():
        if spec.purpose and spec.purpose not in purposes:
            purposes.append(spec.purpose)
        evidence_refs = _merge_unique(evidence_refs, list(spec.evidence_refs), cap=1024)
        prefixes.update(spec.prefixes)
        for c in spec.concepts:
            target_name = remap[(bid, c.name)][:160]
            dec = decision_by_canonical.get(target_name)
            prev = merged_concepts.get(target_name)
            if prev is None:
                merged_concepts[target_name] = _sanitize_concept_identity(
                    c.model_copy(
                        update={
                            'name': target_name,
                            'concept_id': '',
                            'original_type': None,
                            'display_name': (dec.display_name if dec and dec.display_name else c.display_name)[:160],
                            'key_names': (list(dec.key_names) if dec and dec.key_names else list(c.key_names)),
                            'description': (dec.description if dec and dec.description else c.description)[:4000],
                            'surface_names': _merge_unique(
                                list(dec.surface_names) if dec else [],
                                list(c.surface_names),
                                cap=64,
                            ),
                            'materialization_mode': (
                                dec.materialization_mode if dec else c.materialization_mode
                            ),
                        }
                    )
                )
            else:
                props_map: OrderedDict[str, OntologyProperty] = OrderedDict((p.name, p) for p in prev.properties)
                for p in c.properties:
                    if len(props_map) >= 256:
                        break
                    props_map.setdefault(p.name, p)
                merged_concepts[target_name] = _sanitize_concept_identity(
                    prev.model_copy(
                        update={
                            'display_name': (prev.display_name or c.display_name)[:160],
                            'description': (prev.description or c.description)[:4000],
                            'key_names': prev.key_names or c.key_names,
                            'surface_names': _merge_unique(list(prev.surface_names), list(c.surface_names), cap=64),
                            'extends': _merge_unique(list(prev.extends), list(c.extends), cap=32),
                            'identity_evidence_refs': _merge_unique(
                                list(prev.identity_evidence_refs), list(c.identity_evidence_refs), cap=128
                            ),
                            'properties': list(props_map.values()),
                        }
                    )
                )

    # Build key normalization lookup (canonical_concept, source_id, schema, table) -> key_normalizers
    norm_lookup: dict[tuple[str, str, str, str], dict[str, list[str]]] = {}
    for kn in plan.key_normalizations:
        cname = strip_definition_variant(kn.concept_name)[:160]
        if kn.key_normalizers:
            norm_lookup[(cname, kn.source_id, kn.schema_name, kn.table)] = {
                col: list(ops) for col, ops in kn.key_normalizers.items()
            }

    # Remap & deduplicate relations across branches
    merged_relations: OrderedDict[str, OntologyRelation] = OrderedDict()
    relation_remap: dict[tuple[str, str], str] = {}
    for bid, spec in branch_specs.items():
        for r in spec.relations:
            src = remap.get((bid, r.source_concept), strip_definition_variant(r.source_concept))[:160]
            dst = remap.get((bid, r.target_concept), strip_definition_variant(r.target_concept))[:160]
            if src not in merged_concepts or dst not in merged_concepts:
                continue
            base = (r.original_type or strip_definition_variant(r.name))[:160]
            candidate = base
            existing = merged_relations.get(candidate)
            if existing is not None and (existing.source_concept != src or existing.target_concept != dst):
                disambig = f'{base}__{src}_to_{dst}'
                if len(disambig) > 160 or (
                    disambig in merged_relations
                    and (
                        merged_relations[disambig].source_concept != src
                        or merged_relations[disambig].target_concept != dst
                    )
                ):
                    candidate = _safe_identifier(base, f'{src}_to_{dst}', set(merged_relations.keys()), max_len=160)
                else:
                    candidate = disambig
            relation_remap[(bid, r.name)] = candidate
            prev = merged_relations.get(candidate)
            if prev is None:
                merged_relations[candidate] = r.model_copy(
                    update={
                        'name': candidate,
                        'relation_id': '',
                        'original_type': None,
                        'source_concept': src,
                        'target_concept': dst,
                    }
                )
            else:
                merged_relations[candidate] = prev.model_copy(
                    update={
                        'display_name': (prev.display_name or r.display_name)[:160],
                        'description': (prev.description or r.description)[:4000],
                        'relation_role': prev.relation_role if prev.relation_role != 'auto' else r.relation_role,
                        'hierarchy_orientation': prev.hierarchy_orientation or r.hierarchy_orientation,
                        'allow_self_links': prev.allow_self_links or r.allow_self_links,
                        'acyclic': prev.acyclic and r.acyclic,
                    }
                )

    # Remap & deduplicate physical mappings, applying key_normalizations
    dedup_mappings: list[OntologyMapping] = []
    seen_mapping_keys: set[str] = set()
    dominant_mapping_kind: dict[str, str] = {}
    for bid, spec in branch_specs.items():
        for m in spec.mappings:
            if m.target_kind in {'entity', 'metadata_column'}:
                new_target = remap.get((bid, m.target_id), strip_definition_variant(m.target_id))[:160]
                if new_target not in merged_concepts:
                    continue
                # Prevent mixing row entity mappings with metadata_column mappings on one merged concept
                prev_kind = dominant_mapping_kind.get(new_target)
                if prev_kind is None:
                    dominant_mapping_kind[new_target] = m.mapping_kind
                elif prev_kind != m.mapping_kind:
                    continue
                extra_norms = norm_lookup.get((new_target, m.source_id, m.schema_name, m.table), {})
                combined_norms = {**dict(m.key_normalizers or {}), **extra_norms}
                # Ensure key_columns arity matches canonical concept key_names for row entity mappings
                canon_keys = merged_concepts[new_target].key_names
                if m.target_kind == 'entity' and m.mapping_kind == 'row' and canon_keys and len(m.key_columns) != len(canon_keys):
                    continue
            else:
                new_target = relation_remap.get((bid, m.target_id))
                if not new_target or new_target not in merged_relations:
                    continue
                rel = merged_relations[new_target]
                src_norms = norm_lookup.get((rel.source_concept, m.source_id, m.schema_name, m.table), {})
                tgt_norms = norm_lookup.get((rel.target_concept, m.source_id, m.schema_name, m.table), {})
                combined_norms = {**dict(m.key_normalizers or {}), **src_norms, **tgt_norms}

            updated_payload = m.model_dump(mode='json', by_alias=True)
            updated_payload['target_id'] = new_target
            updated_payload['mapping_id'] = ''
            if combined_norms:
                updated_payload['key_normalizers'] = combined_norms
            try:
                updated = OntologyMapping.model_validate(updated_payload)
            except Exception:
                continue
            mkey = canonical(updated.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
            if mkey not in seen_mapping_keys:
                seen_mapping_keys.add(mkey)
                dedup_mappings.append(updated)

    # Add newly synthesized cross-branch relations
    added_cross_relations: list[str] = []
    for cbr in plan.cross_branch_relations:
        src = strip_definition_variant(cbr.source_concept)
        dst = strip_definition_variant(cbr.target_concept)
        if src not in merged_concepts or dst not in merged_concepts:
            continue
        rname = strip_definition_variant(cbr.name)
        if rname in merged_relations:
            existing = merged_relations[rname]
            if existing.source_concept != src or existing.target_concept != dst:
                rname = f'{rname}__{src}_to_{dst}'
        if rname not in merged_relations:
            merged_relations[rname] = OntologyRelation(
                name=rname,
                display_name=cbr.display_name,
                source_concept=src,
                target_concept=dst,
                description=cbr.description,
                relation_role=cbr.relation_role,
                hierarchy_orientation=cbr.hierarchy_orientation,
                acyclic=cbr.acyclic,
            )
            added_cross_relations.append(rname)
        rm = cbr.mapping
        try:
            om = OntologyMapping(
                target_kind='relation',
                target_id=rname,
                source_id=rm.source_id,
                schema=rm.schema_name,
                table=rm.table,
                mapping_kind='row',
                source_key_columns=list(rm.source_key_columns),
                target_key_columns=list(rm.target_key_columns),
                key_normalizers=dict(rm.key_normalizers or {}),
                source_lookup=rm.source_lookup.model_copy(deep=True) if rm.source_lookup else None,
                target_lookup=rm.target_lookup.model_copy(deep=True) if rm.target_lookup else None,
                equal_endpoints=rm.equal_endpoints,
            )
            mkey = canonical(om.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
            if mkey not in seen_mapping_keys:
                seen_mapping_keys.add(mkey)
                dedup_mappings.append(om)
        except Exception:
            continue

    # Merge rules across branches
    dedup_rules: list[OntologyRule] = []
    seen_rule_keys: set[str] = set()
    for bid, spec in branch_specs.items():
        for rule in spec.rules:
            new_target = rule.target_id
            if new_target:
                new_target = remap.get((bid, new_target), relation_remap.get((bid, new_target), new_target))
            updated_rule = rule.model_copy(update={'target_id': new_target, 'rule_id': ''})
            rkey = canonical(updated_rule.model_dump(mode='json', exclude={'rule_id'}))
            if rkey not in seen_rule_keys:
                seen_rule_keys.add(rkey)
                dedup_rules.append(updated_rule)

    # Apply pitfall resolutions (virtual mode, drop redundant relation, fix relation constraints)
    dropped_relations: set[str] = set()
    virtualized_concepts: list[str] = []
    for res in plan.pitfall_resolutions:
        if res.action == 'set_virtual':
            for t in res.targets:
                clean = strip_definition_variant(t)
                if clean in merged_concepts:
                    merged_concepts[clean] = merged_concepts[clean].model_copy(
                        update={'materialization_mode': 'virtual'}
                    )
                    virtualized_concepts.append(clean)
        elif res.action == 'drop_relation':
            for t in res.targets:
                clean = strip_definition_variant(t)
                if clean in merged_relations:
                    merged_relations.pop(clean, None)
                    dropped_relations.add(clean)
        elif res.action == 'fix_relation_constraints':
            for t in res.targets:
                clean = strip_definition_variant(t)
                rel = merged_relations.get(clean)
                if rel is not None:
                    updates: dict[str, Any] = {}
                    if rel.acyclic and rel.allow_self_links:
                        updates['allow_self_links'] = False
                    if rel.acyclic and rel.is_symmetric:
                        updates['acyclic'] = False
                    if updates:
                        merged_relations[clean] = rel.model_copy(update=updates)

    if dropped_relations:
        dedup_mappings = [
            m for m in dedup_mappings
            if not (m.target_kind == 'relation' and m.target_id in dropped_relations)
        ]

    final_concepts = list(merged_concepts.values())[:512]
    final_concept_names = {c.name for c in final_concepts}
    final_relations = [
        r for r in merged_relations.values()
        if r.source_concept in final_concept_names and r.target_concept in final_concept_names
    ][:512]
    final_relation_names = {r.name for r in final_relations}
    final_mappings = [
        m for m in dedup_mappings
        if (m.target_kind in {'entity', 'metadata_column'} and m.target_id in final_concept_names)
        or (m.target_kind == 'relation' and m.target_id in final_relation_names)
    ][:4096]

    unified = enrich_ontology_display_names(
        OntologySpec(
            name=name[:160] or 'UnifiedOntology',
            purpose=(purpose or ('; '.join(purposes)[:4000] if purposes else ''))[:4000],
            prefixes=dict(list(prefixes.items())[:64]),
            concepts=final_concepts,
            relations=final_relations,
            mappings=final_mappings,
            rules=dedup_rules[:512],
            evidence_refs=evidence_refs[:1024],
            rationale=plan.rationale[:8000],
        )
    )
    post_pitfalls = detect_ontology_pitfalls(unified)
    report = {
        'branches_merged': [bid for bid, _, _ in branches],
        'concepts_input': sum(len(spec.concepts) for _, spec, _ in branches),
        'concepts_output': len(unified.concepts),
        'relations_input': sum(len(spec.relations) for _, spec, _ in branches),
        'relations_output': len(unified.relations),
        'mappings_output': len(unified.mappings),
        'merged_concept_groups': len(plan.concept_merges),
        'key_normalizations_applied': len(plan.key_normalizations),
        'cross_branch_relations_added': added_cross_relations,
        'virtualized_concepts': sorted(set(virtualized_concepts)),
        'dropped_relations': sorted(dropped_relations),
        'post_merge_pitfalls': post_pitfalls['summary'],
    }
    return unified, report
