"""Explicit table/column and declared-constraint metadata graph, independent of row facts."""
from __future__ import annotations

from .contracts import canonical, digest


def metadata_id(domain, source, *parts):
    return 'meta:' + digest(domain, source, *parts)[:24]


class MetadataGraph:
    """In-memory declaration graph renderer (replaces SQLite GraphStore for metadata views)."""

    def __init__(self):
        self._nodes: dict[str, dict] = {}
        self._edges: dict[str, dict] = {}

    def add_node(self, nid: str, kind: str, label: str, *, domain: str, scope: str = 'public', binding: str = ''):
        node = self._nodes.get(nid)
        if node is None:
            node = {
                'id': nid,
                'kind': kind,
                'layer': 'metadata',
                'label': label,
                'aliases': [],
                'properties': {},
                'status': 'accepted',
                'support_ids': [],
                'conflicts': [],
                '_scopes': set(),
            }
            self._nodes[nid] = node
        node['_scopes'].add(scope)
        sid = digest(domain, 'NodeExistence', nid, binding)
        if sid not in node['support_ids']:
            node['support_ids'].append(sid)

    def set_property(self, nid: str, name: str, value, *, domain: str, binding: str = ''):
        node = self._nodes.get(nid)
        if node is None:
            return
        if name == 'label':
            node['label'] = value
        else:
            node['properties'][name] = value
        sid = digest(domain, 'PropertyValue', nid, name, canonical(value), binding)
        if sid not in node['support_ids']:
            node['support_ids'].append(sid)

    def add_edge(self, source: str, relation: str, target: str, *, domain: str,
                 qualifiers: dict | None = None, scope: str = 'public', binding: str = ''):
        quals = dict(qualifiers or {})
        payload = {'source': source, 'relation': relation, 'target': target}
        if quals:
            payload['qualifiers'] = quals
        eid = digest(domain, 'Edge', canonical(payload))
        edge = self._edges.get(eid)
        if edge is None:
            edge = {
                'id': eid,
                'source': source,
                'relation': relation,
                'target': target,
                'qualifiers': quals,
                'status': 'accepted',
                'support_ids': [],
                '_scopes': set(),
            }
            self._edges[eid] = edge
        edge['_scopes'].add(scope)
        sid = digest(domain, 'EdgeSupport', eid, binding)
        if sid not in edge['support_ids']:
            edge['support_ids'].append(sid)

    def view(self, scopes=('public',), *, domain: str = 'default'):
        allowed = set(scopes)
        visible_nodes = []
        visible_ids = set()
        for nid in sorted(self._nodes):
            node = self._nodes[nid]
            if not (node['_scopes'] & allowed):
                continue
            visible_ids.add(nid)
            visible_nodes.append({
                'id': node['id'],
                'kind': node['kind'],
                'layer': node['layer'],
                'label': node['label'],
                'aliases': list(node['aliases']),
                'properties': dict(node['properties']),
                'status': node['status'],
                'support_ids': sorted(node['support_ids']),
                'conflicts': list(node['conflicts']),
            })
        visible_edges = []
        for eid in sorted(self._edges):
            edge = self._edges[eid]
            if not (edge['_scopes'] & allowed):
                continue
            if edge['source'] not in visible_ids or edge['target'] not in visible_ids:
                continue
            visible_edges.append({
                'id': edge['id'],
                'source': edge['source'],
                'relation': edge['relation'],
                'target': edge['target'],
                'qualifiers': dict(edge['qualifiers']),
                'status': edge['status'],
                'support_ids': sorted(edge['support_ids']),
            })
        return {
            'nodes': visible_nodes,
            'edges': visible_edges,
            'claims': [],
            'facts': [],
            'supports': [],
            'publications': [],
            'historical': False,
        }


def publish_metadata(target: MetadataGraph, adapter, domain: str = 'default') -> int:
    """Populate a MetadataGraph from an adapter's declared schema catalog."""
    tables = adapter.describe()
    excel = adapter.capabilities().product == 'excel_memory'
    available = {(t.qualified_name, c.name) for t in tables for c in t.columns}
    for table in tables:
        db = metadata_id(domain, table.source_id)
        sch = metadata_id(domain, table.source_id, table.schema_name)
        tid = metadata_id(domain, table.source_id, table.qualified_name)
        target.add_node(db, 'Workbook' if excel else 'Database', table.source_id, domain=domain, binding=db)
        target.add_node(tid, 'Worksheet' if excel else 'Table', table.name, domain=domain, binding=tid)
        if table.comment:
            target.set_property(tid, 'description', table.comment[:2000], domain=domain, binding=tid)
        if excel:
            target.add_edge(db, 'has_sheet', tid, domain=domain, binding=tid)
        else:
            target.add_node(sch, 'Schema', table.schema_name, domain=domain, binding=sch)
            target.add_edge(db, 'has_schema', sch, domain=domain, binding=tid)
            target.add_edge(sch, 'has_table', tid, domain=domain, binding=tid)
        for column in table.columns:
            cid = metadata_id(domain, table.source_id, table.qualified_name, column.name)
            target.add_node(cid, 'Column', column.name, domain=domain, binding=cid)
            for name, value in [
                ('qualified_name', table.source_id + '.' + table.qualified_name + '.' + column.name),
                ('data_type', column.data_type),
                ('nullable', column.nullable),
                ('primary_key', column.primary_key),
            ]:
                target.set_property(cid, name, value, domain=domain, binding=cid)
            if column.comment:
                target.set_property(cid, 'description', column.comment[:2000], domain=domain, binding=cid)
            target.add_edge(tid, 'sheet_has_column' if excel else 'table_has_column', cid, domain=domain, binding=cid)
        constraints = [('unique', str(index), columns, None) for index, columns in enumerate(table.unique_keys)]
        primary = [c.name for c in table.columns if c.primary_key]
        if primary:
            constraints.append(('primary_key', 'primary_key', primary, None))
        constraints.extend(('foreign_key', fk.name, fk.columns, fk) for fk in table.foreign_keys)
        for kind, name, columns, fk in constraints:
            constraint = metadata_id(domain, table.source_id, table.qualified_name, 'constraint', kind, name)
            target.add_node(constraint, 'Constraint', name, domain=domain, binding=constraint)
            target.set_property(constraint, 'kind', kind, domain=domain, binding=constraint)
            target.add_edge(tid, 'has_constraint', constraint, domain=domain, binding=constraint)
            for position, column in enumerate(columns, 1):
                target.add_edge(
                    constraint,
                    'constraint_column',
                    metadata_id(domain, table.source_id, table.qualified_name, column),
                    domain=domain,
                    qualifiers={'column_position': position},
                    binding=constraint,
                )
            if fk is None:
                continue
            for position, (source_col, target_col) in enumerate(zip(fk.columns, fk.target_columns), 1):
                target_table = fk.target_schema + '.' + fk.target_table
                if (target_table, target_col) not in available:
                    continue
                remote = metadata_id(domain, table.source_id, target_table, target_col)
                target.add_edge(
                    constraint,
                    'constraint_target',
                    remote,
                    domain=domain,
                    qualifiers={'column_position': position},
                    binding=constraint,
                )
                target.add_edge(
                    metadata_id(domain, table.source_id, table.qualified_name, source_col),
                    'declared_fk',
                    remote,
                    domain=domain,
                    qualifiers={'relation_group': constraint, 'column_position': position},
                    binding=tid,
                )
    return len(tables)
