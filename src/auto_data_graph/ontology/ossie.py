"""Apache Ossie (v0.3) bidirectional adapter and pruned context-slice exporter.

Externalizes the internal unified OntologySpec into the three standard Ossie
documents:
  1. semantic_model.yaml  (datasets, fields, metrics)
  2. ontology.yaml        (ValueTypes, EntityTypes, relationships, constraints)
  3. mapping.yaml         (concept_mappings: object_mappings + link_mappings)

Also provides `export_ossie_slice()` for bounded runtime ontology retrieval and
`import_ossie_bundle()` to ingest Ossie YAML back into internal OntologySpec.
"""
from __future__ import annotations

from collections import OrderedDict
import re
from typing import Any, Sequence

import yaml

from auto_data_graph.errors import AutoDataGraphError

from .models import (
    OntologyConcept,
    OntologyMapping,
    OntologyProperty,
    OntologyRelation,
    OntologyRule,
    OntologySpec,
)

OSSIE_SPEC_VERSION = '0.3.0.dev0'

_OSSIE_DATATYPES = {
    'string': 'String',
    'text': 'String',
    'varchar': 'String',
    'char': 'String',
    'str': 'String',
    'int': 'Integer',
    'integer': 'Integer',
    'bigint': 'Integer',
    'smallint': 'Integer',
    'decimal': 'Decimal',
    'numeric': 'Decimal',
    'float': 'Float',
    'double': 'Float',
    'real': 'Float',
    'bool': 'Boolean',
    'boolean': 'Boolean',
    'date': 'Date',
    'time': 'Time',
    'datetime': 'DateTime',
    'timestamp': 'DateTime',
    'timestamptz': 'DateTimeTz',
}


def _ossie_datatype(raw: str | None) -> str:
    if not raw:
        return 'String'
    token = re.split(r'[\s(]', str(raw).strip().lower())[0]
    return _OSSIE_DATATYPES.get(token, 'String')


def _safe_ident(value: str, fallback: str = 'item') -> str:
    cleaned = re.sub(r'[^0-9A-Za-z_\u4e00-\u9fff]+', '_', str(value or '').strip()).strip('_')
    return cleaned or fallback


def _dataset_name(source_id: str, schema: str, table: str) -> str:
    parts = [p for p in (source_id, schema if schema and schema != 'public' else '', table) if p]
    return _safe_ident('_'.join(parts), 'dataset')


def _value_type_name(concept_name: str, prop_name: str) -> str:
    return f'{_safe_ident(concept_name)}_{_safe_ident(prop_name)}_Value'


