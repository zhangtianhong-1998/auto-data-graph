"""Deterministic bridge between GraphDraft/published graphs and OntologySpec.

Handles:
1. Consolidating 1..N GraphDrafts (and/or published graph definitions) into a
   single unified, deduplicated OntologySpec.
2. Compiling an OntologySpec back into a GraphDraft for zero-LLM deterministic
   materialization via execute_draft.
3. Computing identity-contract diffs between two ontology versions so existing
   human_identity decisions can be safely preserved or explicitly invalidated.
"""
from __future__ import annotations

from collections import OrderedDict
import re
from typing import Any, Sequence

from auto_data_graph.construction.models import (
    COLUMN_IDENTITY_NAMES,
    ApplicabilityMapping,
    ColumnEndpoint,
    EndpointLookup,
    EntityDefinition,
    EntityMapping,
    GraphDraft,
    MetadataColumnMapping,
    RelationDefinition,
    RelationMapping,
)
from auto_data_graph.contracts import canonical

from .models import (
    OntologyConcept,
    OntologyMapping,
    OntologyProperty,
    OntologyRelation,
    OntologySpec,
)

_DEF_VARIANT_RE = re.compile(r'__def_[0-9a-f]{8,}$', re.I)
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_GENERIC_ZH_TERMS = frozenset({'产品', '行业', '客户', '市场', '地区', '区域', '指标', '组织', '成员', '维度', '分类'})


def strip_definition_variant(name: str) -> str:
    """Strip `__def_<hex>` variant suffix to recover the canonical family name."""
    return _DEF_VARIANT_RE.sub('', str(name or '').strip())


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text or ''))


def _lead_chinese_clause(description: str) -> str:
    """Extract a clean short Chinese concept label from the leading clause of a description."""
    text = (description or '').strip()
    if not text or not _has_cjk(text):
        return ''
    head = re.split(r'[（(。，,：:；;。\n]', text, maxsplit=1)[0].strip()
    head = re.sub(r'(?:维度)?成员$', '', head).strip()
    head = re.sub(r'维度$', '', head).strip()
    if 1 <= len(head) <= 18 and _has_cjk(head):
        return head
    return ''


def _display_schema_map(display_schema: dict[str, Any] | None, category: str) -> dict[str, str]:
    if not isinstance(display_schema, dict):
        return {}
    out: dict[str, str] = {}
    for item in display_schema.get(category) or []:
        if isinstance(item, dict) and item.get('name') and item.get('display_label'):
            out[str(item['name'])] = str(item['display_label']).strip()
    return out


def derive_concept_display_name(
    name: str,
    *,
    display_name: str = '',
    surface_names: Sequence[str] = (),
    description: str = '',
    display_schema: dict[str, Any] | None = None,
) -> str:
    """Choose a concise Chinese business display name for an ontology concept."""
    if display_name and display_name.strip():
        return display_name.strip()
    family = strip_definition_variant(name)
    schema_map = _display_schema_map(display_schema, 'entity_types')
    if name in schema_map and _has_cjk(schema_map[name]):
        return schema_map[name]
    if family in schema_map and _has_cjk(schema_map[family]):
        return schema_map[family]
    if _has_cjk(family):
        return family

    # Prefer a specific Chinese term from surface_names (avoiding overly generic 2-char words when richer terms exist).
    cjk_surfaces = [s.strip() for s in surface_names if isinstance(s, str) and s.strip() and _has_cjk(s)]
    if cjk_surfaces:
        specific = [s for s in cjk_surfaces if s not in _GENERIC_ZH_TERMS and 2 <= len(s) <= 14]
        pool = specific or [s for s in cjk_surfaces if len(s) <= 16] or cjk_surfaces
        # Prefer moderate specificity (3-8 chars) cleanly without noisy suffixes like "成员"/"编码".
        def _rank(term: str) -> tuple[int, int, str]:
            noisy = 1 if term.endswith(('编码', '维度', '成员', '树节点')) else 0
            length_penalty = 0 if 2 <= len(term) <= 8 else abs(len(term) - 5)
            return (noisy, length_penalty, term)
        return sorted(pool, key=_rank)[0]

    lead = _lead_chinese_clause(description)
    if lead:
        return lead
    return family


def derive_relation_display_name(
    name: str,
    *,
    source_label: str,
    target_label: str,
    display_name: str = '',
    relation_role: str = 'auto',
    hierarchy_orientation: str | None = None,
    description: str = '',
    display_schema: dict[str, Any] | None = None,
) -> str:
    """Choose a concise Chinese business display name for an ontology relation."""
    if display_name and display_name.strip():
        return display_name.strip()
    family = strip_definition_variant(name)
    schema_map = _display_schema_map(display_schema, 'relations')
    if name in schema_map and _has_cjk(schema_map[name]):
        return schema_map[name]
    if family in schema_map and _has_cjk(schema_map[family]):
        return schema_map[family]
    if _has_cjk(family):
        return family

    lower = family.lower()
    if relation_role == 'hierarchy' or 'parent_of' in lower:
        if source_label == target_label:
            return '下属层级' if hierarchy_orientation == 'child_to_parent' else '上级包含'
        return f'下辖{target_label}' if hierarchy_orientation != 'child_to_parent' else f'归属{target_label}'
    if relation_role == 'containment' or '_contains_' in lower:
        return f'包含{target_label}'
    if relation_role == 'dimension_slice' or '_sliced_by_' in lower:
        return f'按{target_label}切片'
    if relation_role == 'reference' or 'measure' in lower:
        if 'measure' in lower or '度量' in target_label or '口径' in target_label:
            return '使用度量口径'
        return f'引用{target_label}'
    if 'observed_in' in lower or 'period' in lower:
        return f'观测于{target_label}'

    lead = _lead_chinese_clause(description)
    if lead and len(lead) <= 12:
        return lead
    return f'关联{target_label}'


