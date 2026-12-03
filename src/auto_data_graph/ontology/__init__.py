"""Unified ontology layer: relational storage, GraphDraft compiler, Ossie, OWL, and YAML adapters."""
from .compiler import (
    build_display_schema,
    consolidate_ontology_variants,
    derive_concept_display_name,
    derive_relation_display_name,
    enrich_ontology_display_names,
    identity_contract_diff,
    ontology_from_drafts,
    ontology_from_published_graph,
    ontology_to_draft,
    strip_definition_variant,
)
from .models import (
    ONTOLOGY_SCHEMA_VERSION,
    OntologyConcept,
    OntologyMapping,
    OntologyProperty,
    OntologyRelation,
    OntologyRule,
    OntologySpec,
    OntologyVersionRecord,
)
from .ossie import (
    OSSIE_SPEC_VERSION,
    export_ossie_bundle,
    export_ossie_slice,
    import_ossie_bundle,
)
from .owl import (
    DEFAULT_BASE_IRI,
    export_owl_jsonld,
    export_owl_turtle,
    import_owl,
)
from .materialize import (
    capture_ontology_from_workspace,
    ensure_project_ontology,
    materialize_ontology_version,
    published_graph_type_counts,
)
from .store import OntologyStore, ontology_db_path
from .yaml_codec import ontology_from_yaml, ontology_to_yaml

__all__ = [
    'DEFAULT_BASE_IRI',
    'ONTOLOGY_SCHEMA_VERSION',
    'OSSIE_SPEC_VERSION',
    'OntologyConcept',
    'OntologyMapping',
    'OntologyProperty',
    'OntologyRelation',
    'OntologyRule',
    'OntologySpec',
    'OntologyStore',
    'OntologyVersionRecord',
    'build_display_schema',
    'capture_ontology_from_workspace',
    'consolidate_ontology_variants',
    'derive_concept_display_name',
    'derive_relation_display_name',
    'enrich_ontology_display_names',
    'ensure_project_ontology',
    'export_ossie_bundle',
    'export_ossie_slice',
    'export_owl_jsonld',
    'export_owl_turtle',
    'identity_contract_diff',
    'import_ossie_bundle',
    'import_owl',
    'materialize_ontology_version',
    'ontology_db_path',
    'ontology_from_drafts',
    'ontology_from_published_graph',
    'ontology_from_yaml',
    'ontology_to_draft',
    'ontology_to_yaml',
    'published_graph_type_counts',
    'strip_definition_variant',
]
