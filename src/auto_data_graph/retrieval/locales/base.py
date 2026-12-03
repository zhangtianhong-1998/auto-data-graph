"""Declarative, precompiled LanguagePack loader for domain-agnostic retrieval."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import re
from typing import Any

import yaml

_LOCALES_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class HierarchyQuestionRule:
    pattern: re.Pattern[str]
    term_group: int
    direction_group: int
    children_tokens: frozenset[str]
    kind_group: int


@dataclass(frozen=True)
class LanguagePack:
    temporal_patterns: tuple[re.Pattern[str], ...]
    framing_patterns: tuple[re.Pattern[str], ...]
    drill_triggers: tuple[re.Pattern[str], ...]
    inline_negation_patterns: tuple[re.Pattern[str], ...]
    standalone_negation_patterns: tuple[re.Pattern[str], ...]
    negation_strip_re: re.Pattern[str]
    hierarchy_question_rules: tuple[HierarchyQuestionRule, ...]
    kind_prefix_res: tuple[re.Pattern[str], ...]
    kind_suffix_res: tuple[re.Pattern[str], ...]
    edge_fillers_re: re.Pattern[str]
    trailing_conjunctions: frozenset[str]
    single_char_noise: frozenset[str]
    stopwords: frozenset[str]
    admin_suffix_chars: frozenset[str]
    slice_description_keywords: frozenset[str]
    containment_description_keywords: frozenset[str]
    dimension_alias_groups: tuple[frozenset[str], ...]
    legacy_domain_compat: bool = False

    def is_slice_description(self, desc: str) -> bool:
        folded = (desc or '').casefold()
        return bool(folded and any(kw in folded for kw in self.slice_description_keywords))

    def is_containment_description(self, desc: str) -> bool:
        folded = (desc or '').casefold()
        return bool(folded and any(kw in folded for kw in self.containment_description_keywords))


def _load_yaml(name: str) -> dict[str, Any]:
    path = _LOCALES_DIR / f'{name}.yaml'
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding='utf-8'))
    return data if isinstance(data, dict) else {}


def default_legacy_compat_enabled() -> bool:
    return os.environ.get('AUTO_DATA_GRAPH_LEGACY_DOMAIN_COMPAT', '').strip().lower() in {'1', 'true', 'yes', 'on'}


@lru_cache(maxsize=16)
def get_language_pack(
    locales: tuple[str, ...] = ('zh', 'en'),
    *,
    legacy_domain_compat: bool = False,
) -> LanguagePack:
    """Load and precompile declarative linguistic packs once per (locales, compat) tuple."""
    pack_names = list(locales)
    if legacy_domain_compat:
        pack_names.append('compat_business_analytics')
    docs = [_load_yaml(name) for name in pack_names]

    temporal: list[re.Pattern[str]] = []
    framing: list[re.Pattern[str]] = []
    drill: list[re.Pattern[str]] = []
    inline_neg: list[re.Pattern[str]] = []
    standalone_neg: list[re.Pattern[str]] = []
    neg_strip_parts: list[str] = []
    hier_rules: list[HierarchyQuestionRule] = []
    kind_prefix: list[re.Pattern[str]] = []
    kind_suffix: list[re.Pattern[str]] = []
    edge_prefix_parts: list[str] = []
    edge_suffix_parts: list[str] = []
    trailing_conj: set[str] = set()
    single_noise: set[str] = set()
    stopwords: set[str] = set()
    admin_suffix: set[str] = set()
    slice_kw: set[str] = set()
    contain_kw: set[str] = set()
    dim_groups: list[frozenset[str]] = []

    for doc in docs:
        for pat in doc.get('temporal_patterns') or ():
            temporal.append(re.compile(pat, re.I))
        for pat in doc.get('framing_patterns') or ():
            framing.append(re.compile(pat, re.I))
        for pat in doc.get('drill_triggers') or ():
            drill.append(re.compile(pat, re.I))
        for pat in doc.get('inline_negation_patterns') or ():
            inline_neg.append(re.compile(pat, re.I))
        for pat in doc.get('standalone_negation_patterns') or ():
            standalone_neg.append(re.compile(pat, re.I))
        if doc.get('negation_strip_prefix'):
            neg_strip_parts.append(f"^(?:{doc['negation_strip_prefix']})")
        if doc.get('negation_strip_suffix'):
            neg_strip_parts.append(f"(?:{doc['negation_strip_suffix']})$")
        for rule in doc.get('hierarchy_question_patterns') or ():
            tok = str(rule.get('children_token') or 'children')
            children_toks = frozenset({tok.casefold(), 'subordinates'}) if tok == 'children' else frozenset({tok.casefold()})
            hier_rules.append(HierarchyQuestionRule(
                pattern=re.compile(rule['pattern'], re.I),
                term_group=int(rule['term_group']),
                direction_group=int(rule['direction_group']),
                children_tokens=children_toks,
                kind_group=int(rule.get('kind_group') or 0),
            ))
        if doc.get('kind_prefix_strip'):
            kind_prefix.append(re.compile(doc['kind_prefix_strip'], re.I))
        if doc.get('kind_suffix_strip'):
            kind_suffix.append(re.compile(doc['kind_suffix_strip'], re.I))
        if doc.get('edge_fillers_prefix'):
            edge_prefix_parts.append(f"^(?:{doc['edge_fillers_prefix']})")
        if doc.get('edge_fillers_suffix'):
            edge_suffix_parts.append(f"(?:{doc['edge_fillers_suffix']})$")
        trailing_conj.update(str(x) for x in (doc.get('trailing_conjunctions') or ()))
        single_noise.update(str(x) for x in (doc.get('single_char_noise') or ()))
        stopwords.update(str(x).casefold() for x in (doc.get('stopwords') or ()))
        admin_suffix.update(str(x) for x in (doc.get('admin_suffix_chars') or ()))
        slice_kw.update(str(x).casefold() for x in (doc.get('slice_description_keywords') or ()))
        contain_kw.update(str(x).casefold() for x in (doc.get('containment_description_keywords') or ()))
        for grp in doc.get('dimension_alias_groups') or ():
            if grp:
                dim_groups.append(frozenset(str(x).casefold() for x in grp))

    neg_strip_re = re.compile('|'.join(neg_strip_parts) if neg_strip_parts else r'(?!x)x', re.I)
    edge_parts = [*edge_prefix_parts, *edge_suffix_parts]
    edge_fillers_re = re.compile('|'.join(edge_parts) if edge_parts else r'(?!x)x', re.I)

    return LanguagePack(
        temporal_patterns=tuple(temporal),
        framing_patterns=tuple(framing),
        drill_triggers=tuple(drill),
        inline_negation_patterns=tuple(inline_neg),
        standalone_negation_patterns=tuple(standalone_neg),
        negation_strip_re=neg_strip_re,
        hierarchy_question_rules=tuple(hier_rules),
        kind_prefix_res=tuple(kind_prefix),
        kind_suffix_res=tuple(kind_suffix),
        edge_fillers_re=edge_fillers_re,
        trailing_conjunctions=frozenset(trailing_conj),
        single_char_noise=frozenset(single_noise),
        stopwords=frozenset(stopwords),
        admin_suffix_chars=frozenset(admin_suffix),
        slice_description_keywords=frozenset(slice_kw),
        containment_description_keywords=frozenset(contain_kw),
        dimension_alias_groups=tuple(dim_groups),
        legacy_domain_compat=legacy_domain_compat,
    )
