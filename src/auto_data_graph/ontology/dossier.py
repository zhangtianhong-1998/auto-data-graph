"""Privacy-safe Branch Evidence Dossier for ontology-first parallel workflow merging.

Each parallel extract branch precipitates its candidate OntologySpec alongside a
compact, statistical Evidence Dossier (cardinality, key format/prefix profiles,
truncated SHA-256 key sketches, and unresolved cross-table FK clues) without
requiring full branch-level instance graph materialization.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from auto_data_graph.construction.paths import io_path
from auto_data_graph.runtime.retention import atomic_text
from auto_data_graph.sources.base import TableSpec

from .models import OntologySpec
from .yaml_codec import ontology_from_yaml, ontology_to_yaml

_PREFIX_SPLIT_RE = re.compile(r'^([A-Za-z]{1,12}[_\-.:/])(.+)$')
_SUFFIX_SPLIT_RE = re.compile(r'^(.+)([_\-.:/][A-Za-z0-9]{1,8})$')
_CODE_COL_HINT_RE = re.compile(
    r'(?:^|_)(?:id|code|cd|no|num|key|fk|ref|编码|编号|代码|标识)(?:$|_)',
    re.IGNORECASE,
)


def _hash_token(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]


def _aggressive_strip(raw: str) -> str:
    """Generic strip used only for sketch-level prefix-mismatch discovery."""
    val = raw.strip().upper()
    m = _PREFIX_SPLIT_RE.match(val)
    if m and len(m.group(2)) >= 1:
        val = m.group(2)
    stripped = val.lstrip('0')
    return stripped if stripped else ('0' if val else '')


def _mask_pattern(raw: str) -> str:
    out = []
    for ch in raw[:24]:
        if ch.isdigit():
            out.append('9')
        elif 'a' <= ch <= 'z':
            out.append('a')
        elif 'A' <= ch <= 'Z':
            out.append('A')
        else:
            out.append(ch)
    return ''.join(out)


def summarize_key_values(
    values: list[Any],
    *,
    max_sketch: int = 256,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build privacy-safe format profile & hash sketches from sampled key tuples/scalars."""
    non_null = [v for v in values if v is not None and v != '']
    null_count = len(values) - len(non_null)
    raw_hashes: set[str] = set()
    stripped_hashes: set[str] = set()
    prefixes: Counter[str] = Counter()
    suffixes: Counter[str] = Counter()
    patterns: Counter[str] = Counter()
    lengths: list[int] = []
    leading_zeros = 0
    str_count = 0

    for item in non_null:
        if isinstance(item, (list, tuple)):
            parts = [str(p) for p in item]
            joined = '\x1f'.join(parts)
            raw_hashes.add(_hash_token(joined))
            stripped_hashes.add(_hash_token('\x1f'.join(_aggressive_strip(p) for p in parts)))
            if len(parts) == 1:
                s = parts[0]
            else:
                continue
        else:
            s = str(item)
            raw_hashes.add(_hash_token(s))
            stripped_hashes.add(_hash_token(_aggressive_strip(s)))

        str_count += 1
        trimmed = s.strip()
        lengths.append(len(trimmed))
        pm = _PREFIX_SPLIT_RE.match(trimmed)
        if pm:
            prefixes[pm.group(1)] += 1
        rem = pm.group(2) if pm else trimmed
        if len(rem) > 1 and rem.startswith('0') and rem.isdigit():
            leading_zeros += 1
        sm = _SUFFIX_SPLIT_RE.match(trimmed)
        if sm:
            suffixes[sm.group(2)] += 1
        patterns[_mask_pattern(trimmed)] += 1

    common_prefixes = [
        pfx for pfx, cnt in prefixes.most_common(4)
        if str_count > 0 and cnt / str_count >= 0.5
    ]
    common_suffixes = [
        sfx for sfx, cnt in suffixes.most_common(4)
        if str_count > 0 and cnt / str_count >= 0.5
    ]
    profile = {
        'sample_size': len(values),
        'non_null_count': len(non_null),
        'null_count': null_count,
        'min_len': min(lengths) if lengths else None,
        'max_len': max(lengths) if lengths else None,
        'common_prefixes': common_prefixes,
        'common_suffixes': common_suffixes,
        'has_leading_zeros': bool(str_count > 0 and leading_zeros / str_count >= 0.3),
        'pattern_samples': [pat for pat, _ in patterns.most_common(3)],
    }
    sketch = {
        'raw_hashes': sorted(raw_hashes)[:max_sketch],
        'stripped_hashes': sorted(stripped_hashes)[:max_sketch],
        'raw_distinct_observed': len(raw_hashes),
        'stripped_distinct_observed': len(stripped_hashes),
    }
    return profile, sketch