def enrich_ontology_display_names(
    spec: OntologySpec,
    *,
    display_schema: dict[str, Any] | None = None,
) -> OntologySpec:
    """Populate missing Chinese display_name & original_type across an OntologySpec."""
    concepts_out: list[OntologyConcept] = []
    label_by_concept: dict[str, str] = {}
    for c in spec.concepts:
        family = c.original_type or strip_definition_variant(c.name)
        dname = derive_concept_display_name(
            c.name,
            display_name=c.display_name,
            surface_names=c.surface_names,
            description=c.description,
            display_schema=display_schema,
        )
        label_by_concept[c.name] = dname
        concepts_out.append(
            c.model_copy(
                update={
                    'display_name': dname,
                    'original_type': family if family != c.name else c.original_type,
                }
            )
        )

    relations_out: list[OntologyRelation] = []
    for r in spec.relations:
        family = r.original_type or strip_definition_variant(r.name)
        src_lbl = label_by_concept.get(r.source_concept, strip_definition_variant(r.source_concept))
        tgt_lbl = label_by_concept.get(r.target_concept, strip_definition_variant(r.target_concept))
        dname = derive_relation_display_name(
            r.name,
            source_label=src_lbl,
            target_label=tgt_lbl,
            display_name=r.display_name,
            relation_role=r.relation_role,
            hierarchy_orientation=r.hierarchy_orientation,
            description=r.description,
            display_schema=display_schema,
        )
        relations_out.append(
            r.model_copy(
                update={
                    'display_name': dname,
                    'original_type': family if family != r.name else r.original_type,
                }
            )
        )
    return spec.model_copy(update={'concepts': concepts_out, 'relations': relations_out})


def build_display_schema(spec: OntologySpec) -> dict[str, Any]:
    """Build a Workbench-compatible display_schema payload from an OntologySpec."""
    enriched = enrich_ontology_display_names(spec)
    entity_types = [
        {
            'name': c.name,
            'display_label': c.display_name or strip_definition_variant(c.name),
            'description': c.description,
        }
        for c in enriched.concepts
    ]
    relations = [
        {
            'name': r.name,
            'display_label': r.display_name or strip_definition_variant(r.name),
            'description': r.description,
        }
        for r in enriched.relations
    ]
    properties: list[dict[str, Any]] = []
    seen_props: set[str] = set()
    for c in enriched.concepts:
        for p in c.properties:
            if p.display_name and p.name not in seen_props:
                seen_props.add(p.name)
                properties.append({'name': p.name, 'display_label': p.display_name, 'description': p.description})
    return {'entity_types': entity_types, 'relations': relations, 'properties': properties}


def _merge_unique(left: list[str], right: list[str]) -> list[str]:
    seen = set(left)
    merged = list(left)
    for item in right:
        if item not in seen:
            seen.add(item)
            merged.append(item)
    return merged


def _ensure_property(
    props: OrderedDict[str, OntologyProperty],
    name: str,
    *,
    datatype: str = 'String',
    is_label: bool = False,
    is_alias: bool = False,
    is_identity_qualifier: bool = False,
    qualifier_role: str | None = None,
) -> None:
    existing = props.get(name)
    if existing is None:
        props[name] = OntologyProperty(
            name=name,
            datatype=datatype,
            is_label=is_label,
            is_alias=is_alias,
            is_identity_qualifier=is_identity_qualifier,
            qualifier_role=qualifier_role,
        )
    else:
        if is_label:
            existing.is_label = True
        if is_alias:
            existing.is_alias = True
        if is_identity_qualifier:
            existing.is_identity_qualifier = True
            if qualifier_role and not existing.qualifier_role:
                existing.qualifier_role = qualifier_role


