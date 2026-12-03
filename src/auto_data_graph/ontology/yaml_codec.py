"""Human-friendly YAML serialization and safe parsing for OntologySpec.

YAML serves as the ergonomic editing representation in the Workbench and CLI,
while the 6 relational tables in SQLite remain the versioned system of record.
"""
from __future__ import annotations

from typing import Any

import yaml

from auto_data_graph.errors import AutoDataGraphError

from .models import OntologySpec

MAX_ONTOLOGY_YAML_BYTES = 2 * 1024 * 1024


class _StrictSafeLoader(yaml.SafeLoader):
    """YAML safe loader that rejects anchors/aliases and custom tags."""


def _forbid_alias(loader, node):  # pragma: no cover - defensive hook
    raise AutoDataGraphError('yaml_alias_or_tag_forbidden')


def _check_no_aliases_or_tags(text: str) -> None:
    if len(text.encode('utf-8')) > MAX_ONTOLOGY_YAML_BYTES:
        raise AutoDataGraphError('invalid_ontology_yaml')
    try:
        tokens = list(yaml.scan(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError:
        raise AutoDataGraphError('invalid_yaml') from None
    for tok in tokens:
        if isinstance(tok, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken)):
            raise AutoDataGraphError('yaml_alias_or_tag_forbidden')


def _prune_defaults(obj: Any) -> Any:
    """Trim empty optional noise so edited YAML stays concise and readable."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if v is None or v == '' or v == [] or v == {}:
                continue
            cleaned[k] = _prune_defaults(v)
        return cleaned
    if isinstance(obj, list):
        return [_prune_defaults(item) for item in obj]
    return obj


def ontology_to_yaml(spec: OntologySpec) -> str:
    """Render an OntologySpec into clean, human-editable YAML."""
    raw = spec.model_dump(mode='json', by_alias=True)
    ordered: dict[str, Any] = {
        'name': raw.get('name') or 'ProjectOntology',
    }
    if raw.get('description'):
        ordered['description'] = raw['description']
    if raw.get('purpose'):
        ordered['purpose'] = raw['purpose']
    if raw.get('prefixes'):
        ordered['prefixes'] = raw['prefixes']

    concepts_out: list[dict[str, Any]] = []
    for c in raw.get('concepts') or []:
        entry: dict[str, Any] = {'name': c['name']}
        if c.get('display_name'):
            entry['display_name'] = c['display_name']
        if c.get('original_type') and c['original_type'] != c['name']:
            entry['original_type'] = c['original_type']
        if c.get('kind') and c['kind'] != 'entity':
            entry['kind'] = c['kind']
        if c.get('description'):
            entry['description'] = c['description']
        if c.get('key_names'):
            entry['key_names'] = c['key_names']
        if c.get('surface_names'):
            entry['surface_names'] = c['surface_names']
        if c.get('extends'):
            entry['extends'] = c['extends']
        if c.get('identity_scope') and c['identity_scope'] != 'unknown':
            entry['identity_scope'] = c['identity_scope']
        if c.get('identity_domain'):
            entry['identity_domain'] = c['identity_domain']
        if c.get('identity_context_keys'):
            entry['identity_context_keys'] = c['identity_context_keys']
        if c.get('materialization_mode') and c['materialization_mode'] != 'materialized':
            entry['materialization_mode'] = c['materialization_mode']
        if c.get('properties'):
            entry['properties'] = [_prune_defaults(p) for p in c['properties']]
        concepts_out.append(entry)
    ordered['concepts'] = concepts_out

    relations_out: list[dict[str, Any]] = []
    for r in raw.get('relations') or []:
        entry = {
            'name': r['name'],
            **({'display_name': r['display_name']} if r.get('display_name') else {}),
            **({'original_type': r['original_type']} if r.get('original_type') and r['original_type'] != r['name'] else {}),
            'source_concept': r['source_concept'],
            'target_concept': r['target_concept'],
        }
        if r.get('relation_role') and r['relation_role'] != 'auto':
            entry['relation_role'] = r['relation_role']
        if r.get('hierarchy_orientation'):
            entry['hierarchy_orientation'] = r['hierarchy_orientation']
        if r.get('multiplicity'):
            entry['multiplicity'] = r['multiplicity']
        if r.get('description'):
            entry['description'] = r['description']
        for flag in ('allow_self_links', 'acyclic', 'is_transitive', 'is_symmetric'):
            if r.get(flag):
                entry[flag] = True
        if r.get('inverse_of'):
            entry['inverse_of'] = r['inverse_of']
        relations_out.append(entry)
    ordered['relations'] = relations_out

    mappings_out: list[dict[str, Any]] = []
    for m in raw.get('mappings') or []:
        entry = {
            'target_kind': m['target_kind'],
            'target_id': m['target_id'],
            'source_id': m['source_id'],
            'schema': m.get('schema') or 'public',
            'table': m['table'],
        }
        if m.get('mapping_kind') and m['mapping_kind'] != 'row':
            entry['mapping_kind'] = m['mapping_kind']
        for key in (
            'key_columns',
            'label_column',
            'english_name_column',
            'description_column',
            'alias_columns',
            'display_columns',
            'properties_map',
            'constant_properties',
            'identity_qualifiers',
            'hierarchy_position_roles',
            'context_columns',
            'column',
            'label',
            'aliases',
            'semantic_annotations',
            'source_key_columns',
            'target_key_columns',
            'source_metadata',
            'target_metadata',
            'metadata_basis',
            'source_lookup',
            'target_lookup',
            'predicate',
            'evidence_refs',
        ):
            val = m.get(key)
            if val not in (None, '', [], {}):
                entry[key] = _prune_defaults(val)
        bc = m.get('business_context')
        if isinstance(bc, dict) and (bc.get('status') not in (None, 'unknown') or bc.get('columns') or bc.get('values')):
            entry['business_context'] = _prune_defaults(bc)
        if m.get('equal_endpoints') and m['equal_endpoints'] != 'error':
            entry['equal_endpoints'] = m['equal_endpoints']
        mappings_out.append(entry)
    ordered['mappings'] = mappings_out

    if raw.get('rules'):
        ordered['rules'] = [_prune_defaults(rule) for rule in raw['rules']]

    return yaml.safe_dump(
        ordered,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=120,
    )


def ontology_from_yaml(yaml_text: str) -> OntologySpec:
    """Safely parse and validate an OntologySpec from YAML text."""
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise AutoDataGraphError('invalid_ontology_yaml')
    _check_no_aliases_or_tags(yaml_text)
    try:
        parsed = yaml.load(yaml_text, Loader=_StrictSafeLoader)
    except yaml.YAMLError:
        raise AutoDataGraphError('invalid_yaml') from None
    if not isinstance(parsed, dict):
        raise AutoDataGraphError('invalid_yaml_mapping')
    try:
        return OntologySpec.model_validate(parsed)
    except Exception:
        raise AutoDataGraphError('invalid_ontology_spec') from None