def _build_ossie_dicts(
    spec: OntologySpec,
    *,
    concept_filter: set[str] | None = None,
    relation_filter: set[str] | None = None,
    include_mappings: bool = True,
    tables: Sequence[dict[str, Any]] = (),
) -> dict[str, dict[str, Any]]:
    selected_concepts = [
        c for c in spec.concepts
        if concept_filter is None or c.name in concept_filter
    ]
    selected_concept_names = {c.name for c in selected_concepts}
    selected_relations = [
        r for r in spec.relations
        if (relation_filter is None or r.name in relation_filter)
        and r.source_concept in selected_concept_names
        and r.target_concept in selected_concept_names
    ]
    selected_relation_names = {r.name for r in selected_relations}
    selected_mappings = [
        m for m in spec.mappings
        if (m.target_kind in {'entity', 'metadata_column'} and m.target_id in selected_concept_names)
        or (m.target_kind == 'relation' and m.target_id in selected_relation_names)
    ]

    rules_by_target: dict[str | None, list[OntologyRule]] = {}
    for rule in spec.rules:
        if rule.target_id is None or rule.target_id in selected_concept_names or rule.target_id in selected_relation_names:
            rules_by_target.setdefault(rule.target_id, []).append(rule)

    # 1. Build Ossie Ontology document
    ontology_entries: list[dict[str, Any]] = []
    emitted_value_types: set[str] = set()
    relations_by_source: dict[str, list[OntologyRelation]] = {}
    for rel in selected_relations:
        relations_by_source.setdefault(rel.source_concept, []).append(rel)

    # Explicit ValueTypes first
    for c in selected_concepts:
        if c.kind == 'value':
            entry: dict[str, Any] = {
                'concept': c.name,
                'type': 'ValueType',
                'extends': list(c.extends) or ['String'],
            }
            if c.description:
                entry['description'] = c.description
            if c.iri:
                entry['iri'] = c.iri
            ontology_entries.append(entry)
            emitted_value_types.add(c.name)

    # Synthesize ValueTypes for identity keys and concept properties
    for c in selected_concepts:
        if c.kind != 'entity':
            continue
        for kname in c.key_names:
            vname = _value_type_name(c.name, kname)
            if vname not in emitted_value_types:
                ontology_entries.append({
                    'concept': vname,
                    'type': 'ValueType',
                    'extends': ['String'],
                    'description': f'Identifier component {kname} of {c.name}',
                })
                emitted_value_types.add(vname)
        for prop in c.properties:
            if prop.name in c.key_names:
                continue
            vname = _value_type_name(c.name, prop.name)
            if vname not in emitted_value_types:
                ventry: dict[str, Any] = {
                    'concept': vname,
                    'type': 'ValueType',
                    'extends': [_ossie_datatype(prop.datatype)],
                }
                if prop.description:
                    ventry['description'] = prop.description
                if prop.iri:
                    ventry['iri'] = prop.iri
                ontology_entries.append(ventry)
                emitted_value_types.add(vname)

    # Emit EntityTypes with relationships
    for c in selected_concepts:
        if c.kind != 'entity':
            continue
        rels: list[dict[str, Any]] = []
        used_rel_names: set[str] = set()

        for kname in c.key_names:
            vname = _value_type_name(c.name, kname)
            rels.append({
                'name': kname,
                'roles': [{'concept': vname}],
                'multiplicity': 'OneToOne' if len(c.key_names) == 1 else 'ManyToOne',
                'verbalizes': [f'{{{c.name}}} is identified by {kname} {{{vname}}}'],
            })
            used_rel_names.add(kname)

        for prop in c.properties:
            if prop.name in used_rel_names:
                continue
            vname = _value_type_name(c.name, prop.name)
            p_rel: dict[str, Any] = {
                'name': prop.name,
                'roles': [{'concept': vname}],
                'multiplicity': 'ManyToMany' if prop.is_alias else 'ManyToOne',
                'verbalizes': [f'{{{c.name}}} has {prop.name} {{{vname}}}'],
            }
            if prop.iri:
                p_rel['iri'] = prop.iri
            rels.append(p_rel)
            used_rel_names.add(prop.name)

        for rel in relations_by_source.get(c.name, []):
            r_dict: dict[str, Any] = {
                'name': rel.name,
                'roles': [{'concept': rel.target_concept}],
                'multiplicity': rel.multiplicity or 'ManyToMany',
                'verbalizes': list(rel.verbalizes) or [f'{{{c.name}}} {rel.name} {{{rel.target_concept}}}'],
            }
            if rel.description:
                r_dict['description'] = rel.description
            if rel.iri:
                r_dict['iri'] = rel.iri
            rels.append(r_dict)

        entity_entry: dict[str, Any] = {
            'concept': c.name,
            'type': 'EntityType',
        }
        if c.description:
            entity_entry['description'] = c.description
        if c.iri:
            entity_entry['iri'] = c.iri
        if c.extends:
            entity_entry['extends'] = list(c.extends)
        if c.key_names:
            entity_entry['identify_by'] = list(c.key_names)
        if c.surface_names:
            entity_entry['ai_context'] = {'synonyms': list(c.surface_names)}
        c_rules = rules_by_target.get(c.name, [])
        requires = [r.expression for r in c_rules if r.rule_kind == 'constraint']
        derivations = [r.expression for r in c_rules if r.rule_kind == 'derivation']
        if requires:
            entity_entry['requires'] = requires
        if derivations:
            entity_entry['derived_by'] = derivations
        if rels:
            entity_entry['relationships'] = rels
        ontology_entries.append(entity_entry)

    ontology_doc: dict[str, Any] = {
        'version': OSSIE_SPEC_VERSION,
        'name': spec.name,
    }
    if spec.description:
        ontology_doc['description'] = spec.description
    if spec.prefixes:
        ontology_doc['prefixes'] = dict(spec.prefixes)
    global_requires = [r.expression for r in rules_by_target.get(None, []) if r.rule_kind == 'constraint']
    if global_requires:
        ontology_doc['requires'] = global_requires
    if spec.purpose:
        ontology_doc['ai_context'] = {'instructions': spec.purpose}
    ontology_doc['ontology'] = ontology_entries

    if not include_mappings:
        return {'ontology': ontology_doc}

    # 2. Build Ossie Semantic Model document (datasets + fields + metrics)
    table_meta = {
        (t.get('source_id', ''), t.get('schema', 'public'), t.get('name', '')): t
        for t in tables
    }
    datasets_map: OrderedDict[tuple[str, str, str], dict[str, Any]] = OrderedDict()

    def ensure_dataset(source_id: str, schema: str, table: str, cols: list[str], pks: list[str] = ()) -> str:
        key = (source_id, schema, table)
        ds = datasets_map.get(key)
        dname = _dataset_name(source_id, schema, table)
        if ds is None:
            meta = table_meta.get(key) or {}
            col_types = {c['name']: _ossie_datatype(c.get('data_type')) for c in meta.get('columns', []) if isinstance(c, dict) and c.get('name')}
            ds = {
                'name': dname,
                'source': f'{source_id}:{schema}.{table}',
                'primary_key': list(pks),
                '_fields': OrderedDict(),
                '_col_types': col_types,
            }
            for col in meta.get('columns', []):
                if isinstance(col, dict) and col.get('name'):
                    ds['_fields'][col['name']] = {
                        'name': col['name'],
                        'expression': {'sql': col['name']},
                        'datatype': _ossie_datatype(col.get('data_type')),
                        **({'description': col['comment']} if col.get('comment') else {}),
                    }
            datasets_map[key] = ds
        if pks and not ds['primary_key']:
            ds['primary_key'] = list(pks)
        for col in cols:
            if col and col not in ds['_fields']:
                ds['_fields'][col] = {
                    'name': col,
                    'expression': {'sql': col},
                    'datatype': ds['_col_types'].get(col, 'String'),
                }
        return dname

    # 3. Build Ossie Mapping document (concept_mappings)
    concept_map = spec.concept_map()
    relation_map = spec.relation_map()
    entity_mappings_by_concept: dict[str, list[OntologyMapping]] = {}
    rel_mappings_by_source: dict[str, list[tuple[OntologyRelation, OntologyMapping]]] = {}

    for m in selected_mappings:
        if m.target_kind in {'entity', 'metadata_column'}:
            entity_mappings_by_concept.setdefault(m.target_id, []).append(m)
        elif m.target_kind == 'relation':
            rel = relation_map.get(m.target_id)
            if rel is not None:
                rel_mappings_by_source.setdefault(rel.source_concept, []).append((rel, m))

    concept_mappings_list: list[dict[str, Any]] = []
    for c in selected_concepts:
        if c.kind != 'entity':
            continue
        emaps = entity_mappings_by_concept.get(c.name, [])
        rmaps = rel_mappings_by_source.get(c.name, [])
        if not emaps and not rmaps:
            continue

        object_mappings: list[dict[str, Any]] = []
        link_mappings: list[dict[str, Any]] = []

        for m in emaps:
            cols = (
                [m.column]
                if m.mapping_kind == 'metadata_column' and m.column
                else list(dict.fromkeys([
                    *m.key_columns,
                    *([m.label_column] if m.label_column else []),
                    *([m.english_name_column] if m.english_name_column else []),
                    *([m.description_column] if m.description_column else []),
                    *m.alias_columns,
                    *m.properties_map.values(),
                    *(m.business_context.columns or {}).values(),
                ]))
            )
            dname = ensure_dataset(m.source_id, m.schema_name, m.table, cols, pks=m.key_columns)
            if m.mapping_kind == 'metadata_column' and m.column:
                ref_maps = [{'relationship': 'column', 'expression': f'{dname}.{m.column}'}]
                object_mappings.append({'referent_mappings': ref_maps})
                continue

            ref_maps = []
            for idx, col in enumerate(m.key_columns):
                kname = c.key_names[idx] if idx < len(c.key_names) else col
                ref_maps.append({'relationship': kname, 'expression': f'{dname}.{col}'})
            obj_map = {'referent_mappings': ref_maps}
            object_mappings.append(obj_map)

            children: list[dict[str, Any]] = []
            if m.label_column:
                children.append({
                    'object_mapping': {'concept': _value_type_name(c.name, 'label'), 'expression': f'{dname}.{m.label_column}'},
                    'relationship': 'label',
                })
            if m.english_name_column:
                children.append({
                    'object_mapping': {'concept': _value_type_name(c.name, 'english_name'), 'expression': f'{dname}.{m.english_name_column}'},
                    'relationship': 'english_name',
                })
            if m.description_column:
                children.append({
                    'object_mapping': {'concept': _value_type_name(c.name, 'description'), 'expression': f'{dname}.{m.description_column}'},
                    'relationship': 'description',
                })
            for prop_name, col in m.properties_map.items():
                children.append({
                    'object_mapping': {'concept': _value_type_name(c.name, prop_name), 'expression': f'{dname}.{col}'},
                    'relationship': prop_name,
                })
            if children:
                link_mappings.append({'object_mapping': obj_map, 'children': children})

        for rel, rm in rmaps:
            cols = list(dict.fromkeys([*rm.source_key_columns, *rm.target_key_columns, *rm.properties_map.values()]))
            dname = ensure_dataset(rm.source_id, rm.schema_name, rm.table, cols)
            tgt_concept = concept_map.get(rel.target_concept)
            src_refs = [
                {'relationship': c.key_names[i] if i < len(c.key_names) else col, 'expression': f'{dname}.{col}'}
                for i, col in enumerate(rm.source_key_columns)
            ]
            tgt_refs = [
                {'relationship': (tgt_concept.key_names[i] if tgt_concept and i < len(tgt_concept.key_names) else col),
                 'expression': f'{dname}.{col}'}
                for i, col in enumerate(rm.target_key_columns)
            ]
            if src_refs and tgt_refs:
                link_mappings.append({
                    'object_mapping': {'referent_mappings': src_refs},
                    'children': [{
                        'object_mapping': {'concept': rel.target_concept, 'referent_mappings': tgt_refs},
                        'relationship': rel.name,
                    }],
                })

        cm_entry: dict[str, Any] = {'concept': c.name}
        if object_mappings:
            cm_entry['object_mappings'] = object_mappings
        if link_mappings:
            cm_entry['link_mappings'] = link_mappings
        concept_mappings_list.append(cm_entry)

    datasets_out = []
    for ds in datasets_map.values():
        entry_ds: dict[str, Any] = {
            'name': ds['name'],
            'source': ds['source'],
            'fields': list(ds['_fields'].values()),
        }
        if ds['primary_key']:
            entry_ds['primary_key'] = ds['primary_key']
        datasets_out.append(entry_ds)

    model_doc: dict[str, Any] = {
        'version': OSSIE_SPEC_VERSION,
        'name': f'{spec.name}Model',
        'datasets': datasets_out,
    }
    metric_rules = [r for r in spec.rules if r.rule_kind == 'metric']
    if metric_rules:
        model_doc['metrics'] = [
            {
                'name': r.name,
                'expression': {'sql': r.expression},
                'datatype': 'Decimal',
                **({'description': r.description} if r.description else {}),
            }
            for r in metric_rules
        ]

    mapping_doc: dict[str, Any] = {
        'version': OSSIE_SPEC_VERSION,
        'name': f'{spec.name}Mapping',
        'ontology_ref': {'name': spec.name, 'iri': './ontology.yaml'},
        'semantic_model_ref': {'name': model_doc['name'], 'iri': './semantic_model.yaml'},
        'concept_mappings': concept_mappings_list,
    }

    return {
        'semantic_model': model_doc,
        'ontology': ontology_doc,
        'mapping': mapping_doc,
    }


