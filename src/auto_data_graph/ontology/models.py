"""Internal unified ontology and physical mapping IR.

This model serves as the single high-fidelity source of truth inside
auto-data-graph:
- Supports N:M mappings between logical concepts and physical tables/columns
  (splitting a wide table into multiple concepts, and unifying similar wide
  tables under a single concept).
- Preserves property-graph attributes, identity domains, applicability contexts,
  evidence provenance, and materialization mode.
- Carries optional IRI, inheritance, disjointness, and relation logical flags
  so the same store exports cleanly to both Apache Ossie and OWL 2.
"""
from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import AliasChoices, Field, field_validator, model_validator

from auto_data_graph.construction.models import (
    ApplicabilityMapping,
    ColumnEndpoint,
    EndpointLookup,
)
from auto_data_graph.contracts import StrictModel, canonical, digest
from auto_data_graph.documents.identity_explanations import IdentityExplanation

ONTOLOGY_SCHEMA_VERSION = 1

_SAFE_NAME_RE = re.compile(r'[^\s\x00-\x1f\x7f]+')


def _slug(value: str, fallback: str = 'item') -> str:
    cleaned = re.sub(r'\s+', '_', str(value or '').strip())
    return cleaned or fallback


class OntologyProperty(StrictModel):
    """Logical attribute slot belonging to an OntologyConcept."""

    name: str = Field(min_length=1, max_length=128)
    display_name: str = Field(default='', max_length=160)
    datatype: str = Field(default='String', min_length=1, max_length=64)
    description: str = Field(default='', max_length=4000)
    iri: str | None = Field(default=None, max_length=512)
    is_label: bool = False
    is_alias: bool = False
    is_identity_qualifier: bool = False
    qualifier_role: str | None = Field(default=None, max_length=128)
    nullable: bool = True


class OntologyConcept(StrictModel):
    """Logical entity type or semantic value type in the unified ontology."""

    concept_id: str = Field(default='', max_length=160)
    name: str = Field(min_length=1, max_length=160)
    display_name: str = Field(default='', max_length=160)
    original_type: str | None = Field(default=None, max_length=160)
    kind: Literal['entity', 'value'] = 'entity'
    description: str = Field(default='', max_length=4000)
    iri: str | None = Field(default=None, max_length=512)
    extends: list[str] = Field(default_factory=list, max_length=32)
    key_names: list[str] = Field(default_factory=list, max_length=32)
    identity_scope: Literal['unknown', 'global', 'scoped'] = 'unknown'
    identity_domain: str | None = Field(default=None, min_length=1, max_length=200)
    identity_context_keys: list[str] = Field(default_factory=list, max_length=32)
    identity_evidence_refs: list[str] = Field(default_factory=list, max_length=128)
    identity_explanations: list[IdentityExplanation] = Field(default_factory=list, max_length=128)
    surface_names: list[str] = Field(default_factory=list, max_length=64)
    disjoint_with: list[str] = Field(default_factory=list, max_length=32)
    display_mode: Literal['auto', 'identity', 'relations'] = 'auto'
    materialization_mode: Literal['materialized', 'virtual'] = 'materialized'
    properties: list[OntologyProperty] = Field(default_factory=list, max_length=256)

    @model_validator(mode='after')
    def normalize_and_validate(self):
        if not self.concept_id:
            object.__setattr__(self, 'concept_id', _slug(self.name, 'concept'))
        if len(set(self.key_names)) != len(self.key_names):
            raise ValueError('duplicate_identity_key_name')
        if len(set(self.identity_context_keys)) != len(self.identity_context_keys):
            raise ValueError('duplicate_identity_context_key')
        if self.identity_context_keys and not set(self.identity_context_keys) <= set(self.key_names):
            raise ValueError('identity_context_key_not_in_identity')
        if (self.identity_scope == 'scoped') != bool(self.identity_context_keys):
            raise ValueError('scoped_identity_requires_context_keys')
        if self.identity_domain is not None and not self.identity_domain.strip():
            raise ValueError('invalid_identity_domain')
        prop_names = [p.name for p in self.properties]
        if len(set(prop_names)) != len(prop_names):
            raise ValueError('duplicate_ontology_property')
        return self