def _project_distinct_sample(
    adapter,
    table: TableSpec,
    columns: list[str],
    *,
    predicate: dict[str, Any] | None = None,
    limit: int = 2048,
) -> tuple[list[tuple[Any, ...]], bool]:
    """Bounded read-only DISTINCT projection from a single authorized table."""
    rows: list[tuple[Any, ...]] = []
    truncated = False
    stream = adapter.project(table, columns, predicate=predicate, distinct=True, limit=limit + 1)
    try:
        for batch in stream:
            with batch:
                for row in batch:
                    if len(rows) >= limit:
                        truncated = True
                        break
                    rows.append(tuple(row))
            if truncated:
                break
    finally:
        close = getattr(stream, 'close', None)
        if close is not None:
            close()
    return rows, truncated


def build_branch_dossier(
    branch_id: str,
    spec: OntologySpec,
    *,
    adapters: dict[str, Any] | None = None,
    tables: list[TableSpec] | None = None,
    max_sketch: int = 256,
    sample_limit: int = 2048,
    max_link_clues: int = 24,
) -> dict[str, Any]:
    """Build a compact Branch Evidence Dossier for a branch's candidate ontology."""
    adapter_map = dict(adapters or {})
    table_map: dict[tuple[str, str, str], TableSpec] = {
        (t.source_id, t.schema_name, t.name): t for t in (tables or [])
    }

    mappings_by_concept: dict[str, list] = {}
    mapped_tables: set[tuple[str, str, str]] = set()
    used_relation_cols: set[tuple[str, str, str, str]] = set()
    used_entity_key_cols: set[tuple[str, str, str, str]] = set()

    for m in spec.mappings:
        tkey = (m.source_id, m.schema_name, m.table)
        mapped_tables.add(tkey)
        if m.target_kind in {'entity', 'metadata_column'}:
            mappings_by_concept.setdefault(m.target_id, []).append(m)
            for c in m.key_columns:
                used_entity_key_cols.add((*tkey, c))
        elif m.target_kind == 'relation':
            for c in list(m.source_key_columns) + list(m.target_key_columns):
                used_relation_cols.add((*tkey, c))

    concepts_out: list[dict[str, Any]] = []
    entity_primary_by_table: dict[tuple[str, str, str], str] = {}

    for concept in spec.concepts:
        c_maps = mappings_by_concept.get(concept.name, [])
        mapping_entries: list[dict[str, Any]] = []
        max_distinct = 0
        for m in c_maps:
            tkey = (m.source_id, m.schema_name, m.table)
            entity_primary_by_table.setdefault(tkey, concept.name)
            entry: dict[str, Any] = {
                'mapping_id': m.mapping_id,
                'target_kind': m.target_kind,
                'source_id': m.source_id,
                'schema': m.schema_name,
                'table': m.table,
                'key_columns': list(m.key_columns),
                'label_column': m.label_column,
                'key_normalizers': dict(m.key_normalizers or {}),
                'stats': {'distinct_keys': None, 'truncated': False},
                'key_format_profile': None,
                'key_sketch': None,
            }
            adapter = adapter_map.get(m.source_id)
            tspec = table_map.get(tkey)
            if (
                adapter is not None
                and tspec is not None
                and m.target_kind == 'entity'
                and m.key_columns
                and getattr(tspec, 'fact_data_allowed', True)
            ):
                try:
                    rows, truncated = _project_distinct_sample(
                        adapter, tspec, list(m.key_columns), predicate=m.predicate, limit=sample_limit
                    )
                    profile, sketch = summarize_key_values(rows, max_sketch=max_sketch)
                    entry['stats'] = {
                        'distinct_keys': sketch['raw_distinct_observed'],
                        'null_count': profile['null_count'],
                        'truncated': truncated,
                    }
                    entry['key_format_profile'] = profile
                    entry['key_sketch'] = sketch
                    max_distinct = max(max_distinct, int(sketch['raw_distinct_observed']))
                except Exception:
                    pass
            mapping_entries.append(entry)

        concepts_out.append({
            'concept_name': concept.name,
            'display_name': concept.display_name,
            'original_type': concept.original_type,
            'kind': concept.kind,
            'description': concept.description,
            'key_names': list(concept.key_names),
            'surface_names': list(concept.surface_names),
            'materialization_mode': concept.materialization_mode,
            'evidence_refs': list(concept.identity_evidence_refs),
            'estimated_distinct_keys': max_distinct,
            'mappings': mapping_entries,
        })

    # Collect unresolved cross-table FK / dimension clues on mapped tables
    unresolved_link_clues: list[dict[str, Any]] = []
    for tkey in sorted(mapped_tables):
        if len(unresolved_link_clues) >= max_link_clues:
            break
        tspec = table_map.get(tkey)
        adapter = adapter_map.get(tkey[0])
        if tspec is None:
            continue
        owner_concept = entity_primary_by_table.get(tkey)
        if not owner_concept:
            continue
        for col in tspec.columns:
            if len(unresolved_link_clues) >= max_link_clues:
                break
            col_name = col.name
            if (*tkey, col_name) in used_relation_cols or (*tkey, col_name) in used_entity_key_cols:
                continue
            comment = str(getattr(col, 'comment', '') or '')
            if not (_CODE_COL_HINT_RE.search(col_name) or _CODE_COL_HINT_RE.search(comment)):
                continue
            clue: dict[str, Any] = {
                'source_concept': owner_concept,
                'source_id': tkey[0],
                'schema': tkey[1],
                'table': tkey[2],
                'column': col_name,
                'comment': comment[:160],
                'key_format_profile': None,
                'key_sketch': None,
            }
            if adapter is not None and getattr(tspec, 'fact_data_allowed', True):
                try:
                    rows, _ = _project_distinct_sample(adapter, tspec, [col_name], limit=sample_limit)
                    profile, sketch = summarize_key_values(rows, max_sketch=max_sketch)
                    if sketch['raw_distinct_observed'] == 0:
                        continue
                    clue['key_format_profile'] = profile
                    clue['key_sketch'] = sketch
                except Exception:
                    pass
            unresolved_link_clues.append(clue)

    return {
        'format_version': 1,
        'branch_id': branch_id,
        'tables_covered': sorted(f'{sid}:{sch}.{tbl}' for sid, sch, tbl in mapped_tables),
        'concepts': concepts_out,
        'relations': [
            {
                'relation_name': r.name,
                'display_name': r.display_name,
                'source_concept': r.source_concept,
                'target_concept': r.target_concept,
                'relation_role': r.relation_role,
                'hierarchy_orientation': r.hierarchy_orientation,
                'acyclic': r.acyclic,
                'description': r.description,
            }
            for r in spec.relations
        ],
        'unresolved_link_clues': unresolved_link_clues,
    }


def save_branch_dossier(directory: str | Path, spec: OntologySpec, dossier: dict[str, Any]) -> tuple[Path, Path]:
    """Persist branch_ontology.yaml and branch_dossier.json atomically."""
    root = io_path(Path(directory))
    root.mkdir(parents=True, exist_ok=True)
    ont_path = root / 'branch_ontology.yaml'
    dos_path = root / 'branch_dossier.json'
    atomic_text(ont_path, ontology_to_yaml(spec))
    atomic_text(dos_path, json.dumps(dossier, ensure_ascii=False, indent=2))
    return ont_path, dos_path


def load_branch_dossier(directory: str | Path) -> tuple[OntologySpec, dict[str, Any]] | None:
    """Load persisted branch_ontology.yaml and branch_dossier.json if present."""
    root = io_path(Path(directory))
    ont_path = root / 'branch_ontology.yaml'
    dos_path = root / 'branch_dossier.json'
    if not (ont_path.is_file() and dos_path.is_file()):
        return None
    spec = ontology_from_yaml(ont_path.read_text('utf-8'))
    dossier = json.loads(dos_path.read_text('utf-8'))
    return spec, dossier