def export_ossie_bundle(
    spec: OntologySpec,
    *,
    tables: Sequence[dict[str, Any]] = (),
) -> dict[str, str]:
    """Export the full Apache Ossie v0.3 three-document YAML bundle."""
    docs = _build_ossie_dicts(spec, include_mappings=True, tables=tables)
    return {
        'semantic_model.yaml': yaml.safe_dump(docs['semantic_model'], allow_unicode=True, sort_keys=False),
        'ontology.yaml': yaml.safe_dump(docs['ontology'], allow_unicode=True, sort_keys=False),
        'mapping.yaml': yaml.safe_dump(docs['mapping'], allow_unicode=True, sort_keys=False),
    }


def export_ossie_slice(
    spec: OntologySpec,
    *,
    concept_names: set[str],
    relation_names: set[str] | None = None,
    include_mappings: bool = True,
    tables: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Export a pruned Apache Ossie slice for runtime agent ontology retrieval."""
    docs = _build_ossie_dicts(
        spec,
        concept_filter=set(concept_names),
        relation_filter=set(relation_names) if relation_names is not None else None,
        include_mappings=include_mappings,
        tables=tables,
    )
    return {
        'format': 'apache-ossie-slice.v1',
        'ossie_version': OSSIE_SPEC_VERSION,
        **docs,
    }


def _parse_dataset_source(source_str: str, fallback_name: str) -> tuple[str, str, str]:
    raw = str(source_str or '').strip()
    if ':' in raw:
        source_id, rest = raw.split(':', 1)
    else:
        source_id, rest = 'default', raw
    if '.' in rest:
        schema, table = rest.split('.', 1)
    else:
        schema, table = 'public', rest or fallback_name
    return source_id.strip() or 'default', schema.strip() or 'public', table.strip() or fallback_name


def _split_expr(expr: str) -> tuple[str, str]:
    text = str(expr or '').strip()
    if '.' in text:
        ds, col = text.rsplit('.', 1)
        return ds.strip(), col.strip()
    return '', text


def import_ossie_bundle(
    *,
    ontology_yaml: str,
    mapping_yaml: str | None = None,
    model_yaml: str | None = None,
) -> OntologySpec:
    """Import an Apache Ossie YAML bundle into the internal OntologySpec IR."""
    try:
        ont_doc = yaml.safe_load(ontology_yaml) or {}
        map_doc = yaml.safe_load(mapping_yaml) if mapping_yaml else {}
        mod_doc = yaml.safe_load(model_yaml) if model_yaml else {}
    except yaml.YAMLError:
        raise AutoDataGraphError('invalid_ossie_yaml') from None
    if not isinstance(ont_doc, dict) or not isinstance(ont_doc.get('ontology'), list):
        raise AutoDataGraphError('invalid_ossie_ontology')

    raw_entries = ont_doc.get('ontology') or []
    value_types: dict[str, dict[str, Any]] = {}
    entity_entries: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict) or not entry.get('concept'):
            continue
        if entry.get('type') == 'ValueType':
            value_types[str(entry['concept'])] = entry
        elif entry.get('type') == 'EntityType':
            entity_entries.append(entry)

    entity_names = {str(e['concept']) for e in entity_entries}
    concepts: list[OntologyConcept] = []
    relations: list[OntologyRelation] = []
    seen_relations: set[str] = set()
    rules: list[OntologyRule] = []

    for req in ont_doc.get('requires') or []:
        if isinstance(req, str) and req.strip():
            rules.append(OntologyRule(rule_kind='constraint', target_id=None, name='global_constraint', expression=req.strip(), dialect='ossie'))

    for e in entity_entries:
        cname = str(e['concept'])
        key_names = [str(k) for k in (e.get('identify_by') or []) if str(k).strip()]
        props: list[OntologyProperty] = []
        seen_props: set[str] = set()

        for rel in e.get('relationships') or []:
            if not isinstance(rel, dict) or not rel.get('name'):
                continue
            rname = str(rel['name'])
            roles = rel.get('roles') or []
            target_concept = str(roles[0].get('concept', '')) if roles and isinstance(roles[0], dict) else ''
            if not target_concept:
                continue
            if target_concept in entity_names:
                if rname not in seen_relations:
                    seen_relations.add(rname)
                    mult = rel.get('multiplicity')
                    if mult not in {'OneToOne', 'ManyToOne', 'OneToMany', 'ManyToMany'}:
                        mult = None
                    relations.append(
                        OntologyRelation(
                            name=rname,
                            source_concept=cname,
                            target_concept=target_concept,
                            description=str(rel.get('description') or ''),
                            iri=rel.get('iri'),
                            multiplicity=mult,
                            verbalizes=[str(v) for v in (rel.get('verbalizes') or []) if str(v).strip()],
                        )
                    )
            else:
                if rname in key_names or rname in seen_props:
                    continue
                seen_props.add(rname)
                vt = value_types.get(target_concept) or {}
                dt = (vt.get('extends') or [target_concept])[0] if isinstance(vt.get('extends'), list) else target_concept
                props.append(
                    OntologyProperty(
                        name=rname,
                        datatype=_ossie_datatype(str(dt)),
                        description=str(rel.get('description') or vt.get('description') or ''),
                        iri=rel.get('iri') or vt.get('iri'),
                        is_label=(rname == 'label'),
                        is_alias=(rname in {'alias', 'aliases'}),
                    )
                )

        ai_ctx = e.get('ai_context') if isinstance(e.get('ai_context'), dict) else {}
        synonyms = [str(s) for s in (ai_ctx.get('synonyms') or []) if str(s).strip()]
        concepts.append(
            OntologyConcept(
                name=cname,
                kind='entity',
                description=str(e.get('description') or ''),
                iri=e.get('iri'),
                extends=[str(x) for x in (e.get('extends') or []) if str(x).strip()],
                key_names=key_names,
                surface_names=synonyms,
                properties=props,
            )
        )
        for idx, req in enumerate(e.get('requires') or []):
            if isinstance(req, str) and req.strip():
                rules.append(OntologyRule(rule_kind='constraint', target_id=cname, name=f'{cname}_constraint_{idx + 1}', expression=req.strip(), dialect='ossie'))
        for idx, drv in enumerate(e.get('derived_by') or []):
            if isinstance(drv, str) and drv.strip():
                rules.append(OntologyRule(rule_kind='derivation', target_id=cname, name=f'{cname}_derivation_{idx + 1}', expression=drv.strip(), dialect='ossie'))

    # Parse semantic_model datasets & metrics
    dataset_sources: dict[str, tuple[str, str, str]] = {}
    if isinstance(mod_doc, dict):
        for ds in mod_doc.get('datasets') or []:
            if isinstance(ds, dict) and ds.get('name'):
                dataset_sources[str(ds['name'])] = _parse_dataset_source(str(ds.get('source') or ''), str(ds['name']))
        for mrule in mod_doc.get('metrics') or []:
            if isinstance(mrule, dict) and mrule.get('name'):
                expr = mrule.get('expression')
                sql_expr = expr.get('sql') if isinstance(expr, dict) else str(expr or '')
                if sql_expr:
                    rules.append(
                        OntologyRule(
                            rule_kind='metric',
                            target_id=None,
                            name=str(mrule['name']),
                            expression=str(sql_expr),
                            dialect='sql',
                            description=str(mrule.get('description') or ''),
                        )
                    )

    # Parse mapping.yaml into OntologyMappings
    mappings: list[OntologyMapping] = []
    if isinstance(map_doc, dict):
        for cm in map_doc.get('concept_mappings') or []:
            if not isinstance(cm, dict) or cm.get('concept') not in entity_names:
                continue
            cname = str(cm['concept'])
            prop_links_by_key: dict[tuple[str, tuple[str, ...]], dict[str, str]] = {}
            rel_links: list[dict[str, Any]] = []

            for lm in cm.get('link_mappings') or []:
                if not isinstance(lm, dict):
                    continue
                parent_refs = (lm.get('object_mapping') or {}).get('referent_mappings') or []
                src_ds = ''
                src_cols: list[str] = []
                for ref in parent_refs:
                    ds_name, col = _split_expr(ref.get('expression', ''))
                    if ds_name:
                        src_ds = ds_name
                    if col:
                        src_cols.append(col)
                for child in lm.get('children') or []:
                    if not isinstance(child, dict):
                        continue
                    rname = str(child.get('relationship') or '')
                    child_om = child.get('object_mapping') or {}
                    if rname in seen_relations and child_om.get('referent_mappings'):
                        tgt_cols = [_split_expr(ref.get('expression', ''))[1] for ref in child_om['referent_mappings']]
                        tgt_cols = [c for c in tgt_cols if c]
                        if src_cols and tgt_cols:
                            src_id, schema, tbl = dataset_sources.get(src_ds, ('default', 'public', src_ds or cname))
                            rel_links.append({
                                'relation': rname,
                                'source_id': src_id,
                                'schema': schema,
                                'table': tbl,
                                'source_key_columns': src_cols,
                                'target_key_columns': tgt_cols,
                            })
                    elif child_om.get('expression'):
                        ds_name, col = _split_expr(child_om['expression'])
                        eff_ds = ds_name or src_ds
                        if col and rname:
                            prop_links_by_key.setdefault((eff_ds, tuple(src_cols)), {})[rname] = col

            for om in cm.get('object_mappings') or []:
                if not isinstance(om, dict):
                    continue
                refs = om.get('referent_mappings') or []
                ds_name = ''
                key_cols: list[str] = []
                for ref in refs:
                    d, col = _split_expr(ref.get('expression', ''))
                    if d:
                        ds_name = d
                    if col:
                        key_cols.append(col)
                if not key_cols:
                    continue
                src_id, schema, tbl = dataset_sources.get(ds_name, ('default', 'public', ds_name or cname))
                linked_props = dict(prop_links_by_key.get((ds_name, tuple(key_cols)), {}))
                label_col = linked_props.pop('label', None)
                en_col = linked_props.pop('english_name', None)
                desc_col = linked_props.pop('description', None)
                mappings.append(
                    OntologyMapping(
                        target_kind='entity',
                        target_id=cname,
                        source_id=src_id,
                        schema=schema,
                        table=tbl,
                        key_columns=key_cols,
                        label_column=label_col,
                        english_name_column=en_col,
                        description_column=desc_col,
                        properties_map=linked_props,
                    )
                )

            for rl in rel_links:
                mappings.append(
                    OntologyMapping(
                        target_kind='relation',
                        target_id=rl['relation'],
                        source_id=rl['source_id'],
                        schema=rl['schema'],
                        table=rl['table'],
                        source_key_columns=rl['source_key_columns'],
                        target_key_columns=rl['target_key_columns'],
                    )
                )

    ai_root = ont_doc.get('ai_context') if isinstance(ont_doc.get('ai_context'), dict) else {}
    return OntologySpec(
        name=str(ont_doc.get('name') or 'ImportedOssieOntology'),
        description=str(ont_doc.get('description') or ''),
        purpose=str(ai_root.get('instructions') or ''),
        prefixes={str(k): str(v) for k, v in (ont_doc.get('prefixes') or {}).items()},
        concepts=concepts,
        relations=relations,
        mappings=mappings,
        rules=rules,
    )