class OntologyRelation(StrictModel):
    """Typed semantic relationship connecting two OntologyConcepts."""

    relation_id: str = Field(default='', max_length=160)
    name: str = Field(min_length=1, max_length=160)
    display_name: str = Field(default='', max_length=160)
    original_type: str | None = Field(default=None, max_length=160)
    source_concept: str = Field(min_length=1, max_length=160)
    target_concept: str = Field(min_length=1, max_length=160)
    description: str = Field(default='', max_length=4000)
    iri: str | None = Field(default=None, max_length=512)
    relation_role: Literal['auto', 'hierarchy', 'containment', 'dimension_slice', 'reference', 'association'] = 'auto'
    hierarchy_orientation: Literal['parent_to_child', 'child_to_parent', 'none'] | None = None
    multiplicity: Literal['OneToOne', 'ManyToOne', 'OneToMany', 'ManyToMany'] | None = None
    verbalizes: list[str] = Field(default_factory=list, max_length=16)
    allow_self_links: bool = False
    acyclic: bool = False
    is_transitive: bool = False
    is_symmetric: bool = False
    inverse_of: str | None = Field(default=None, max_length=100)

    @model_validator(mode='after')
    def normalize_id(self):
        if not self.relation_id:
            object.__setattr__(self, 'relation_id', _slug(self.name, 'relation'))
        return self


class OntologyMapping(StrictModel):
    """Executable N:M mapping binding a physical table/column to an entity or relation."""

    mapping_id: str = Field(default='', max_length=160)
    target_kind: Literal['entity', 'metadata_column', 'relation']
    target_id: str = Field(min_length=1, max_length=160)
    source_id: str = Field(min_length=1, max_length=128)
    schema_name: str = Field(default='public', alias='schema', max_length=128)
    table: str = Field(min_length=1, max_length=256)
    mapping_kind: Literal['row', 'metadata_column'] = 'row'
    predicate: dict[str, Any] | None = None

    # Entity row mapping fields
    key_columns: list[str] = Field(default_factory=list, max_length=32)
    label_column: str | None = None
    english_name_column: str | None = None
    description_column: str | None = None
    alias_columns: list[str] = Field(default_factory=list, max_length=32)
    display_columns: dict[str, str] = Field(default_factory=dict, max_length=32)
    properties_map: dict[str, str] = Field(
        default_factory=dict,
        validation_alias=AliasChoices('properties_map', 'properties'),
        max_length=128,
    )
    constant_properties: dict[str, str | int | float | bool] = Field(default_factory=dict, max_length=32)
    identity_qualifiers: dict[str, str] = Field(default_factory=dict, max_length=32)
    hierarchy_position_roles: dict[str, Literal['node', 'source', 'target', 'parent', 'child']] = Field(
        default_factory=dict, max_length=32
    )
    context_columns: list[str] = Field(default_factory=list, max_length=32)
    key_normalizers: dict[str, list[str]] = Field(default_factory=dict, max_length=32)
    business_context: ApplicabilityMapping = Field(
        default_factory=ApplicabilityMapping,
        validation_alias=AliasChoices('applicability', 'business_context'),
    )

    @field_validator('key_normalizers')
    @classmethod
    def check_key_normalizers(cls, value):
        from auto_data_graph.construction.fusion import validate_key_normalizers
        return validate_key_normalizers(value)

    # Metadata column mapping fields
    column: str | None = None
    label: str | None = None
    aliases: list[str] = Field(default_factory=list, max_length=32)
    semantic_annotations: dict[str, str | int | float | bool] = Field(default_factory=dict, max_length=32)

    # Relation mapping fields
    source_key_columns: list[str] = Field(default_factory=list, max_length=32)
    target_key_columns: list[str] = Field(default_factory=list, max_length=32)
    source_metadata: ColumnEndpoint | None = None
    target_metadata: ColumnEndpoint | None = None
    metadata_basis: Literal['schema_applies_to_rows', 'observed_non_null'] | None = None
    source_lookup: EndpointLookup | None = None
    target_lookup: EndpointLookup | None = None
    equal_endpoints: Literal['error', 'omit', 'include'] = 'error'

    evidence_refs: list[str] = Field(default_factory=list, max_length=128)

    @model_validator(mode='after')
    def normalize_and_check(self):
        if self.target_kind == 'metadata_column':
            if self.mapping_kind != 'metadata_column':
                object.__setattr__(self, 'mapping_kind', 'metadata_column')
            if not self.column:
                raise ValueError('metadata_column_requires_column')
        elif self.target_kind == 'entity':
            if self.mapping_kind == 'row' and not self.key_columns:
                raise ValueError('entity_mapping_requires_key_columns')
        elif self.target_kind == 'relation':
            if not (self.source_key_columns or self.source_metadata):
                raise ValueError('relation_mapping_requires_source_endpoint')
            if not (self.target_key_columns or self.target_metadata):
                raise ValueError('relation_mapping_requires_target_endpoint')
        if not self.mapping_id:
            basis = [
                self.target_kind,
                self.target_id,
                self.source_id,
                self.schema_name,
                self.table,
                self.column or '',
                self.key_columns,
                self.source_key_columns,
                self.target_key_columns,
                self.predicate,
            ]
            object.__setattr__(self, 'mapping_id', 'map_' + digest(basis)[:16])
        return self