def ontology_from_drafts(
    drafts: Sequence[GraphDraft | dict[str, Any]],
    *,
    name: str = 'ProjectOntology',
    description: str = '',
    purpose: str = '',
    prefixes: dict[str, str] | None = None,
) -> OntologySpec:
    """Consolidate one or more GraphDrafts into a unified OntologySpec."""
    parsed = [d if isinstance(d, GraphDraft) else GraphDraft.model_validate(d) for d in drafts]

    concepts: OrderedDict[str, dict[str, Any]] = OrderedDict()
    relations: OrderedDict[str, dict[str, Any]] = OrderedDict()
    mappings: list[OntologyMapping] = []
    seen_mapping_keys: set[str] = set()
    evidence_refs: list[str] = []
    rationales: list[str] = []
    purposes: list[str] = []

    for draft in parsed:
        if draft.purpose and draft.purpose not in purposes:
            purposes.append(draft.purpose)
        if draft.rationale and draft.rationale not in rationales:
            rationales.append(draft.rationale)
        evidence_refs = _merge_unique(evidence_refs, list(draft.evidence_refs))

        for entity in draft.entities:
            entry = concepts.get(entity.type)
            if entry is None:
                entry = {
                    'name': entity.type,
                    'display_name': str(getattr(entity, 'display_name', '') or ''),
                    'description': entity.description,
                    'key_names': list(entity.key_names),
                    'identity_scope': entity.identity_scope,
                    'identity_domain': entity.identity_domain,
                    'identity_context_keys': list(entity.identity_context_keys),
                    'identity_evidence_refs': list(entity.identity_evidence_refs),
                    'identity_explanations': list(entity.identity_explanations),
                    'surface_names': list(entity.surface_names),
                    'display_mode': entity.display_mode,
                    'props': OrderedDict(),
                }
                concepts[entity.type] = entry
            else:
                if not entry.get('display_name') and getattr(entity, 'display_name', ''):
                    entry['display_name'] = str(getattr(entity, 'display_name', ''))
                if not entry['description'] and entity.description:
                    entry['description'] = entity.description
                if entry['identity_scope'] == 'unknown' and entity.identity_scope != 'unknown':
                    entry['identity_scope'] = entity.identity_scope
                    entry['identity_domain'] = entity.identity_domain
                    entry['identity_context_keys'] = list(entity.identity_context_keys)
                entry['identity_evidence_refs'] = _merge_unique(
                    entry['identity_evidence_refs'], list(entity.identity_evidence_refs)
                )
                entry['surface_names'] = _merge_unique(entry['surface_names'], list(entity.surface_names))
                if entity.identity_explanations:
                    existing_exp = {canonical(e.model_dump(mode='json')) for e in entry['identity_explanations']}
                    for exp in entity.identity_explanations:
                        tok = canonical(exp.model_dump(mode='json'))
                        if tok not in existing_exp:
                            existing_exp.add(tok)
                            entry['identity_explanations'].append(exp)

            props: OrderedDict[str, OntologyProperty] = entry['props']
            for m in entity.mappings:
                if isinstance(m, MetadataColumnMapping):
                    om = OntologyMapping(
                        target_kind='metadata_column',
                        target_id=entity.type,
                        source_id=m.source_id,
                        schema=m.schema_name,
                        table=m.table,
                        mapping_kind='metadata_column',
                        column=m.column,
                        label=m.label,
                        aliases=list(m.aliases),
                        semantic_annotations=dict(m.semantic_annotations),
                        evidence_refs=list(m.evidence_refs),
                    )
                else:
                    if m.label_column:
                        _ensure_property(props, 'label', is_label=True)
                    if m.english_name_column:
                        _ensure_property(props, 'english_name')
                    if m.description_column:
                        _ensure_property(props, 'description')
                    if m.alias_columns:
                        _ensure_property(props, 'aliases', is_alias=True)
                    for pname in (*m.properties.keys(), *m.constant_properties.keys()):
                        qrole = m.identity_qualifiers.get(pname)
                        _ensure_property(
                            props,
                            pname,
                            is_identity_qualifier=bool(qrole),
                            qualifier_role=qrole,
                        )
                    om = OntologyMapping(
                        target_kind='entity',
                        target_id=entity.type,
                        source_id=m.source_id,
                        schema=m.schema_name,
                        table=m.table,
                        mapping_kind='row',
                        predicate=m.predicate,
                        key_columns=list(m.key_columns),
                        label_column=m.label_column,
                        english_name_column=m.english_name_column,
                        description_column=m.description_column,
                        alias_columns=list(m.alias_columns),
                        display_columns=dict(m.display_columns),
                        properties_map=dict(m.properties),
                        constant_properties=dict(m.constant_properties),
                        identity_qualifiers=dict(m.identity_qualifiers),
                        hierarchy_position_roles=dict(m.hierarchy_position_roles),
                        context_columns=list(m.context_columns),
                        key_normalizers={k: list(v) for k, v in (m.key_normalizers or {}).items()},
                        business_context=m.business_context.model_copy(deep=True),
                    )
                mkey = canonical(om.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
                if mkey not in seen_mapping_keys:
                    seen_mapping_keys.add(mkey)
                    mappings.append(om)

        for rel in draft.relations:
            # Ensure referenced inherited entity types also exist as concepts
            for endpoint_type in (rel.source_type, rel.target_type):
                if endpoint_type not in concepts:
                    concepts[endpoint_type] = {
                        'name': endpoint_type,
                        'description': '',
                        'key_names': ['id'],
                        'identity_scope': 'unknown',
                        'identity_domain': None,
                        'identity_context_keys': [],
                        'identity_evidence_refs': [],
                        'identity_explanations': [],
                        'surface_names': [],
                        'display_mode': 'auto',
                        'props': OrderedDict(),
                    }
            rentry = relations.get(rel.type)
            if rentry is None:
                relations[rel.type] = {
                    'name': rel.type,
                    'display_name': str(getattr(rel, 'display_name', '') or ''),
                    'source_concept': rel.source_type,
                    'target_concept': rel.target_type,
                    'description': rel.description,
                    'relation_role': rel.relation_role,
                    'hierarchy_orientation': rel.hierarchy_orientation,
                    'allow_self_links': rel.allow_self_links,
                    'acyclic': rel.acyclic,
                    'verbalizes': [f'{{{rel.source_type}}} {rel.type} {{{rel.target_type}}}'],
                }
            else:
                if not rentry.get('display_name') and getattr(rel, 'display_name', ''):
                    rentry['display_name'] = str(getattr(rel, 'display_name', ''))
                if not rentry['description'] and rel.description:
                    rentry['description'] = rel.description
                if rentry['relation_role'] == 'auto' and rel.relation_role != 'auto':
                    rentry['relation_role'] = rel.relation_role
                if rentry['hierarchy_orientation'] is None and rel.hierarchy_orientation is not None:
                    rentry['hierarchy_orientation'] = rel.hierarchy_orientation
                rentry['allow_self_links'] = rentry['allow_self_links'] or rel.allow_self_links
                rentry['acyclic'] = rentry['acyclic'] and rel.acyclic

            for rm in rel.mappings:
                om = OntologyMapping(
                    target_kind='relation',
                    target_id=rel.type,
                    source_id=rm.source_id,
                    schema=rm.schema_name,
                    table=rm.table,
                    mapping_kind='row',
                    predicate=rm.predicate,
                    properties_map=dict(rm.properties),
                    constant_properties=dict(rm.constant_properties),
                    hierarchy_position_roles=dict(rm.hierarchy_position_roles),
                    context_columns=list(rm.context_columns),
                    key_normalizers={k: list(v) for k, v in (rm.key_normalizers or {}).items()},
                    business_context=rm.business_context.model_copy(deep=True),
                    source_key_columns=list(rm.source_key_columns),
                    target_key_columns=list(rm.target_key_columns),
                    source_metadata=rm.source_metadata.model_copy(deep=True) if rm.source_metadata else None,
                    target_metadata=rm.target_metadata.model_copy(deep=True) if rm.target_metadata else None,
                    metadata_basis=rm.metadata_basis,
                    source_lookup=rm.source_lookup.model_copy(deep=True) if rm.source_lookup else None,
                    target_lookup=rm.target_lookup.model_copy(deep=True) if rm.target_lookup else None,
                    equal_endpoints=rm.equal_endpoints,
                )
                mkey = canonical(om.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
                if mkey not in seen_mapping_keys:
                    seen_mapping_keys.add(mkey)
                    mappings.append(om)

    concept_models = [
        OntologyConcept(
            name=c['name'],
            display_name=c.get('display_name', ''),
            original_type=strip_definition_variant(c['name']) if strip_definition_variant(c['name']) != c['name'] else None,
            kind='entity',
            description=c['description'],
            key_names=c['key_names'],
            identity_scope=c['identity_scope'],
            identity_domain=c['identity_domain'],
            identity_context_keys=c['identity_context_keys'],
            identity_evidence_refs=c['identity_evidence_refs'],
            identity_explanations=c['identity_explanations'],
            surface_names=c['surface_names'],
            display_mode=c['display_mode'],
            properties=list(c['props'].values()),
        )
        for c in concepts.values()
    ]
    relation_models = [
        OntologyRelation(
            name=r['name'],
            display_name=r.get('display_name', ''),
            original_type=strip_definition_variant(r['name']) if strip_definition_variant(r['name']) != r['name'] else None,
            source_concept=r['source_concept'],
            target_concept=r['target_concept'],
            description=r['description'],
            relation_role=r['relation_role'],
            hierarchy_orientation=r['hierarchy_orientation'],
            verbalizes=r['verbalizes'],
            allow_self_links=r['allow_self_links'],
            acyclic=r['acyclic'],
        )
        for r in relations.values()
    ]

    spec = OntologySpec(
        name=name,
        description=description,
        purpose=purpose or ('; '.join(purposes)[:4000] if purposes else ''),
        prefixes=dict(prefixes or {}),
        concepts=concept_models,
        relations=relation_models,
        mappings=mappings,
        evidence_refs=evidence_refs,
        rationale='\n'.join(rationales)[:8000] if rationales else '',
    )
    return enrich_ontology_display_names(spec)


def _safe_business_context(raw: Any) -> ApplicabilityMapping:
    if isinstance(raw, ApplicabilityMapping):
        return raw.model_copy(deep=True)
    if isinstance(raw, dict):
        try:
            return ApplicabilityMapping.model_validate(raw)
        except Exception:
            pass
    return ApplicabilityMapping()


def _safe_lookup(raw: Any) -> EndpointLookup | None:
    if isinstance(raw, EndpointLookup):
        return raw.model_copy(deep=True)
    if isinstance(raw, dict):
        try:
            return EndpointLookup.model_validate(raw)
        except Exception:
            pass
    return None


def _safe_column_endpoint(raw: Any) -> ColumnEndpoint | None:
    if isinstance(raw, ColumnEndpoint):
        return raw.model_copy(deep=True)
    if isinstance(raw, dict):
        try:
            return ColumnEndpoint.model_validate(raw)
        except Exception:
            pass
    return None


def _extract_mappings_and_props_from_graph(
    graph: dict[str, Any],
    concepts_by_name: dict[str, OntologyConcept],
    relations_by_name: dict[str, OntologyRelation],
    existing_mappings: list[OntologyMapping],
) -> tuple[dict[str, OrderedDict[str, OntologyProperty]], list[OntologyMapping]]:
    """Reconstruct verified physical mappings & properties from published node/edge supports.

    Parallel workflow publications store merged definitions + Parquet nodes/edges
    without copying per-unit manifest drafts. Reading support provenance ensures
    ontology_mapping and ontology_property are never empty on merged graphs.
    """
    props_by_concept: dict[str, OrderedDict[str, OntologyProperty]] = {
        cname: OrderedDict((p.name, p.model_copy(deep=True)) for p in concept.properties)
        for cname, concept in concepts_by_name.items()
    }
    mappings = list(existing_mappings)
    seen_mapping_keys: set[str] = {
        canonical(m.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
        for m in mappings
    }

    for node in graph.get('nodes') or []:
        if not isinstance(node, dict):
            continue
        ntype = str(node.get('type') or '').strip()
        if ntype not in concepts_by_name:
            continue
        props = props_by_concept[ntype]
        is_col_node = node.get('identity_origin') == 'physical_column'

        if is_col_node:
            ident = node.get('identity') if isinstance(node.get('identity'), dict) else {}
            sid = str(ident.get('source_id') or '').strip()
            sch = str(ident.get('schema') or 'public').strip() or 'public'
            tbl = str(ident.get('table') or '').strip()
            col = str(ident.get('column') or '').strip()
            if sid and tbl and col:
                try:
                    om = OntologyMapping(
                        target_kind='metadata_column',
                        target_id=ntype,
                        source_id=sid,
                        schema=sch,
                        table=tbl,
                        mapping_kind='metadata_column',
                        column=col,
                        label=str(node.get('display_label') or node.get('label') or '') or None,
                        aliases=[str(a) for a in (node.get('aliases') or []) if a][:32],
                    )
                    mkey = canonical(om.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
                    if mkey not in seen_mapping_keys:
                        seen_mapping_keys.add(mkey)
                        mappings.append(om)
                except Exception:
                    pass
            continue

        for sup in node.get('supports') or []:
            if not isinstance(sup, dict):
                continue
            prov = sup.get('provenance')
            if not isinstance(prov, dict):
                continue
            src = prov.get('source') if isinstance(prov.get('source'), dict) else {}
            sid = str(src.get('source_id') or '').strip()
            sch = str(src.get('schema') or 'public').strip() or 'public'
            tbl = str(src.get('table') or '').strip()
            key_cols = [str(c) for c in (prov.get('key_columns') or []) if isinstance(c, str) and c]
            if not (sid and tbl and key_cols):
                continue

            prop_cols = {
                str(k): str(v)
                for k, v in (prov.get('property_columns') or {}).items()
                if isinstance(k, str) and isinstance(v, str) and k and v
            }
            const_props = {
                str(k): v
                for k, v in (prov.get('constant_properties') or {}).items()
                if isinstance(k, str) and isinstance(v, (str, int, float, bool)) and k
            }
            id_quals = {
                str(k): str(v)
                for k, v in (prov.get('identity_qualifiers') or {}).items()
                if isinstance(k, str) and isinstance(v, str) and k and v
            }
            label_col = prov.get('label_column') if isinstance(prov.get('label_column'), str) else None
            en_col = prov.get('english_name_column') if isinstance(prov.get('english_name_column'), str) else None
            desc_col = prov.get('description_column') if isinstance(prov.get('description_column'), str) else None
            alias_cols = [str(c) for c in (prov.get('alias_columns') or []) if isinstance(c, str) and c]
            display_cols = {
                str(k): str(v)
                for k, v in (prov.get('display_columns') or {}).items()
                if isinstance(k, str) and isinstance(v, str) and k and v
            }

            if label_col:
                _ensure_property(props, 'label', is_label=True)
            if en_col:
                _ensure_property(props, 'english_name')
            if desc_col:
                _ensure_property(props, 'description')
            if alias_cols:
                _ensure_property(props, 'aliases', is_alias=True)
            for pname in (*prop_cols.keys(), *const_props.keys()):
                qrole = id_quals.get(pname)
                _ensure_property(props, pname, is_identity_qualifier=bool(qrole), qualifier_role=qrole)

            try:
                om = OntologyMapping(
                    target_kind='entity',
                    target_id=ntype,
                    source_id=sid,
                    schema=sch,
                    table=tbl,
                    mapping_kind='row',
                    predicate=prov.get('predicate') if isinstance(prov.get('predicate'), dict) else None,
                    key_columns=key_cols,
                    label_column=label_col,
                    english_name_column=en_col,
                    description_column=desc_col,
                    alias_columns=alias_cols,
                    display_columns=display_cols,
                    properties_map=prop_cols,
                    constant_properties=const_props,
                    identity_qualifiers=id_quals,
                    hierarchy_position_roles={
                        str(k): v
                        for k, v in (prov.get('hierarchy_position_roles') or {}).items()
                        if v in {'node', 'source', 'target', 'parent', 'child'}
                    },
                    context_columns=[str(c) for c in (prov.get('context_columns') or []) if isinstance(c, str) and c],
                    key_normalizers=dict(prov.get('key_normalizers') or {}) if isinstance(prov.get('key_normalizers'), dict) else {},
                    business_context=_safe_business_context(prov.get('business_context_mapping')),
                )
            except Exception:
                continue
            mkey = canonical(om.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
            if mkey not in seen_mapping_keys:
                seen_mapping_keys.add(mkey)
                mappings.append(om)

    for edge in graph.get('edges') or []:
        if not isinstance(edge, dict):
            continue
        rtype = str(edge.get('type') or '').strip()
        if rtype not in relations_by_name:
            continue
        for sup in edge.get('supports') or []:
            if not isinstance(sup, dict):
                continue
            prov = sup.get('provenance')
            if not isinstance(prov, dict):
                continue
            src = prov.get('source') if isinstance(prov.get('source'), dict) else {}
            sid = str(src.get('source_id') or '').strip()
            sch = str(src.get('schema') or 'public').strip() or 'public'
            tbl = str(src.get('table') or '').strip()
            if not (sid and tbl):
                continue
            src_keys = [str(c) for c in (prov.get('source_key_columns') or []) if isinstance(c, str) and c]
            tgt_keys = [str(c) for c in (prov.get('target_key_columns') or []) if isinstance(c, str) and c]
            meta_ep = prov.get('metadata_endpoint') if isinstance(prov.get('metadata_endpoint'), dict) else None
            src_meta = None
            tgt_meta = None
            meta_basis = None
            if meta_ep:
                col_ep = _safe_column_endpoint(meta_ep.get('column'))
                if meta_ep.get('endpoint') == 'source':
                    src_meta = col_ep
                elif meta_ep.get('endpoint') == 'target':
                    tgt_meta = col_ep
                if meta_ep.get('basis') in {'schema_applies_to_rows', 'observed_non_null'}:
                    meta_basis = meta_ep['basis']
            if not (src_keys or src_meta) or not (tgt_keys or tgt_meta):
                continue

            prop_cols = {
                str(k): str(v)
                for k, v in (prov.get('property_columns') or {}).items()
                if isinstance(k, str) and isinstance(v, str) and k and v
            }
            const_props = {
                str(k): v
                for k, v in (prov.get('constant_properties') or {}).items()
                if isinstance(k, str) and isinstance(v, (str, int, float, bool)) and k
            }
            try:
                om = OntologyMapping(
                    target_kind='relation',
                    target_id=rtype,
                    source_id=sid,
                    schema=sch,
                    table=tbl,
                    mapping_kind='row',
                    predicate=prov.get('predicate') if isinstance(prov.get('predicate'), dict) else None,
                    properties_map=prop_cols,
                    constant_properties=const_props,
                    hierarchy_position_roles={
                        str(k): v
                        for k, v in (prov.get('hierarchy_position_roles') or {}).items()
                        if v in {'node', 'source', 'target', 'parent', 'child'}
                    },
                    context_columns=[str(c) for c in (prov.get('context_columns') or []) if isinstance(c, str) and c],
                    key_normalizers=dict(prov.get('key_normalizers') or {}) if isinstance(prov.get('key_normalizers'), dict) else {},
                    business_context=_safe_business_context(prov.get('business_context_mapping')),
                    source_key_columns=src_keys,
                    target_key_columns=tgt_keys,
                    source_metadata=src_meta,
                    target_metadata=tgt_meta,
                    metadata_basis=meta_basis,
                    source_lookup=_safe_lookup(prov.get('source_lookup')),
                    target_lookup=_safe_lookup(prov.get('target_lookup')),
                )
            except Exception:
                continue
            mkey = canonical(om.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
            if mkey not in seen_mapping_keys:
                seen_mapping_keys.add(mkey)
                mappings.append(om)

    return props_by_concept, mappings


def ontology_from_published_graph(
    graph: dict[str, Any],
    *,
    drafts: Sequence[GraphDraft | dict[str, Any]] = (),
    name: str = 'ProjectOntology',
    purpose: str = '',
) -> OntologySpec:
    """Build an OntologySpec from drafts when available, supplemented by published graph definitions & provenance."""
    if drafts:
        spec = ontology_from_drafts(drafts, name=name, purpose=purpose)
    else:
        spec = OntologySpec(name=name, purpose=purpose)

    defs = graph.get('definitions') or {}
    existing_concepts = spec.concept_map()
    existing_relations = spec.relation_map()
    new_concepts = list(spec.concepts)
    new_relations = list(spec.relations)

    for edef in defs.get('entities') or []:
        etype = str(edef.get('type') or '').strip()
        if not etype or etype in existing_concepts:
            continue
        knames = list(edef.get('key_names') or [])
        orig = edef.get('original_type') or strip_definition_variant(etype)
        c = OntologyConcept(
            name=etype,
            display_name=str(edef.get('display_name') or ''),
            original_type=str(orig) if orig and orig != etype else None,
            kind='entity',
            description=str(edef.get('description') or ''),
            key_names=knames,
            identity_scope=edef.get('identity_scope') or 'unknown',
            identity_domain=edef.get('identity_domain') or None,
            identity_context_keys=list(edef.get('identity_context_keys') or []),
            identity_evidence_refs=list(edef.get('identity_evidence_refs') or []),
            surface_names=list(edef.get('surface_names') or []),
            display_mode=edef.get('display_mode') or 'auto',
        )
        existing_concepts[etype] = c
        new_concepts.append(c)

    for rdef in defs.get('relations') or []:
        rtype = str(rdef.get('type') or '').strip()
        src = str(rdef.get('source_type') or '').strip()
        dst = str(rdef.get('target_type') or '').strip()
        if not (rtype and src and dst) or rtype in existing_relations:
            continue
        for ep in (src, dst):
            if ep not in existing_concepts:
                orig_ep = strip_definition_variant(ep)
                c = OntologyConcept(
                    name=ep,
                    original_type=orig_ep if orig_ep != ep else None,
                    kind='entity',
                )
                existing_concepts[ep] = c
                new_concepts.append(c)
        orig_r = rdef.get('original_type') or strip_definition_variant(rtype)
        r = OntologyRelation(
            name=rtype,
            display_name=str(rdef.get('display_name') or ''),
            original_type=str(orig_r) if orig_r and orig_r != rtype else None,
            source_concept=src,
            target_concept=dst,
            description=str(rdef.get('description') or ''),
            relation_role=rdef.get('relation_role') or 'auto',
            hierarchy_orientation=rdef.get('hierarchy_orientation'),
            verbalizes=[f'{{{src}}} {rtype} {{{dst}}}'],
            allow_self_links=bool(rdef.get('allow_self_links', False)),
            acyclic=bool(rdef.get('acyclic', False)),
        )
        existing_relations[rtype] = r
        new_relations.append(r)

    # Reconstruct physical mappings & logical properties from node/edge support provenance
    # whenever drafts did not supply them (e.g. merged parallel workflow Parquet snapshots).
    props_by_concept, combined_mappings = _extract_mappings_and_props_from_graph(
        graph,
        existing_concepts,
        existing_relations,
        list(spec.mappings),
    )
    enriched_concepts = [
        c.model_copy(update={'properties': list(props_by_concept.get(c.name, {}).values()) or list(c.properties)})
        for c in new_concepts
    ]

    assembled = spec.model_copy(
        update={
            'concepts': enriched_concepts,
            'relations': new_relations,
            'mappings': combined_mappings,
        }
    )
    return enrich_ontology_display_names(
        assembled,
        display_schema=graph.get('display_schema') if isinstance(graph.get('display_schema'), dict) else None,
    )


def consolidate_ontology_variants(spec: OntologySpec) -> tuple[OntologySpec, dict[str, Any]]:
    """Collapse `__def_<hash>` variant concepts and relations into canonical families.

    Returns the deduplicated OntologySpec (ready for YAML review & zero-LLM
    re-materialization) plus a compact summary of merged families.
    """
    concept_remap: dict[str, str] = {}
    merged_concepts: OrderedDict[str, OntologyConcept] = OrderedDict()
    collapsed_concept_families: dict[str, list[str]] = {}

    for c in spec.concepts:
        family = c.original_type or strip_definition_variant(c.name)
        concept_remap[c.name] = family
        if family != c.name:
            collapsed_concept_families.setdefault(family, []).append(c.name)
        prev = merged_concepts.get(family)
        if prev is None:
            merged_concepts[family] = c.model_copy(
                update={'name': family, 'concept_id': '', 'original_type': None}
            )
        else:
            props_map = OrderedDict((p.name, p) for p in prev.properties)
            for p in c.properties:
                props_map.setdefault(p.name, p)
            merged_concepts[family] = prev.model_copy(
                update={
                    'display_name': prev.display_name or c.display_name,
                    'description': prev.description or c.description,
                    'key_names': prev.key_names or c.key_names,
                    'surface_names': _merge_unique(list(prev.surface_names), list(c.surface_names)),
                    'extends': _merge_unique(list(prev.extends), list(c.extends)),
                    'identity_evidence_refs': _merge_unique(
                        list(prev.identity_evidence_refs), list(c.identity_evidence_refs)
                    ),
                    'properties': list(props_map.values()),
                }
            )

    relation_remap: dict[str, str] = {}
    merged_relations: OrderedDict[str, OntologyRelation] = OrderedDict()
    collapsed_relation_families: dict[str, list[str]] = {}
    for r in spec.relations:
        base_name = r.original_type or strip_definition_variant(r.name)
        src = concept_remap.get(r.source_concept, r.source_concept)
        dst = concept_remap.get(r.target_concept, r.target_concept)
        # Disambiguate only if the same relation family connects different concept pairs.
        candidate_name = base_name
        existing = merged_relations.get(candidate_name)
        if existing is not None and (existing.source_concept != src or existing.target_concept != dst):
            candidate_name = f'{base_name}__{src}_to_{dst}'
        relation_remap[r.name] = candidate_name
        if candidate_name != r.name:
            collapsed_relation_families.setdefault(candidate_name, []).append(r.name)
        prev = merged_relations.get(candidate_name)
        if prev is None:
            merged_relations[candidate_name] = r.model_copy(
                update={
                    'name': candidate_name,
                    'relation_id': '',
                    'original_type': None,
                    'source_concept': src,
                    'target_concept': dst,
                }
            )
        else:
            merged_relations[candidate_name] = prev.model_copy(
                update={
                    'display_name': prev.display_name or r.display_name,
                    'description': prev.description or r.description,
                    'relation_role': prev.relation_role if prev.relation_role != 'auto' else r.relation_role,
                    'hierarchy_orientation': prev.hierarchy_orientation or r.hierarchy_orientation,
                    'allow_self_links': prev.allow_self_links or r.allow_self_links,
                    'acyclic': prev.acyclic and r.acyclic,
                }
            )

    dedup_mappings: list[OntologyMapping] = []
    seen_keys: set[str] = set()
    for m in spec.mappings:
        new_target = (
            concept_remap.get(m.target_id, m.target_id)
            if m.target_kind in {'entity', 'metadata_column'}
            else relation_remap.get(m.target_id, m.target_id)
        )
        updated = m.model_copy(update={'target_id': new_target, 'mapping_id': ''})
        updated = OntologyMapping.model_validate(updated.model_dump(mode='json', by_alias=True))
        mkey = canonical(updated.model_dump(mode='json', by_alias=True, exclude={'mapping_id'}))
        if mkey not in seen_keys:
            seen_keys.add(mkey)
            dedup_mappings.append(updated)

    dedup_rules = [
        rule.model_copy(
            update={
                'target_id': (
                    concept_remap.get(rule.target_id, relation_remap.get(rule.target_id, rule.target_id))
                    if rule.target_id
                    else None
                )
            }
        )
        for rule in spec.rules
    ]

    consolidated = enrich_ontology_display_names(
        spec.model_copy(
            update={
                'concepts': list(merged_concepts.values()),
                'relations': list(merged_relations.values()),
                'mappings': dedup_mappings,
                'rules': dedup_rules,
            }
        )
    )
    summary = {
        'concepts_before': len(spec.concepts),
        'concepts_after': len(consolidated.concepts),
        'relations_before': len(spec.relations),
        'relations_after': len(consolidated.relations),
        'mappings_before': len(spec.mappings),
        'mappings_after': len(consolidated.mappings),
        'collapsed_concept_families': len(collapsed_concept_families),
        'collapsed_relation_families': len(collapsed_relation_families),
    }
    return consolidated, summary


def ontology_to_draft(
    spec: OntologySpec,
    *,
    draft_id: str = 'unified_ontology',
    only_materialized: bool = True,
) -> GraphDraft:
    """Compile an OntologySpec into an executable GraphDraft for execute_draft."""
    mappings_by_target: dict[tuple[str, str], list[OntologyMapping]] = {}
    for m in spec.mappings:
        kind = 'entity' if m.target_kind in {'entity', 'metadata_column'} else 'relation'
        mappings_by_target.setdefault((kind, m.target_id), []).append(m)

    entities: list[EntityDefinition] = []
    materialized_concepts: set[str] = set()

    for concept in spec.concepts:
        if len(entities) >= 512:
            break
        if concept.kind != 'entity':
            continue
        if only_materialized and concept.materialization_mode != 'materialized':
            continue
        raw_mappings = mappings_by_target.get(('entity', concept.name), [])
        if not raw_mappings:
            continue

        row_mappings = [m for m in raw_mappings if m.mapping_kind != 'metadata_column']
        meta_mappings = [m for m in raw_mappings if m.mapping_kind == 'metadata_column' and m.column]
        is_meta = bool(meta_mappings) and not row_mappings
        selected_mappings = meta_mappings if is_meta else row_mappings
        if not selected_mappings:
            continue

        key_names = (
            list(COLUMN_IDENTITY_NAMES)
            if is_meta
            else _merge_unique([], list(concept.key_names) or list(selected_mappings[0].key_columns))[:32]
        )
        if not key_names:
            continue

        draft_mappings: list[EntityMapping | MetadataColumnMapping] = []
        for m in selected_mappings:
            if len(draft_mappings) >= 2048:
                break
            try:
                if is_meta:
                    draft_mappings.append(
                        MetadataColumnMapping(
                            kind='metadata_column',
                            source_id=m.source_id,
                            schema=m.schema_name,
                            table=m.table,
                            column=m.column or '',
                            label=m.label,
                            aliases=list(m.aliases)[:32],
                            semantic_annotations=dict(m.semantic_annotations),
                            evidence_refs=list(m.evidence_refs)[:128] or ['ontology:declared'],
                        )
                    )
                else:
                    if len(m.key_columns) != len(key_names):
                        continue
                    draft_mappings.append(
                        EntityMapping(
                            source_id=m.source_id,
                            schema=m.schema_name,
                            table=m.table,
                            predicate=m.predicate,
                            key_columns=list(m.key_columns),
                            label_column=m.label_column,
                            english_name_column=m.english_name_column,
                            description_column=m.description_column,
                            alias_columns=list(m.alias_columns)[:32],
                            display_columns=dict(m.display_columns),
                            properties=dict(m.properties_map),
                            constant_properties=dict(m.constant_properties),
                            identity_qualifiers=dict(m.identity_qualifiers),
                            hierarchy_position_roles=dict(m.hierarchy_position_roles),
                            context_columns=list(m.context_columns)[:32],
                            key_normalizers={k: list(v) for k, v in (m.key_normalizers or {}).items()},
                            business_context=m.business_context.model_copy(deep=True),
                        )
                    )
            except Exception:
                continue
        if not draft_mappings:
            continue

        # Keep identity scope / domain / context_keys coherent with GraphDraft validators
        id_scope = 'unknown' if is_meta else concept.identity_scope
        id_domain = None if is_meta else (concept.identity_domain.strip() if isinstance(concept.identity_domain, str) and concept.identity_domain.strip() else None)
        id_refs = [] if is_meta else list(concept.identity_evidence_refs)[:128]
        id_ctx = [] if is_meta else [k for k in _merge_unique([], list(concept.identity_context_keys)) if k in key_names][:32]
        if id_scope == 'global':
            if not id_domain:
                id_scope = 'unknown'
            elif not id_refs:
                id_refs = ['ontology:declared']
        if id_scope == 'scoped':
            if not id_ctx:
                id_scope = 'unknown'
        else:
            id_ctx = []

        entities.append(
            EntityDefinition(
                type=concept.name[:160],
                display_name=concept.display_name[:160],
                description=concept.description[:4000],
                key_names=key_names,
                identity_scope=id_scope,
                identity_domain=id_domain,
                identity_context_keys=id_ctx,
                identity_evidence_refs=id_refs,
                identity_explanations=[] if is_meta else list(concept.identity_explanations)[:128],
                mappings=draft_mappings,
                display_mode=concept.display_mode,
                surface_names=list(concept.surface_names)[:64],
            )
        )
        materialized_concepts.add(concept.name)

    relations: list[RelationDefinition] = []
    for rel in spec.relations:
        if len(relations) >= 512:
            break
        if rel.source_concept not in materialized_concepts or rel.target_concept not in materialized_concepts:
            continue
        raw_mappings = mappings_by_target.get(('relation', rel.name), [])
        if not raw_mappings:
            continue
        rel_mappings: list[RelationMapping] = []
        for m in raw_mappings:
            if len(rel_mappings) >= 2048:
                break
            try:
                rel_mappings.append(
                    RelationMapping(
                        source_id=m.source_id,
                        schema=m.schema_name,
                        table=m.table,
                        predicate=m.predicate,
                        properties=dict(m.properties_map),
                        constant_properties=dict(m.constant_properties),
                        hierarchy_position_roles=dict(m.hierarchy_position_roles),
                        context_columns=list(m.context_columns)[:32],
                        key_normalizers={k: list(v) for k, v in (m.key_normalizers or {}).items()},
                        business_context=m.business_context.model_copy(deep=True),
                        source_key_columns=list(m.source_key_columns),
                        target_key_columns=list(m.target_key_columns),
                        source_metadata=m.source_metadata.model_copy(deep=True) if m.source_metadata else None,
                        target_metadata=m.target_metadata.model_copy(deep=True) if m.target_metadata else None,
                        metadata_basis=m.metadata_basis,
                        source_lookup=m.source_lookup.model_copy(deep=True) if m.source_lookup else None,
                        target_lookup=m.target_lookup.model_copy(deep=True) if m.target_lookup else None,
                        equal_endpoints=m.equal_endpoints,
                    )
                )
            except Exception:
                continue
        if not rel_mappings:
            continue
        relations.append(
            RelationDefinition(
                type=rel.name[:160],
                display_name=rel.display_name[:160],
                description=rel.description[:4000],
                source_type=rel.source_concept[:160],
                target_type=rel.target_concept[:160],
                hierarchy_orientation=rel.hierarchy_orientation,
                relation_role=rel.relation_role,
                allow_self_links=rel.allow_self_links,
                acyclic=rel.acyclic,
                mappings=rel_mappings,
            )
        )

    return GraphDraft(
        draft_id=draft_id[:80] or 'unified_ontology',
        purpose=spec.purpose[:4000],
        entities=entities,
        relations=relations,
        evidence_refs=list(spec.evidence_refs)[:1024],
        rationale=spec.rationale[:8000],
    )


def identity_contract_diff(old_spec: OntologySpec, new_spec: OntologySpec) -> dict[str, Any]:
    """Compare identity contracts between two ontology specs for human_identity compatibility."""
    old_entities = {c.name: c for c in old_spec.concepts if c.kind == 'entity'}
    new_entities = {c.name: c for c in new_spec.concepts if c.kind == 'entity'}

    def contract(c: OntologyConcept) -> tuple[Any, ...]:
        return (
            tuple(c.key_names),
            c.identity_scope,
            c.identity_domain or '',
            tuple(c.identity_context_keys),
            c.materialization_mode,
        )

    old_mappings = {
        name: canonical([
            m.model_dump(mode='json', by_alias=True, exclude={'mapping_id'})
            for m in old_spec.mappings if m.target_kind in {'entity', 'metadata_column'} and m.target_id == name
        ])
        for name in old_entities
    }
    new_mappings = {
        name: canonical([
            m.model_dump(mode='json', by_alias=True, exclude={'mapping_id'})
            for m in new_spec.mappings if m.target_kind in {'entity', 'metadata_column'} and m.target_id == name
        ])
        for name in new_entities
    }

    unchanged_identity_types: list[str] = []
    breaking_identity_types: list[str] = []
    modified_mapping_types: list[str] = []
    added_types = sorted(set(new_entities) - set(old_entities))
    removed_types = sorted(set(old_entities) - set(new_entities))

    for name in sorted(set(old_entities) & set(new_entities)):
        if contract(old_entities[name]) == contract(new_entities[name]):
            unchanged_identity_types.append(name)
            if old_mappings.get(name) != new_mappings.get(name):
                modified_mapping_types.append(name)
        else:
            breaking_identity_types.append(name)

    return {
        'unchanged_identity_types': unchanged_identity_types,
        'breaking_identity_types': sorted(breaking_identity_types + removed_types),
        'added_types': added_types,
        'removed_types': removed_types,
        'modified_mapping_types': modified_mapping_types,
    }
