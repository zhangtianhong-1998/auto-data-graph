"""Relational SQLite store for versioned unified ontologies and physical mappings.

Uses 6 standard SQL tables (portable to PostgreSQL):
- ontology_version
- ontology_concept
- ontology_property
- ontology_relation
- ontology_mapping
- ontology_rule
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from auto_data_graph.construction.paths import io_path
from auto_data_graph.errors import AutoDataGraphError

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

_DDL = """
CREATE TABLE IF NOT EXISTS ontology_schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ontology_version (
    version_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    parent_version_id TEXT,
    status TEXT NOT NULL,
    origin TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    ontology_digest TEXT NOT NULL,
    access_fingerprint TEXT NOT NULL DEFAULT '',
    prefixes_json TEXT NOT NULL DEFAULT '{}',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    materialized_graph_version TEXT,
    diagnostics_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    seq INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_ontology_version_project_seq
    ON ontology_version (project_id, seq);

CREATE INDEX IF NOT EXISTS ix_ontology_version_project_status
    ON ontology_version (project_id, status);

CREATE TABLE IF NOT EXISTS ontology_concept (
    version_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    concept_id TEXT NOT NULL,
    name TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    original_type TEXT,
    kind TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    iri TEXT,
    extends_json TEXT NOT NULL DEFAULT '[]',
    key_names_json TEXT NOT NULL DEFAULT '[]',
    identity_scope TEXT NOT NULL DEFAULT 'unknown',
    identity_domain TEXT,
    identity_context_keys_json TEXT NOT NULL DEFAULT '[]',
    identity_evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    identity_explanations_json TEXT NOT NULL DEFAULT '[]',
    surface_names_json TEXT NOT NULL DEFAULT '[]',
    disjoint_with_json TEXT NOT NULL DEFAULT '[]',
    display_mode TEXT NOT NULL DEFAULT 'auto',
    materialization_mode TEXT NOT NULL DEFAULT 'materialized',
    PRIMARY KEY (version_id, name),
    FOREIGN KEY (version_id) REFERENCES ontology_version(version_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ontology_property (
    version_id TEXT NOT NULL,
    concept_name TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    name TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    datatype TEXT NOT NULL DEFAULT 'String',
    description TEXT NOT NULL DEFAULT '',
    iri TEXT,
    is_label INTEGER NOT NULL DEFAULT 0,
    is_alias INTEGER NOT NULL DEFAULT 0,
    is_identity_qualifier INTEGER NOT NULL DEFAULT 0,
    qualifier_role TEXT,
    nullable INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (version_id, concept_name, name),
    FOREIGN KEY (version_id, concept_name)
        REFERENCES ontology_concept(version_id, name) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ontology_relation (
    version_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    relation_id TEXT NOT NULL,
    name TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    original_type TEXT,
    source_concept TEXT NOT NULL,
    target_concept TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    iri TEXT,
    relation_role TEXT NOT NULL DEFAULT 'auto',
    hierarchy_orientation TEXT,
    multiplicity TEXT,
    verbalizes_json TEXT NOT NULL DEFAULT '[]',
    allow_self_links INTEGER NOT NULL DEFAULT 0,
    acyclic INTEGER NOT NULL DEFAULT 0,
    is_transitive INTEGER NOT NULL DEFAULT 0,
    is_symmetric INTEGER NOT NULL DEFAULT 0,
    inverse_of TEXT,
    PRIMARY KEY (version_id, name),
    FOREIGN KEY (version_id) REFERENCES ontology_version(version_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS ontology_mapping (
    version_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    mapping_id TEXT NOT NULL,
    target_kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    schema_name TEXT NOT NULL DEFAULT 'public',
    table_name TEXT NOT NULL,
    mapping_kind TEXT NOT NULL DEFAULT 'row',
    predicate_json TEXT,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (version_id, ordinal),
    FOREIGN KEY (version_id) REFERENCES ontology_version(version_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_ontology_mapping_table
    ON ontology_mapping (version_id, source_id, schema_name, table_name);

CREATE TABLE IF NOT EXISTS ontology_rule (
    version_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    rule_id TEXT NOT NULL,
    rule_kind TEXT NOT NULL,
    target_id TEXT,
    name TEXT NOT NULL,
    expression TEXT NOT NULL,
    dialect TEXT NOT NULL DEFAULT 'ossie',
    description TEXT NOT NULL DEFAULT '',
    trigger_keywords_json TEXT NOT NULL DEFAULT '[]',
    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (version_id, ordinal),
    FOREIGN KEY (version_id) REFERENCES ontology_version(version_id) ON DELETE CASCADE
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def ontology_db_path(output_dir: str | Path) -> Path:
    return io_path(Path(output_dir) / 'ontology' / 'ontology.sqlite')


class OntologyStore:
    """Versioned relational store for project ontologies backed by SQLite.

    Initializes the SQLite file lazily on first write (or migration of an
    existing file) so read-only checks never leave empty 0-row databases on disk.
    """

    def __init__(self, path: str | Path):
        self.path = io_path(Path(path))
        self._schema_ready = False

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        if self._schema_ready:
            return
        conn.executescript(_DDL)
        self._migrate_columns(conn)
        conn.execute(
            "INSERT OR REPLACE INTO ontology_schema_meta(key, value) VALUES ('schema_version', ?)",
            (str(ONTOLOGY_SCHEMA_VERSION),),
        )
        self._schema_ready = True

    @staticmethod
    def _migrate_columns(conn: sqlite3.Connection) -> None:
        """Idempotently add newer display/variant columns to existing SQLite databases."""
        additions = {
            'ontology_concept': (
                ("display_name", "TEXT NOT NULL DEFAULT ''"),
                ("original_type", "TEXT"),
            ),
            'ontology_property': (
                ("display_name", "TEXT NOT NULL DEFAULT ''"),
            ),
            'ontology_relation': (
                ("display_name", "TEXT NOT NULL DEFAULT ''"),
                ("original_type", "TEXT"),
            ),
        }
        for table, cols in additions.items():
            existing = {r['name'] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()}
            for col_name, col_def in cols:
                if col_name not in existing:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {col_name} {col_def}')

    @contextmanager
    def _connect(self, *, create: bool = True) -> Iterator[sqlite3.Connection]:
        if create:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('PRAGMA journal_mode = WAL')
        try:
            self._ensure_schema(conn)
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_version(
        self,
        project_id: str,
        spec: OntologySpec | dict[str, Any],
        *,
        parent_version_id: str | None = None,
        status: str = 'draft',
        origin: str = 'discovered',
        access_fingerprint: str = '',
        materialized_graph_version: str | None = None,
        diagnostics: list[dict[str, Any]] | None = None,
        activate: bool = False,
    ) -> OntologyVersionRecord:
        validated = spec if isinstance(spec, OntologySpec) else OntologySpec.model_validate(spec)
        spec_digest = validated.ontology_digest()
        created_at = _now()
        diags = list(diagnostics or [])

        with self._connect() as conn:
            row = conn.execute(
                'SELECT COALESCE(MAX(seq), 0) AS max_seq FROM ontology_version WHERE project_id = ?',
                (project_id,),
            ).fetchone()
            seq = int(row['max_seq']) + 1
            version_id = f'ont_v{seq}'

            if parent_version_id is not None:
                parent_exists = conn.execute(
                    'SELECT 1 FROM ontology_version WHERE version_id = ? AND project_id = ?',
                    (parent_version_id, project_id),
                ).fetchone()
                if not parent_exists:
                    raise AutoDataGraphError('ontology_parent_not_found')

            effective_status = 'active' if activate else status
            if activate:
                conn.execute(
                    "UPDATE ontology_version SET status = 'archived' WHERE project_id = ? AND status = 'active'",
                    (project_id,),
                )

            conn.execute(
                """
                INSERT INTO ontology_version (
                    version_id, project_id, parent_version_id, status, origin,
                    name, description, purpose, rationale, ontology_digest,
                    access_fingerprint, prefixes_json, evidence_refs_json,
                    materialized_graph_version, diagnostics_json, created_at, seq
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_id,
                    project_id,
                    parent_version_id,
                    effective_status,
                    origin,
                    validated.name,
                    validated.description,
                    validated.purpose,
                    validated.rationale,
                    spec_digest,
                    access_fingerprint,
                    _dumps(validated.prefixes),
                    _dumps(validated.evidence_refs),
                    materialized_graph_version,
                    _dumps(diags),
                    created_at,
                    seq,
                ),
            )

            for idx, concept in enumerate(validated.concepts):
                conn.execute(
                    """
                    INSERT INTO ontology_concept (
                        version_id, ordinal, concept_id, name, display_name, original_type,
                        kind, description, iri,
                        extends_json, key_names_json, identity_scope, identity_domain,
                        identity_context_keys_json, identity_evidence_refs_json,
                        identity_explanations_json, surface_names_json,
                        disjoint_with_json, display_mode, materialization_mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_id,
                        idx,
                        concept.concept_id,
                        concept.name,
                        concept.display_name,
                        concept.original_type,
                        concept.kind,
                        concept.description,
                        concept.iri,
                        _dumps(concept.extends),
                        _dumps(concept.key_names),
                        concept.identity_scope,
                        concept.identity_domain,
                        _dumps(concept.identity_context_keys),
                        _dumps(concept.identity_evidence_refs),
                        _dumps([e.model_dump(mode='json') for e in concept.identity_explanations]),
                        _dumps(concept.surface_names),
                        _dumps(concept.disjoint_with),
                        concept.display_mode,
                        concept.materialization_mode,
                    ),
                )
                for p_idx, prop in enumerate(concept.properties):
                    conn.execute(
                        """
                        INSERT INTO ontology_property (
                            version_id, concept_name, ordinal, name, display_name, datatype, description,
                            iri, is_label, is_alias, is_identity_qualifier, qualifier_role, nullable
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            version_id,
                            concept.name,
                            p_idx,
                            prop.name,
                            prop.display_name,
                            prop.datatype,
                            prop.description,
                            prop.iri,
                            int(prop.is_label),
                            int(prop.is_alias),
                            int(prop.is_identity_qualifier),
                            prop.qualifier_role,
                            int(prop.nullable),
                        ),
                    )

            for idx, rel in enumerate(validated.relations):
                conn.execute(
                    """
                    INSERT INTO ontology_relation (
                        version_id, ordinal, relation_id, name, display_name, original_type,
                        source_concept, target_concept,
                        description, iri, relation_role, hierarchy_orientation, multiplicity,
                        verbalizes_json, allow_self_links, acyclic, is_transitive,
                        is_symmetric, inverse_of
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_id,
                        idx,
                        rel.relation_id,
                        rel.name,
                        rel.display_name,
                        rel.original_type,
                        rel.source_concept,
                        rel.target_concept,
                        rel.description,
                        rel.iri,
                        rel.relation_role,
                        rel.hierarchy_orientation,
                        rel.multiplicity,
                        _dumps(rel.verbalizes),
                        int(rel.allow_self_links),
                        int(rel.acyclic),
                        int(rel.is_transitive),
                        int(rel.is_symmetric),
                        rel.inverse_of,
                    ),
                )

            for idx, mapping in enumerate(validated.mappings):
                payload = mapping.model_dump(mode='json', by_alias=True)
                conn.execute(
                    """
                    INSERT INTO ontology_mapping (
                        version_id, ordinal, mapping_id, target_kind, target_id,
                        source_id, schema_name, table_name, mapping_kind, predicate_json, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_id,
                        idx,
                        mapping.mapping_id,
                        mapping.target_kind,
                        mapping.target_id,
                        mapping.source_id,
                        mapping.schema_name,
                        mapping.table,
                        mapping.mapping_kind,
                        _dumps(mapping.predicate) if mapping.predicate is not None else None,
                        _dumps(payload),
                    ),
                )

            for idx, rule in enumerate(validated.rules):
                conn.execute(
                    """
                    INSERT INTO ontology_rule (
                        version_id, ordinal, rule_id, rule_kind, target_id, name,
                        expression, dialect, description, trigger_keywords_json, evidence_refs_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_id,
                        idx,
                        rule.rule_id,
                        rule.rule_kind,
                        rule.target_id,
                        rule.name,
                        rule.expression,
                        rule.dialect,
                        rule.description,
                        _dumps(rule.trigger_keywords),
                        _dumps(rule.evidence_refs),
                    ),
                )

        return OntologyVersionRecord(
            version_id=version_id,
            project_id=project_id,
            parent_version_id=parent_version_id,
            status=effective_status,  # type: ignore[arg-type]
            origin=origin,  # type: ignore[arg-type]
            ontology_digest=spec_digest,
            access_fingerprint=access_fingerprint,
            materialized_graph_version=materialized_graph_version,
            diagnostics=diags,
            created_at=created_at,
            spec=validated,
        )

    def _load_record(self, conn: sqlite3.Connection, row: sqlite3.Row) -> OntologyVersionRecord:
        version_id = row['version_id']
        prop_rows = conn.execute(
            'SELECT * FROM ontology_property WHERE version_id = ? ORDER BY concept_name, ordinal',
            (version_id,),
        ).fetchall()
        props_by_concept: dict[str, list[OntologyProperty]] = defaultdict(list)
        for pr in prop_rows:
            pr_keys = pr.keys()
            props_by_concept[pr['concept_name']].append(
                OntologyProperty(
                    name=pr['name'],
                    display_name=pr['display_name'] if 'display_name' in pr_keys else '',
                    datatype=pr['datatype'],
                    description=pr['description'],
                    iri=pr['iri'],
                    is_label=bool(pr['is_label']),
                    is_alias=bool(pr['is_alias']),
                    is_identity_qualifier=bool(pr['is_identity_qualifier']),
                    qualifier_role=pr['qualifier_role'],
                    nullable=bool(pr['nullable']),
                )
            )

        concept_rows = conn.execute(
            'SELECT * FROM ontology_concept WHERE version_id = ? ORDER BY ordinal',
            (version_id,),
        ).fetchall()
        concepts = [
            OntologyConcept(
                concept_id=cr['concept_id'],
                name=cr['name'],
                display_name=cr['display_name'] if 'display_name' in cr.keys() else '',
                original_type=cr['original_type'] if 'original_type' in cr.keys() else None,
                kind=cr['kind'],
                description=cr['description'],
                iri=cr['iri'],
                extends=json.loads(cr['extends_json']),
                key_names=json.loads(cr['key_names_json']),
                identity_scope=cr['identity_scope'],
                identity_domain=cr['identity_domain'],
                identity_context_keys=json.loads(cr['identity_context_keys_json']),
                identity_evidence_refs=json.loads(cr['identity_evidence_refs_json']),
                identity_explanations=json.loads(cr['identity_explanations_json']),
                surface_names=json.loads(cr['surface_names_json']),
                disjoint_with=json.loads(cr['disjoint_with_json']),
                display_mode=cr['display_mode'],
                materialization_mode=cr['materialization_mode'],
                properties=props_by_concept.get(cr['name'], []),
            )
            for cr in concept_rows
        ]

        rel_rows = conn.execute(
            'SELECT * FROM ontology_relation WHERE version_id = ? ORDER BY ordinal',
            (version_id,),
        ).fetchall()
        relations = [
            OntologyRelation(
                relation_id=rr['relation_id'],
                name=rr['name'],
                display_name=rr['display_name'] if 'display_name' in rr.keys() else '',
                original_type=rr['original_type'] if 'original_type' in rr.keys() else None,
                source_concept=rr['source_concept'],
                target_concept=rr['target_concept'],
                description=rr['description'],
                iri=rr['iri'],
                relation_role=rr['relation_role'],
                hierarchy_orientation=rr['hierarchy_orientation'],
                multiplicity=rr['multiplicity'],
                verbalizes=json.loads(rr['verbalizes_json']),
                allow_self_links=bool(rr['allow_self_links']),
                acyclic=bool(rr['acyclic']),
                is_transitive=bool(rr['is_transitive']),
                is_symmetric=bool(rr['is_symmetric']),
                inverse_of=rr['inverse_of'],
            )
            for rr in rel_rows
        ]

        map_rows = conn.execute(
            'SELECT payload_json FROM ontology_mapping WHERE version_id = ? ORDER BY ordinal',
            (version_id,),
        ).fetchall()
        mappings = [OntologyMapping.model_validate(json.loads(mr['payload_json'])) for mr in map_rows]

        rule_rows = conn.execute(
            'SELECT * FROM ontology_rule WHERE version_id = ? ORDER BY ordinal',
            (version_id,),
        ).fetchall()
        rules = [
            OntologyRule(
                rule_id=r['rule_id'],
                rule_kind=r['rule_kind'],
                target_id=r['target_id'],
                name=r['name'],
                expression=r['expression'],
                dialect=r['dialect'],
                description=r['description'],
                trigger_keywords=json.loads(r['trigger_keywords_json']),
                evidence_refs=json.loads(r['evidence_refs_json']),
            )
            for r in rule_rows
        ]

        spec = OntologySpec(
            name=row['name'],
            description=row['description'],
            purpose=row['purpose'],
            prefixes=json.loads(row['prefixes_json']),
            concepts=concepts,
            relations=relations,
            mappings=mappings,
            rules=rules,
            evidence_refs=json.loads(row['evidence_refs_json']),
            rationale=row['rationale'],
        )
        return OntologyVersionRecord(
            version_id=row['version_id'],
            project_id=row['project_id'],
            parent_version_id=row['parent_version_id'],
            status=row['status'],
            origin=row['origin'],
            ontology_digest=row['ontology_digest'],
            access_fingerprint=row['access_fingerprint'],
            materialized_graph_version=row['materialized_graph_version'],
            diagnostics=json.loads(row['diagnostics_json']),
            created_at=row['created_at'],
            spec=spec,
        )

    def get_version(self, project_id: str, version_id: str) -> OntologyVersionRecord:
        if not self.path.is_file():
            raise AutoDataGraphError('ontology_version_not_found')
        with self._connect(create=False) as conn:
            row = conn.execute(
                'SELECT * FROM ontology_version WHERE project_id = ? AND version_id = ?',
                (project_id, version_id),
            ).fetchone()
            if row is None:
                raise AutoDataGraphError('ontology_version_not_found')
            return self._load_record(conn, row)

    def get_active(self, project_id: str) -> OntologyVersionRecord | None:
        if not self.path.is_file():
            return None
        with self._connect(create=False) as conn:
            row = conn.execute(
                "SELECT * FROM ontology_version WHERE project_id = ? AND status = 'active' ORDER BY seq DESC LIMIT 1",
                (project_id,),
            ).fetchone()
            if row is None:
                return None
            return self._load_record(conn, row)

    def get_latest(self, project_id: str) -> OntologyVersionRecord | None:
        if not self.path.is_file():
            return None
        with self._connect(create=False) as conn:
            row = conn.execute(
                'SELECT * FROM ontology_version WHERE project_id = ? ORDER BY seq DESC LIMIT 1',
                (project_id,),
            ).fetchone()
            if row is None:
                return None
            return self._load_record(conn, row)

    def list_versions(self, project_id: str) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        with self._connect(create=False) as conn:
            rows = conn.execute(
                """
                SELECT v.*,
                       (SELECT COUNT(*) FROM ontology_concept c WHERE c.version_id = v.version_id) AS concept_count,
                       (SELECT COUNT(*) FROM ontology_relation r WHERE r.version_id = v.version_id) AS relation_count,
                       (SELECT COUNT(*) FROM ontology_mapping m WHERE m.version_id = v.version_id) AS mapping_count,
                       (SELECT COUNT(*) FROM ontology_rule rl WHERE rl.version_id = v.version_id) AS rule_count
                FROM ontology_version v
                WHERE v.project_id = ?
                ORDER BY v.seq DESC
                """,
                (project_id,),
            ).fetchall()
            result = []
            for r in rows:
                diags = json.loads(r['diagnostics_json'])
                result.append({
                    'version_id': r['version_id'],
                    'project_id': r['project_id'],
                    'parent_version_id': r['parent_version_id'],
                    'status': r['status'],
                    'origin': r['origin'],
                    'name': r['name'],
                    'ontology_digest': r['ontology_digest'],
                    'access_fingerprint': r['access_fingerprint'],
                    'materialized_graph_version': r['materialized_graph_version'],
                    'diagnostics_count': len(diags),
                    'concept_count': int(r['concept_count']),
                    'relation_count': int(r['relation_count']),
                    'mapping_count': int(r['mapping_count']),
                    'rule_count': int(r['rule_count']),
                    'created_at': r['created_at'],
                })
            return result

    def mark_status(
        self,
        project_id: str,
        version_id: str,
        status: str,
        *,
        materialized_graph_version: str | None = None,
        diagnostics: list[dict[str, Any]] | None = None,
        access_fingerprint: str | None = None,
        activate: bool = False,
    ) -> OntologyVersionRecord:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT * FROM ontology_version WHERE project_id = ? AND version_id = ?',
                (project_id, version_id),
            ).fetchone()
            if row is None:
                raise AutoDataGraphError('ontology_version_not_found')
            effective_status = 'active' if activate else status
            if activate:
                conn.execute(
                    "UPDATE ontology_version SET status = 'archived' WHERE project_id = ? AND status = 'active' AND version_id != ?",
                    (project_id, version_id),
                )
            new_graph_ver = materialized_graph_version if materialized_graph_version is not None else row['materialized_graph_version']
            new_diags = _dumps(diagnostics) if diagnostics is not None else row['diagnostics_json']
            new_fp = access_fingerprint if access_fingerprint is not None else row['access_fingerprint']
            conn.execute(
                """
                UPDATE ontology_version
                SET status = ?, materialized_graph_version = ?, diagnostics_json = ?, access_fingerprint = ?
                WHERE project_id = ? AND version_id = ?
                """,
                (effective_status, new_graph_ver, new_diags, new_fp, project_id, version_id),
            )
            updated = conn.execute(
                'SELECT * FROM ontology_version WHERE project_id = ? AND version_id = ?',
                (project_id, version_id),
            ).fetchone()
            return self._load_record(conn, updated)

    def table_ontology_bindings(
        self,
        project_id: str,
        *,
        version_id: str | None = None,
    ) -> dict[tuple[str, str, str], dict[str, list[dict[str, Any]]]]:
        """Return reverse index (source_id, schema, table) -> {physical_column: [binding...]}."""
        record = self.get_version(project_id, version_id) if version_id else self.get_active(project_id)
        if record is None:
            return {}
        concepts = record.spec.concept_map()
        bindings: dict[tuple[str, str, str], dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))

        def add(source_id: str, schema: str, table: str, col: str, entry: dict[str, Any]) -> None:
            bucket = bindings[(source_id, schema, table)][col]
            if entry not in bucket:
                bucket.append(entry)

        for m in record.spec.mappings:
            key = (m.source_id, m.schema_name, m.table)
            if m.target_kind == 'metadata_column' and m.column:
                add(*key, m.column, {'kind': 'concept_column', 'concept': m.target_id, 'role': 'metadata_column', 'mapping_id': m.mapping_id})
                continue
            if m.target_kind == 'entity':
                concept = concepts.get(m.target_id)
                key_names = concept.key_names if concept else []
                for idx, col in enumerate(m.key_columns):
                    kname = key_names[idx] if idx < len(key_names) else f'key_{idx}'
                    add(*key, col, {'kind': 'entity', 'concept': m.target_id, 'property': kname, 'role': 'identity_key', 'mapping_id': m.mapping_id})
                if m.label_column:
                    add(*key, m.label_column, {'kind': 'entity', 'concept': m.target_id, 'property': 'label', 'role': 'label', 'mapping_id': m.mapping_id})
                if m.english_name_column:
                    add(*key, m.english_name_column, {'kind': 'entity', 'concept': m.target_id, 'property': 'english_name', 'role': 'english_name', 'mapping_id': m.mapping_id})
                if m.description_column:
                    add(*key, m.description_column, {'kind': 'entity', 'concept': m.target_id, 'property': 'description', 'role': 'description', 'mapping_id': m.mapping_id})
                for col in m.alias_columns:
                    add(*key, col, {'kind': 'entity', 'concept': m.target_id, 'property': 'alias', 'role': 'alias', 'mapping_id': m.mapping_id})
                for prop_name, col in m.properties_map.items():
                    add(*key, col, {'kind': 'entity', 'concept': m.target_id, 'property': prop_name, 'role': 'property', 'mapping_id': m.mapping_id})
                for dim, col in (m.business_context.columns or {}).items():
                    add(*key, col, {'kind': 'entity', 'concept': m.target_id, 'property': dim, 'role': 'business_context', 'mapping_id': m.mapping_id})
            elif m.target_kind == 'relation':
                for col in m.source_key_columns:
                    add(*key, col, {'kind': 'relation', 'relation': m.target_id, 'role': 'source_key', 'mapping_id': m.mapping_id})
                for col in m.target_key_columns:
                    add(*key, col, {'kind': 'relation', 'relation': m.target_id, 'role': 'target_key', 'mapping_id': m.mapping_id})
                for prop_name, col in m.properties_map.items():
                    add(*key, col, {'kind': 'relation', 'relation': m.target_id, 'property': prop_name, 'role': 'relation_property', 'mapping_id': m.mapping_id})
                for end, lookup in (('source_lookup', m.source_lookup), ('target_lookup', m.target_lookup)):
                    if lookup is None or lookup.source_id == '__base_graph__':
                        continue
                    lkey = (lookup.source_id, lookup.schema_name, lookup.table)
                    for col in lookup.match_columns:
                        add(*lkey, col, {'kind': 'relation', 'relation': m.target_id, 'role': f'{end}_match', 'mapping_id': m.mapping_id})
                    for col in lookup.key_columns:
                        add(*lkey, col, {'kind': 'relation', 'relation': m.target_id, 'role': f'{end}_key', 'mapping_id': m.mapping_id})

        return {tbl: dict(cols) for tbl, cols in bindings.items()}