class OntologyRule(StrictModel):
    """Constraint, derivation, or metric rule attached to the ontology."""

    rule_id: str = Field(default='', max_length=160)
    rule_kind: Literal['constraint', 'derivation', 'metric'] = 'constraint'
    target_id: str | None = Field(default=None, max_length=160)
    name: str = Field(min_length=1, max_length=160)
    expression: str = Field(min_length=1, max_length=4000)
    dialect: Literal['ossie', 'sql', 'datalog', 'shacl'] = 'ossie'
    description: str = Field(default='', max_length=4000)
    trigger_keywords: list[str] = Field(default_factory=list, max_length=32)
    evidence_refs: list[str] = Field(default_factory=list, max_length=128)

    @model_validator(mode='after')
    def normalize_id(self):
        if not self.rule_id:
            object.__setattr__(
                self,
                'rule_id',
                'rule_' + digest(self.rule_kind, self.target_id or '', self.name, self.expression)[:16],
            )
        return self


class OntologySpec(StrictModel):
    """Complete versionable unified ontology and physical mapping specification."""

    name: str = Field(default='ProjectOntology', min_length=1, max_length=160)
    description: str = Field(default='', max_length=4000)
    purpose: str = Field(default='', max_length=4000)
    prefixes: dict[str, str] = Field(default_factory=dict, max_length=64)
    concepts: list[OntologyConcept] = Field(default_factory=list, max_length=512)
    relations: list[OntologyRelation] = Field(default_factory=list, max_length=512)
    mappings: list[OntologyMapping] = Field(default_factory=list, max_length=2048)
    rules: list[OntologyRule] = Field(default_factory=list, max_length=512)
    evidence_refs: list[str] = Field(default_factory=list, max_length=1024)
    rationale: str = Field(default='', max_length=8000)

    @field_validator('prefixes')
    @classmethod
    def valid_prefixes(cls, value: dict[str, str]) -> dict[str, str]:
        for prefix, uri in value.items():
            if not prefix.strip() or not uri.strip():
                raise ValueError('invalid_ontology_prefix')
        return value

    @model_validator(mode='after')
    def coherent_ontology(self):
        concept_names = [c.name for c in self.concepts]
        if len(set(concept_names)) != len(concept_names):
            raise ValueError('duplicate_ontology_concept')
        relation_names = [r.name for r in self.relations]
        if len(set(relation_names)) != len(relation_names):
            raise ValueError('duplicate_ontology_relation')
        concept_set = set(concept_names)
        relation_set = set(relation_names)
        for rel in self.relations:
            if rel.source_concept not in concept_set or rel.target_concept not in concept_set:
                raise ValueError('unknown_ontology_relation_endpoint')
        for mapping in self.mappings:
            if mapping.target_kind in {'entity', 'metadata_column'} and mapping.target_id not in concept_set:
                raise ValueError('unknown_ontology_mapping_concept')
            if mapping.target_kind == 'relation' and mapping.target_id not in relation_set:
                raise ValueError('unknown_ontology_mapping_relation')
        return self

    def concept_map(self) -> dict[str, OntologyConcept]:
        return {c.name: c for c in self.concepts}

    def relation_map(self) -> dict[str, OntologyRelation]:
        return {r.name: r for r in self.relations}

    def ontology_digest(self) -> str:
        payload = self.model_dump(mode='json', by_alias=True)
        return digest('ontology_spec/v1', canonical(payload))


class OntologyVersionRecord(StrictModel):
    """Immutable stored ontology version with materialization linkage."""

    version_id: str = Field(min_length=1, max_length=64)
    project_id: str = Field(min_length=1, max_length=128)
    parent_version_id: str | None = None
    status: Literal['draft', 'validating', 'active', 'failed', 'archived'] = 'draft'
    origin: Literal['discovered', 'manual_edit', 'owl_import', 'ossie_import', 'rollback', 'workflow_merge'] = 'discovered'
    ontology_digest: str = Field(min_length=1)
    access_fingerprint: str = ''
    materialized_graph_version: str | None = None
    diagnostics: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str = Field(min_length=1)
    spec: OntologySpec

    def summary(self) -> dict[str, Any]:
        return {
            'version_id': self.version_id,
            'project_id': self.project_id,
            'parent_version_id': self.parent_version_id,
            'status': self.status,
            'origin': self.origin,
            'ontology_digest': self.ontology_digest,
            'access_fingerprint': self.access_fingerprint,
            'materialized_graph_version': self.materialized_graph_version,
            'diagnostics_count': len(self.diagnostics),
            'concept_count': len(self.spec.concepts),
            'relation_count': len(self.spec.relations),
            'mapping_count': len(self.spec.mappings),
            'rule_count': len(self.spec.rules),
            'name': self.spec.name,
            'created_at': self.created_at,
        }
