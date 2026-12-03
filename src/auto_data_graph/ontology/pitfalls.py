"""Deterministic, zero-LLM Ontology Pitfalls Detector (P01–P08).

Runs automatically inside ``ontology_merge`` (feeding structured findings directly
into the Merge Agent) and on-demand via ``GET /api/projects/{pid}/ontology/pitfalls``
for advisory health reporting in the Workbench UI.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import re
from typing import Any

from auto_data_graph.contracts import canonical

from .compiler import strip_definition_variant
from .models import OntologySpec

_TIERED_HIERARCHY_RE = re.compile(
    r'(?:^|_)(?:l|lv|lvl|level)[ _-]?[0-9]+(?:_?(?:to|contains|parent|child|has|of|under)_?(?:l|lv|lvl|level)[ _-]?[0-9]+)?(?:_|$)',
    re.IGNORECASE,
)
_GENERIC_SYNONYMS = frozenset({'实体', '对象', '成员', '数据', '记录', '节点', '表', '字段', 'item', 'member', 'entity', 'node'})


def _damerau_levenshtein(a: str, b: str, *, max_dist: int = 2) -> int:
    """Bounded optimal string alignment distance (fast early exit above max_dist)."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    prev2 = list(range(lb + 1))
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        curr = [i] + [0] * lb
        row_min = i
        ca = a[i - 1]
        for j in range(1, lb + 1):
            cb = b[j - 1]
            cost = 0 if ca == cb else 1
            val = min(
                prev[j] + 1,        # deletion
                curr[j - 1] + 1,    # insertion
                prev[j - 1] + cost, # substitution
            )
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                val = min(val, prev2[j - 2] + 1)  # transposition
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return max_dist + 1
        prev2, prev = prev, curr
    return prev[lb]


def _normalize_stem(name: str) -> str:
    stem = strip_definition_variant(name).strip().lower()
    for suffix in ('_member', '_members', '_item', '_items', '_node', '_entity', '_dim'):
        if stem.endswith(suffix) and len(stem) > len(suffix) + 3:
            stem = stem[:-len(suffix)]
            break
    return stem


def _chinese_terms(concept) -> set[str]:
    terms: set[str] = set()
    for candidate in [concept.display_name, *(concept.surface_names or [])]:
        t = str(candidate or '').strip().lower()
        if len(t) >= 2 and t not in _GENERIC_SYNONYMS and any('\u4e00' <= ch <= '\u9fff' for ch in t):
            terms.add(t)
    return terms


