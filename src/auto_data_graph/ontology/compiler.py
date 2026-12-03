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
from typing import Any, Sequence

from auto_data_graph.construction.models import (
    COLUMN_IDENTITY_NAMES,
    ApplicabilityMapping,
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

    return OntologySpec(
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


def ontology_from_published_graph(
    graph: dict[str, Any],
    *,
    drafts: Sequence[GraphDraft | dict[str, Any]] = (),
    name: str = 'ProjectOntology',
    purpose: str = '',
) -> OntologySpec:
    """Build an OntologySpec from drafts when available, supplemented by published graph definitions."""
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
        c = OntologyConcept(
            name=etype,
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
                c = OntologyConcept(name=ep, kind='entity')
                existing_concepts[ep] = c
                new_concepts.append(c)
        r = OntologyRelation(
            name=rtype,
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

    return spec.model_copy(update={'concepts': new_concepts, 'relations': new_relations})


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
        if concept.kind != 'entity':
            continue
        if only_materialized and concept.materialization_mode != 'materialized':
            continue
        raw_mappings = mappings_by_target.get(('entity', concept.name), [])
        if not raw_mappings:
            continue
        draft_mappings: list[EntityMapping | MetadataColumnMapping] = []
        is_meta = all(m.mapping_kind == 'metadata_column' for m in raw_mappings)
        for m in raw_mappings:
            if m.mapping_kind == 'metadata_column':
                draft_mappings.append(
                    MetadataColumnMapping(
                        kind='metadata_column',
                        source_id=m.source_id,
                        schema=m.schema_name,
                        table=m.table,
                        column=m.column or '',
                        label=m.label,
                        aliases=list(m.aliases),
                        semantic_annotations=dict(m.semantic_annotations),
                        evidence_refs=list(m.evidence_refs) or ['ontology:declared'],
                    )
                )
            else:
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
                        alias_columns=list(m.alias_columns),
                        display_columns=dict(m.display_columns),
                        properties=dict(m.properties_map),
                        constant_properties=dict(m.constant_properties),
                        identity_qualifiers=dict(m.identity_qualifiers),
                        hierarchy_position_roles=dict(m.hierarchy_position_roles),
                        context_columns=list(m.context_columns),
                        business_context=m.business_context.model_copy(deep=True),
                    )
                )
        key_names = (
            list(COLUMN_IDENTITY_NAMES)
            if is_meta
            else (list(concept.key_names) or list(raw_mappings[0].key_columns))
        )
        # Global identity requires evidence refs in GraphDraft; ensure non-empty when global
        id_refs = list(concept.identity_evidence_refs)
        if concept.identity_scope == 'global' and not id_refs:
            id_refs = ['ontology:declared']
        entities.append(
            EntityDefinition(
                type=concept.name,
                description=concept.description,
                key_names=key_names,
                identity_scope='unknown' if is_meta else concept.identity_scope,
                identity_domain=None if is_meta else concept.identity_domain,
                identity_context_keys=[] if is_meta else list(concept.identity_context_keys),
                identity_evidence_refs=[] if is_meta else id_refs,
                identity_explanations=[] if is_meta else list(concept.identity_explanations),
                mappings=draft_mappings,
                display_mode=concept.display_mode,
                surface_names=list(concept.surface_names),
            )
        )
        materialized_concepts.add(concept.name)

    relations: list[RelationDefinition] = []
    for rel in spec.relations:
        if rel.source_concept not in materialized_concepts or rel.target_concept not in materialized_concepts:
            continue
        raw_mappings = mappings_by_target.get(('relation', rel.name), [])
        if not raw_mappings:
            continue
        rel_mappings: list[RelationMapping] = []
        for m in raw_mappings:
            rel_mappings.append(
                RelationMapping(
                    source_id=m.source_id,
                    schema=m.schema_name,
                    table=m.table,
                    predicate=m.predicate,
                    properties=dict(m.properties_map),
                    constant_properties=dict(m.constant_properties),
                    hierarchy_position_roles=dict(m.hierarchy_position_roles),
                    context_columns=list(m.context_columns),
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
        relations.append(
            RelationDefinition(
                type=rel.name,
                description=rel.description,
                source_type=rel.source_concept,
                target_type=rel.target_concept,
                hierarchy_orientation=rel.hierarchy_orientation,
                relation_role=rel.relation_role,
                allow_self_links=rel.allow_self_links,
                acyclic=rel.acyclic,
                mappings=rel_mappings,
            )
        )

    return GraphDraft(
        draft_id=draft_id,
        purpose=spec.purpose,
        entities=entities,
        relations=relations,
        evidence_refs=list(spec.evidence_refs),
        rationale=spec.rationale,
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
