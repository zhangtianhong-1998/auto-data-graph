"""Pure-Python OWL 2 (Turtle & JSON-LD) exporter and prior-skeleton importer.

Exports:
- `export_owl_turtle(spec)` -> OWL 2 / RDFS / SKOS Turtle (`.ttl`)
- `export_owl_jsonld(spec)` -> OWL 2 / RDFS / SKOS JSON-LD dict (`.jsonld`)

Imports:
- `import_owl(content, format='auto')` -> prior OntologySpec skeleton
  (`concepts` with `iri`, `extends`, `disjoint_with`, `surface_names`,
  `properties`, and `relations` with `is_transitive`, `is_symmetric`,
  `inverse_of`) ready for physical wide-table grounding.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import re
from typing import Any, Literal

from auto_data_graph.errors import AutoDataGraphError

from .models import (
    OntologyConcept,
    OntologyProperty,
    OntologyRelation,
    OntologySpec,
)

DEFAULT_BASE_IRI = 'https://auto-data-graph.local/ontology#'

_XSD_BY_TYPE = {
    'string': 'xsd:string',
    'integer': 'xsd:integer',
    'int': 'xsd:integer',
    'decimal': 'xsd:decimal',
    'float': 'xsd:double',
    'double': 'xsd:double',
    'boolean': 'xsd:boolean',
    'bool': 'xsd:boolean',
    'date': 'xsd:date',
    'time': 'xsd:time',
    'datetime': 'xsd:dateTime',
    'datetimetz': 'xsd:dateTimeStamp',
}

_TYPE_BY_XSD = {
    'string': 'String',
    'integer': 'Integer',
    'int': 'Integer',
    'long': 'Integer',
    'decimal': 'Decimal',
    'double': 'Float',
    'float': 'Float',
    'boolean': 'Boolean',
    'date': 'Date',
    'time': 'Time',
    'dateTime': 'DateTime',
    'dateTimeStamp': 'DateTimeTz',
}


def _escape_ttl_str(value: str) -> str:
    return (
        str(value)
        .replace('\\', '\\\\')
        .replace('"', '\\"')
        .replace('\n', '\\n')
        .replace('\r', '\\r')
    )


def _local_id(name: str) -> str:
    cleaned = re.sub(r'[^0-9A-Za-z_\-\u4e00-\u9fff]+', '_', str(name or '').strip()).strip('_')
    return cleaned or 'Entity'


def _term_iri(raw_iri: str | None, name: str, prefixes: dict[str, str], base_prefix: str = 'adg') -> str:
    if raw_iri:
        text = raw_iri.strip()
        if text.startswith(('http://', 'https://', 'urn:')):
            return f'<{text}>'
        if ':' in text and text.split(':', 1)[0] in prefixes:
            return text
    return f'{base_prefix}:{_local_id(name)}'


def _full_uri(term: str, prefixes: dict[str, str], base_iri: str) -> str:
    text = term.strip()
    if text.startswith('<') and text.endswith('>'):
        return text[1:-1]
    if text.startswith(('http://', 'https://', 'urn:')):
        return text
    if ':' in text:
        pfx, local = text.split(':', 1)
        if pfx in prefixes:
            return prefixes[pfx] + local
    return base_iri + _local_id(text)


def _local_name_from_uri(uri: str) -> str:
    text = uri.strip()
    if text.startswith('<') and text.endswith('>'):
        text = text[1:-1]
    if '#' in text:
        return text.rsplit('#', 1)[1]
    if '/' in text and text.startswith(('http://', 'https://')):
        return text.rsplit('/', 1)[1]
    if ':' in text:
        return text.split(':', 1)[1]
    return text


def export_owl_turtle(spec: OntologySpec, *, base_iri: str = DEFAULT_BASE_IRI) -> str:
    """Serialize an OntologySpec to standard OWL 2 / RDFS / SKOS Turtle."""
    prefixes: OrderedDict[str, str] = OrderedDict([
        ('owl', 'http://www.w3.org/2002/07/owl#'),
        ('rdf', 'http://www.w3.org/1999/02/22-rdf-syntax-ns#'),
        ('rdfs', 'http://www.w3.org/2000/01/rdf-schema#'),
        ('xsd', 'http://www.w3.org/2001/XMLSchema#'),
        ('skos', 'http://www.w3.org/2004/02/skos/core#'),
        ('adg', base_iri),
    ])
    for pfx, uri in spec.prefixes.items():
        if pfx not in prefixes:
            prefixes[pfx] = uri

    lines: list[str] = [f'@prefix {pfx}: <{uri}> .' for pfx, uri in prefixes.items()]
    lines.append('')
    ont_uri = base_iri.rstrip('#/')
    lines.append(f'<{ont_uri}> a owl:Ontology ;')
    lines.append(f'    rdfs:label "{_escape_ttl_str(spec.name)}" ;')
    if spec.description:
        lines.append(f'    rdfs:comment "{_escape_ttl_str(spec.description)}" ;')
    lines[-1] = lines[-1].rstrip(' ;') + ' .'
    lines.append('')

    concept_iris: dict[str, str] = {}
    for c in spec.concepts:
        if c.kind != 'entity':
            continue
        ciri = _term_iri(c.iri, c.name, prefixes)
        concept_iris[c.name] = ciri
        stmts = [f'{ciri} a owl:Class', f'rdfs:label "{_escape_ttl_str(c.name)}"']
        if c.description:
            stmts.append(f'rdfs:comment "{_escape_ttl_str(c.description)}"')
        for parent in c.extends:
            parent_iri = _term_iri(None, parent, prefixes)
            stmts.append(f'rdfs:subClassOf {parent_iri}')
        for disj in c.disjoint_with:
            disj_iri = _term_iri(None, disj, prefixes)
            stmts.append(f'owl:disjointWith {disj_iri}')
        for alias in c.surface_names:
            stmts.append(f'skos:altLabel "{_escape_ttl_str(alias)}"')
        lines.append(' ;\n    '.join(stmts) + ' .')
        lines.append('')

    # DatatypeProperties from concept properties
    emitted_props: set[str] = set()
    for c in spec.concepts:
        if c.kind != 'entity':
            continue
        ciri = concept_iris[c.name]
        for prop in c.properties:
            prop_key = f'{c.name}_{prop.name}' if prop.name in emitted_props else prop.name
            emitted_props.add(prop.name)
            piri = _term_iri(prop.iri, prop_key, prefixes)
            xsd = _XSD_BY_TYPE.get(prop.datatype.lower(), 'xsd:string')
            stmts = [
                f'{piri} a owl:DatatypeProperty',
                f'rdfs:label "{_escape_ttl_str(prop.name)}"',
                f'rdfs:domain {ciri}',
                f'rdfs:range {xsd}',
            ]
            if prop.description:
                stmts.append(f'rdfs:comment "{_escape_ttl_str(prop.description)}"')
            lines.append(' ;\n    '.join(stmts) + ' .')
            lines.append('')

    # ObjectProperties from relations
    rel_iris: dict[str, str] = {r.name: _term_iri(r.iri, r.name, prefixes) for r in spec.relations}
    for rel in spec.relations:
        riri = rel_iris[rel.name]
        types = ['owl:ObjectProperty']
        if rel.is_transitive:
            types.append('owl:TransitiveProperty')
        if rel.is_symmetric:
            types.append('owl:SymmetricProperty')
        if rel.multiplicity in {'OneToOne', 'ManyToOne'}:
            types.append('owl:FunctionalProperty')
        stmts = [
            f'{riri} a {", ".join(types)}',
            f'rdfs:label "{_escape_ttl_str(rel.name)}"',
        ]
        if rel.source_concept in concept_iris:
            stmts.append(f'rdfs:domain {concept_iris[rel.source_concept]}')
        if rel.target_concept in concept_iris:
            stmts.append(f'rdfs:range {concept_iris[rel.target_concept]}')
        if rel.description:
            stmts.append(f'rdfs:comment "{_escape_ttl_str(rel.description)}"')
        if rel.inverse_of:
            inv_iri = rel_iris.get(rel.inverse_of, _term_iri(None, rel.inverse_of, prefixes))
            stmts.append(f'owl:inverseOf {inv_iri}')
        lines.append(' ;\n    '.join(stmts) + ' .')
        lines.append('')

    return '\n'.join(lines).rstrip() + '\n'


def export_owl_jsonld(spec: OntologySpec, *, base_iri: str = DEFAULT_BASE_IRI) -> dict[str, Any]:
    """Serialize an OntologySpec to standard OWL 2 / RDFS / SKOS JSON-LD."""
    prefixes: dict[str, str] = {
        'owl': 'http://www.w3.org/2002/07/owl#',
        'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
        'rdfs': 'http://www.w3.org/2000/01/rdf-schema#',
        'xsd': 'http://www.w3.org/2001/XMLSchema#',
        'skos': 'http://www.w3.org/2004/02/skos/core#',
        'adg': base_iri,
        **spec.prefixes,
    }
    graph: list[dict[str, Any]] = [{
        '@id': base_iri.rstrip('#/'),
        '@type': 'owl:Ontology',
        'rdfs:label': spec.name,
        **({'rdfs:comment': spec.description} if spec.description else {}),
    }]
    concept_uris: dict[str, str] = {}
    for c in spec.concepts:
        if c.kind != 'entity':
            continue
        uri = _full_uri(c.iri or f'adg:{_local_id(c.name)}', prefixes, base_iri)
        concept_uris[c.name] = uri
        node: dict[str, Any] = {
            '@id': uri,
            '@type': 'owl:Class',
            'rdfs:label': c.name,
        }
        if c.description:
            node['rdfs:comment'] = c.description
        if c.extends:
            node['rdfs:subClassOf'] = [{'@id': _full_uri(f'adg:{_local_id(p)}', prefixes, base_iri)} for p in c.extends]
        if c.disjoint_with:
            node['owl:disjointWith'] = [{'@id': _full_uri(f'adg:{_local_id(d)}', prefixes, base_iri)} for d in c.disjoint_with]
        if c.surface_names:
            node['skos:altLabel'] = list(c.surface_names)
        graph.append(node)

    for c in spec.concepts:
        if c.kind != 'entity':
            continue
        for prop in c.properties:
            puri = _full_uri(prop.iri or f'adg:{_local_id(c.name)}_{_local_id(prop.name)}', prefixes, base_iri)
            xsd = _XSD_BY_TYPE.get(prop.datatype.lower(), 'xsd:string')
            graph.append({
                '@id': puri,
                '@type': 'owl:DatatypeProperty',
                'rdfs:label': prop.name,
                'rdfs:domain': {'@id': concept_uris[c.name]},
                'rdfs:range': {'@id': xsd},
                **({'rdfs:comment': prop.description} if prop.description else {}),
            })

    rel_uris = {r.name: _full_uri(r.iri or f'adg:{_local_id(r.name)}', prefixes, base_iri) for r in spec.relations}
    for rel in spec.relations:
        types = ['owl:ObjectProperty']
        if rel.is_transitive:
            types.append('owl:TransitiveProperty')
        if rel.is_symmetric:
            types.append('owl:SymmetricProperty')
        if rel.multiplicity in {'OneToOne', 'ManyToOne'}:
            types.append('owl:FunctionalProperty')
        rnode: dict[str, Any] = {
            '@id': rel_uris[rel.name],
            '@type': types if len(types) > 1 else types[0],
            'rdfs:label': rel.name,
        }
        if rel.source_concept in concept_uris:
            rnode['rdfs:domain'] = {'@id': concept_uris[rel.source_concept]}
        if rel.target_concept in concept_uris:
            rnode['rdfs:range'] = {'@id': concept_uris[rel.target_concept]}
        if rel.description:
            rnode['rdfs:comment'] = rel.description
        if rel.inverse_of:
            rnode['owl:inverseOf'] = {'@id': rel_uris.get(rel.inverse_of, _full_uri(rel.inverse_of, prefixes, base_iri))}
        graph.append(rnode)

    return {'@context': prefixes, '@graph': graph}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _ref_id(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get('@id') or item.get('@value') or '')
    return str(item or '')


def _import_owl_jsonld(data: dict[str, Any], name_override: str | None = None) -> OntologySpec:
    ctx = data.get('@context') if isinstance(data.get('@context'), dict) else {}
    prefixes = {str(k): str(v) for k, v in ctx.items() if isinstance(v, str)}
    nodes = data.get('@graph') if isinstance(data.get('@graph'), list) else [data]

    ont_name = name_override or 'ImportedOWLOntology'
    ont_desc = ''
    classes: OrderedDict[str, dict[str, Any]] = OrderedDict()
    uri_to_class: dict[str, str] = {}
    datatype_props: list[dict[str, Any]] = []
    object_props: list[dict[str, Any]] = []

    for node in nodes:
        if not isinstance(node, dict):
            continue
        types = {_local_name_from_uri(str(t)) for t in _as_list(node.get('@type'))}
        nid = str(node.get('@id') or '')
        label = str(_as_list(node.get('rdfs:label'))[0]) if node.get('rdfs:label') else _local_name_from_uri(nid)
        comment = str(_as_list(node.get('rdfs:comment'))[0]) if node.get('rdfs:comment') else ''
        if 'Ontology' in types:
            if not name_override and label:
                ont_name = label
            if comment:
                ont_desc = comment
            continue
        if 'Class' in types:
            cname = label or _local_name_from_uri(nid)
            if not cname:
                continue
            classes[cname] = {
                'name': cname,
                'iri': nid or None,
                'description': comment,
                'extends': [_local_name_from_uri(_ref_id(x)) for x in _as_list(node.get('rdfs:subClassOf')) if _ref_id(x)],
                'disjoint_with': [_local_name_from_uri(_ref_id(x)) for x in _as_list(node.get('owl:disjointWith')) if _ref_id(x)],
                'surface_names': [str(x) for x in _as_list(node.get('skos:altLabel')) if str(x).strip()],
                'props': [],
            }
            if nid:
                uri_to_class[nid] = cname
                uri_to_class[_local_name_from_uri(nid)] = cname
        elif 'DatatypeProperty' in types:
            datatype_props.append({'node': node, 'nid': nid, 'label': label, 'comment': comment})
        elif 'ObjectProperty' in types:
            object_props.append({'node': node, 'nid': nid, 'label': label, 'comment': comment, 'types': types})

    for dp in datatype_props:
        node = dp['node']
        domains = [_ref_id(x) for x in _as_list(node.get('rdfs:domain')) if _ref_id(x)]
        ranges = [_local_name_from_uri(_ref_id(x)) for x in _as_list(node.get('rdfs:range')) if _ref_id(x)]
        dt = _TYPE_BY_XSD.get(ranges[0], 'String') if ranges else 'String'
        for dom in domains:
            cname = uri_to_class.get(dom) or uri_to_class.get(_local_name_from_uri(dom))
            if cname and cname in classes:
                pname = dp['label'] or _local_name_from_uri(dp['nid'])
                if pname and all(p.name != pname for p in classes[cname]['props']):
                    classes[cname]['props'].append(
                        OntologyProperty(name=pname, datatype=dt, description=dp['comment'], iri=dp['nid'] or None)
                    )

    relations: list[OntologyRelation] = []
    seen_rels: set[str] = set()
    for op in object_props:
        node = op['node']
        rname = op['label'] or _local_name_from_uri(op['nid'])
        if not rname or rname in seen_rels:
            continue
        domains = [_ref_id(x) for x in _as_list(node.get('rdfs:domain')) if _ref_id(x)]
        ranges = [_ref_id(x) for x in _as_list(node.get('rdfs:range')) if _ref_id(x)]
        if not (domains and ranges):
            continue
        src = uri_to_class.get(domains[0]) or uri_to_class.get(_local_name_from_uri(domains[0]))
        dst = uri_to_class.get(ranges[0]) or uri_to_class.get(_local_name_from_uri(ranges[0]))
        if not (src and dst and src in classes and dst in classes):
            continue
        seen_rels.add(rname)
        inv = _ref_id(_as_list(node.get('owl:inverseOf'))[0]) if node.get('owl:inverseOf') else None
        relations.append(
            OntologyRelation(
                name=rname,
                source_concept=src,
                target_concept=dst,
                description=op['comment'],
                iri=op['nid'] or None,
                multiplicity='ManyToOne' if 'FunctionalProperty' in op['types'] else None,
                verbalizes=[f'{{{src}}} {rname} {{{dst}}}'],
                is_transitive='TransitiveProperty' in op['types'],
                is_symmetric='SymmetricProperty' in op['types'],
                inverse_of=_local_name_from_uri(inv) if inv else None,
            )
        )

    concepts = [
        OntologyConcept(
            name=c['name'],
            kind='entity',
            description=c['description'],
            iri=c['iri'],
            extends=c['extends'],
            disjoint_with=c['disjoint_with'],
            surface_names=c['surface_names'],
            properties=c['props'],
        )
        for c in classes.values()
    ]
    user_prefixes = {k: v for k, v in prefixes.items() if k not in {'owl', 'rdf', 'rdfs', 'xsd', 'skos', 'adg'}}
    return OntologySpec(
        name=ont_name,
        description=ont_desc,
        prefixes=user_prefixes,
        concepts=concepts,
        relations=relations,
    )


_PREFIX_RE = re.compile(r'^\s*@?prefix\s+([A-Za-z0-9_\-]*):\s*<([^>]+)>\s*\.?\s*$', re.I)


def _split_ttl_top(text: str, sep: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_str = False
    in_uri = False
    escape = False
    for ch in text:
        if escape:
            buf.append(ch)
            escape = False
            continue
        if in_str:
            buf.append(ch)
            if ch == '\\':
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if in_uri:
            buf.append(ch)
            if ch == '>':
                in_uri = False
            continue
        if ch == '"':
            in_str = True
            buf.append(ch)
        elif ch == '<':
            in_uri = True
            buf.append(ch)
        elif ch == sep:
            parts.append(''.join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append(''.join(buf))
    return parts


def _parse_ttl_literal(token: str) -> str:
    text = token.strip()
    if text.startswith('"'):
        m = re.match(r'^"((?:\\.|[^"\\])*)"', text)
        if m:
            raw = m.group(1)
            return raw.replace('\\n', '\n').replace('\\r', '\r').replace('\\"', '"').replace('\\\\', '\\')
    return text


def _import_owl_turtle(content: str, name_override: str | None = None) -> OntologySpec:
    prefixes: dict[str, str] = {}
    body_lines: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        pm = _PREFIX_RE.match(stripped)
        if pm:
            prefixes[pm.group(1)] = pm.group(2)
        else:
            body_lines.append(line)

    graph_nodes: list[dict[str, Any]] = []
    raw_blocks = _split_ttl_top('\n'.join(body_lines), '.')
    for block in raw_blocks:
        stmt = block.strip()
        if not stmt:
            continue
        po_parts = _split_ttl_top(stmt, ';')
        first = po_parts[0].strip()
        tokens = first.split(None, 2)
        if len(tokens) < 3:
            continue
        subj = tokens[0]
        pred_objs: list[tuple[str, str]] = [(tokens[1], tokens[2])]
        for part in po_parts[1:]:
            p = part.strip()
            if not p:
                continue
            ptoks = p.split(None, 1)
            if len(ptoks) == 2:
                pred_objs.append((ptoks[0], ptoks[1]))

        subj_uri = _full_uri(subj, prefixes, prefixes.get('adg', DEFAULT_BASE_IRI))
        node: dict[str, Any] = {'@id': subj_uri}
        for pred, obj_text in pred_objs:
            objs = [o.strip() for o in _split_ttl_top(obj_text, ',') if o.strip()]
            if pred in {'a', 'rdf:type'}:
                node.setdefault('@type', []).extend(objs)
            elif pred in {'rdfs:label', 'rdfs:comment', 'skos:altLabel'}:
                vals = [_parse_ttl_literal(o) for o in objs]
                node.setdefault(pred, []).extend(vals)
            elif pred in {'rdfs:subClassOf', 'owl:disjointWith', 'rdfs:domain', 'rdfs:range', 'owl:inverseOf'}:
                refs = [{'@id': _full_uri(o, prefixes, prefixes.get('adg', DEFAULT_BASE_IRI))} for o in objs]
                node.setdefault(pred, []).extend(refs)
        graph_nodes.append(node)

    return _import_owl_jsonld({'@context': prefixes, '@graph': graph_nodes}, name_override=name_override)


def import_owl(
    content: str,
    *,
    format: Literal['auto', 'turtle', 'jsonld'] = 'auto',
    name: str | None = None,
) -> OntologySpec:
    """Import an external OWL 2 document (Turtle or JSON-LD) as a prior OntologySpec skeleton."""
    text = str(content or '').strip()
    if not text:
        raise AutoDataGraphError('empty_owl_document')
    fmt = format
    if fmt == 'auto':
        fmt = 'jsonld' if text.startswith('{') or text.startswith('[') else 'turtle'
    if fmt == 'jsonld':
        try:
            parsed = json.loads(text)
        except ValueError:
            raise AutoDataGraphError('invalid_owl_jsonld') from None
        if not isinstance(parsed, dict):
            raise AutoDataGraphError('invalid_owl_jsonld')
        return _import_owl_jsonld(parsed, name_override=name)
    return _import_owl_turtle(text, name_override=name)