def detect_ontology_pitfalls(
    spec: OntologySpec,
    *,
    derived_stats: dict[str, Any] | None = None,
    dossier_hints: dict[str, Any] | None = None,
    high_cardinality_threshold: int = 2000,
) -> dict[str, Any]:
    """Run deterministic structural & empirical pitfall checks (P01–P08)."""
    pitfalls: list[dict[str, Any]] = []
    concepts_by_name = spec.concept_map()
    entity_counts = (derived_stats or {}).get('entity_counts') or (derived_stats or {}).get('concept_counts') or {}
    dossier_entity_counts = (dossier_hints or {}).get('concept_distinct_keys') or {}

    mappings_by_entity: dict[str, list] = defaultdict(list)
    table_key_owners: dict[tuple[str, str, str, tuple[str, ...], str], list[str]] = defaultdict(list)
    for m in spec.mappings:
        if m.target_kind in {'entity', 'metadata_column'}:
            mappings_by_entity[m.target_id].append(m)
            if m.target_kind == 'entity' and m.key_columns:
                bind_key = (
                    m.source_id,
                    m.schema_name,
                    m.table,
                    tuple(m.key_columns),
                    canonical(m.predicate) if m.predicate else '',
                )
                if m.target_id not in table_key_owners[bind_key]:
                    table_key_owners[bind_key].append(m.target_id)

    # P01: Same physical table + same key_columns mapped to 2+ distinct concepts
    for (sid, sch, tbl, kcols, _pred), owners in sorted(table_key_owners.items()):
        if len(owners) >= 2:
            pitfalls.append({
                'code': 'P01',
                'kind': 'duplicate_table_key_binding',
                'severity': 'error',
                'title': '同表同主键多概念重复映射',
                'detail': f'物理表 {sid}:{sch}.{tbl} 的主键 ({", ".join(kcols)}) 同时绑定到了 {len(owners)} 个概念：{", ".join(owners)}',
                'targets': list(owners),
                'recommendation': '建议在本体层将这些概念归并为单一规范概念，消除重复定义与多份实例节点。',
                'suggested_action': 'merge_concepts',
                'metadata': {'source_id': sid, 'schema': sch, 'table': tbl, 'key_columns': list(kcols)},
            })

    # P03: Unresolved __def_<hash> definition variants
    variant_concept_families: dict[str, list[str]] = defaultdict(list)
    for c in spec.concepts:
        fam = c.original_type or strip_definition_variant(c.name)
        if fam != c.name:
            variant_concept_families[fam].append(c.name)
    variant_relation_families: dict[str, list[str]] = defaultdict(list)
    for r in spec.relations:
        fam = r.original_type or strip_definition_variant(r.name)
        if fam != r.name:
            variant_relation_families[fam].append(r.name)
    if variant_concept_families or variant_relation_families:
        total_vc = sum(len(v) for v in variant_concept_families.values())
        total_vr = sum(len(v) for v in variant_relation_families.values())
        pitfalls.append({
            'code': 'P03',
            'kind': 'unresolved_definition_variants',
            'severity': 'warning',
            'title': '存在未消解的定义变体（__def_*）',
            'detail': f'发现 {total_vc} 个概念变体（{len(variant_concept_families)} 个家族）与 {total_vr} 个关系变体（{len(variant_relation_families)} 个家族）。',
            'targets': sorted(list(variant_concept_families.keys())[:10] + list(variant_relation_families.keys())[:10]),
            'recommendation': '建议合并同名定义变体或在工作流合并节点使用 ontology_merge 在本体层统一契约。',
            'suggested_action': 'consolidate_variants',
            'metadata': {
                'variant_concepts': total_vc,
                'variant_concept_families': len(variant_concept_families),
                'variant_relations': total_vr,
                'variant_relation_families': len(variant_relation_families),
            },
        })

    # P02: Spelling typos or overlapping Chinese synonyms across canonical concepts
    canonical_concepts = [
        c for c in spec.concepts
        if (c.original_type or strip_definition_variant(c.name)) == c.name
    ]
    reported_pairs: set[tuple[str, str]] = set()
    for i in range(len(canonical_concepts)):
        ca = canonical_concepts[i]
        stem_a = _normalize_stem(ca.name)
        zh_a = _chinese_terms(ca)
        for j in range(i + 1, len(canonical_concepts)):
            cb = canonical_concepts[j]
            pair_key = (min(ca.name, cb.name), max(ca.name, cb.name))
            if pair_key in reported_pairs:
                continue
            stem_b = _normalize_stem(cb.name)
            zh_overlap = sorted(zh_a & _chinese_terms(cb))
            edit_dist = (
                _damerau_levenshtein(stem_a, stem_b, max_dist=2)
                if len(stem_a) >= 6 and len(stem_b) >= 6
                else 99
            )
            if edit_dist <= 2 or zh_overlap:
                reported_pairs.add(pair_key)
                reasons = []
                if edit_dist <= 2:
                    reasons.append(f'英文标识拼写极近（编辑距离 {edit_dist}）')
                if zh_overlap:
                    reasons.append(f'共享中文名称/别名（{"、".join(zh_overlap[:3])}）')
                pitfalls.append({
                    'code': 'P02',
                    'kind': 'similar_or_synonym_concepts',
                    'severity': 'warning',
                    'title': '疑似拼写差异或同义概念分裂',
                    'detail': f'概念 {ca.name}（{ca.display_name or ca.name}）与 {cb.name}（{cb.display_name or cb.name}）：{"；".join(reasons)}。',
                    'targets': [ca.name, cb.name],
                    'recommendation': '请核对两者是否表示同一业务概念；若等价，请在本体层合并并收拢物理表映射。',
                    'suggested_action': 'merge_concepts',
                    'metadata': {'edit_distance': edit_dist if edit_dist <= 2 else None, 'shared_chinese': zh_overlap},
                })

    # P04: Dual-style hierarchy (tiered lv1_contains_lv2 AND unified parent_of on same concept family)
    rels_by_concept_family: dict[str, list] = defaultdict(list)
    incident_non_self_rels: Counter[str] = Counter()
    for r in spec.relations:
        src_fam = strip_definition_variant(r.source_concept)
        dst_fam = strip_definition_variant(r.target_concept)
        if src_fam == dst_fam:
            rels_by_concept_family[src_fam].append(r)
        else:
            incident_non_self_rels[r.source_concept] += 1
            incident_non_self_rels[r.target_concept] += 1
            rels_by_concept_family[src_fam].append(r)

    for fam, rels in sorted(rels_by_concept_family.items()):
        tiered = [r for r in rels if _TIERED_HIERARCHY_RE.search(strip_definition_variant(r.name))]
        unified = [
            r for r in rels
            if not _TIERED_HIERARCHY_RE.search(strip_definition_variant(r.name))
            and (
                r.relation_role == 'hierarchy'
                or r.hierarchy_orientation in {'parent_to_child', 'child_to_parent'}
                or 'parent_of' in r.name.lower()
            )
            and strip_definition_variant(r.source_concept) == strip_definition_variant(r.target_concept)
        ]
        if tiered and unified:
            pitfalls.append({
                'code': 'P04',
                'kind': 'redundant_tiered_hierarchy',
                'severity': 'warning',
                'title': '同一层级体系存在分段边与统一父子边双重拆边',
                'detail': (
                    f'概念家族 {fam} 同时存在分段层级关系（{", ".join(r.name for r in tiered[:4])}）'
                    f'与统一上下级关系（{", ".join(r.name for r in unified[:3])}）。'
                ),
                'targets': [r.name for r in tiered[:4]] + [r.name for r in unified[:3]],
                'recommendation': '建议保留单一统一层级关系（如 parent_of），将各相邻层的物理列对合并写入该关系的多个 mappings。',
                'suggested_action': 'deduplicate_hierarchy',
                'metadata': {'concept_family': fam, 'tiered_count': len(tiered), 'unified_count': len(unified)},
            })

    # P05: High-cardinality detail entity with low structural reuse -> virtual candidate
    for c in spec.concepts:
        if c.kind != 'entity' or c.materialization_mode != 'materialized':
            continue
        card = int(entity_counts.get(c.name) or dossier_entity_counts.get(c.name) or 0)
        if card < high_cardinality_threshold:
            continue
        emaps = mappings_by_entity.get(c.name, [])
        distinct_tables = {(m.source_id, m.schema_name, m.table) for m in emaps}
        non_self_deg = incident_non_self_rels.get(c.name, 0)
        if len(distinct_tables) <= 1 and non_self_deg <= 1:
            pitfalls.append({
                'code': 'P05',
                'kind': 'high_cardinality_detail_entity',
                'severity': 'warning',
                'title': '高基数明细表物化膨胀风险',
                'detail': (
                    f'概念 {c.name}（{c.display_name or c.name}）预计或已派生 {card:,} 个实例，'
                    f'仅绑定 {len(distinct_tables)} 张物理表且跨概念关联极少（{non_self_deg} 条）。'
                ),
                'targets': [c.name],
                'recommendation': '若业务仅需通过 SQL 查询明细，建议将该概念设为 materialization_mode: virtual（保留本体与表 Schema，不物化明细行）。',
                'suggested_action': 'set_virtual',
                'metadata': {'cardinality': card, 'tables': len(distinct_tables), 'cross_concept_relations': non_self_deg},
            })

    # P06: Cross-table key format/prefix mismatch hints from branch dossiers
    for hint in (dossier_hints or {}).get('prefix_mismatch_hints') or []:
        cname = str(hint.get('concept') or '')
        if not cname:
            continue
        # Skip if mappings already declare key_normalizers
        emaps = mappings_by_entity.get(cname, [])
        if any(getattr(m, 'key_normalizers', None) for m in emaps):
            continue
        pitfalls.append({
            'code': 'P06',
            'kind': 'cross_table_key_format_mismatch',
            'severity': 'warning',
            'title': '跨表主键前缀或格式不齐预警',
            'detail': str(hint.get('detail') or f'概念 {cname} 跨表主键原始重合率为 0%，但去前缀/空白后高度重合。'),
            'targets': [cname],
            'recommendation': '建议在映射上配置声明式 key_normalizers（如 strip_prefix / strip_leading_zeros / trim）并用 check_reference 实证核验。',
            'suggested_action': 'add_key_normalizer',
            'metadata': dict(hint),
        })

    # P07: Unmapped materialized entity or completely isolated concept
    for c in spec.concepts:
        if c.kind != 'entity':
            continue
        emaps = mappings_by_entity.get(c.name, [])
        has_rel = any(r.source_concept == c.name or r.target_concept == c.name for r in spec.relations)
        if not emaps and c.materialization_mode == 'materialized':
            pitfalls.append({
                'code': 'P07',
                'kind': 'unmapped_or_orphan_concept',
                'severity': 'info',
                'title': '概念缺少物理表列映射',
                'detail': f'概念 {c.name}（{c.display_name or c.name}）当前未绑定任何物理表列映射{"，且无关联关系" if not has_rel else ""}。',
                'targets': [c.name],
                'recommendation': '请补充物理映射，或将其标记为 virtual / 清理冗余概念。',
                'suggested_action': 'review',
                'metadata': {'has_relations': has_rel},
            })

    # P08: Contradictory relation constraints or dangling endpoints
    for r in spec.relations:
        if r.acyclic and r.allow_self_links:
            pitfalls.append({
                'code': 'P08',
                'kind': 'contradictory_relation_constraints',
                'severity': 'error',
                'title': '关系约束自相矛盾（无环与允许自环冲突）',
                'detail': f'关系 {r.name} 同时声明 acyclic: true 与 allow_self_links: true。',
                'targets': [r.name],
                'recommendation': '无环层级关系应将 allow_self_links 设为 false；允许自环时请关闭 acyclic。',
                'suggested_action': 'fix_relation',
                'metadata': {'acyclic': True, 'allow_self_links': True},
            })
        if r.acyclic and r.is_symmetric:
            pitfalls.append({
                'code': 'P08',
                'kind': 'contradictory_relation_constraints',
                'severity': 'error',
                'title': '关系约束自相矛盾（对称关系不可能无环）',
                'detail': f'关系 {r.name} 同时声明 acyclic: true 与 is_symmetric: true。',
                'targets': [r.name],
                'recommendation': '对称关系必然形成长度为 2 的环，请将 acyclic 设为 false。',
                'suggested_action': 'fix_relation',
                'metadata': {'acyclic': True, 'is_symmetric': True},
            })
        missing_eps = [ep for ep in (r.source_concept, r.target_concept) if ep not in concepts_by_name]
        if missing_eps:
            pitfalls.append({
                'code': 'P08',
                'kind': 'contradictory_relation_constraints',
                'severity': 'error',
                'title': '关系端点引用了不存在的概念',
                'detail': f'关系 {r.name} 引用了未定义概念：{", ".join(missing_eps)}。',
                'targets': [r.name, *missing_eps],
                'recommendation': '请补齐缺失概念或修正关系的 source_concept / target_concept。',
                'suggested_action': 'fix_relation',
                'metadata': {'missing_endpoints': missing_eps},
            })

    errors = sum(1 for p in pitfalls if p['severity'] == 'error')
    warnings = sum(1 for p in pitfalls if p['severity'] == 'warning')
    infos = sum(1 for p in pitfalls if p['severity'] == 'info')
    by_code = dict(Counter(p['code'] for p in pitfalls))
    health = 'critical' if errors else ('needs_attention' if warnings else 'healthy')

    return {
        'pitfalls': pitfalls,
        'summary': {
            'total': len(pitfalls),
            'errors': errors,
            'warnings': warnings,
            'infos': infos,
            'by_code': by_code,
            'health': health,
        },
    }
