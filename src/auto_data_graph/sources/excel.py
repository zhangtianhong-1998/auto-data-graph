"""Read-only Excel input; no formula execution, network access, or staging files."""
from __future__ import annotations
from array import array
import hashlib
from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope
import time
import zipfile
from xml.etree import ElementTree as ET
import openpyxl
from openpyxl.utils import range_boundaries
from auto_data_graph.runtime.files import file_stamp
from auto_data_graph.contracts import TableSpec, ColumnSpec, QueryLimits
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.source_values import DateText, DateTimeText, TimeText, source_scalar
from auto_data_graph.query import QueryCompiler, SQLGuard
from auto_data_graph.query.compiler import ident, render_select
from auto_data_graph.query.predicate import ScopeConjunction
from .excel_temporal import TEMPORAL_TYPES, bind_comparisons
from .base import row_bytes
from .memory import MemorySource
from .budget import BudgetedCursor
from .workbook_xml import inspect_workbook_archive


def _cell_value(cell, cached):
    if cell is None:
        return None
    if cell.data_type == "f":
        cell = cached
    if cell is None or cell.data_type == "e":
        return None
    if cell.value is None and cell.data_type == "inlineStr":
        return ""
    return cell.value


_TEMPORAL_TAGS = {DateText: b"d", DateTimeText: b"D", TimeText: b"t"}
_TEMPORAL_TYPES = {v: k for k, v in _TEMPORAL_TAGS.items()}


def _read_cell(value):
    if type(value) is bytes:
        if value in (b"1\0b", b"0\0b"):
            return value == b"1\0b"
        tag = _TEMPORAL_TYPES.get(value[:1])
        if tag is not None:
            return tag(value[1:].decode("ascii"))
    return value


def _sqlite_cell(value):
    # Binary tags preserve Excel scalar types through SQLite DISTINCT and joins.
    if type(value) is bool:
        return b"1\0b" if value else b"0\0b"
    tag = _TEMPORAL_TAGS.get(type(value))
    return tag + value.encode("ascii") if tag else value


_BLOB_TYPES = {DateText: "date", DateTimeText: "timestamp", TimeText: "time", bool: "boolean"}


class ExcelSource(MemorySource):
    def __init__(self, path: str | Path, *, source_id: str = "excel", schema_name: str = "public", limits: QueryLimits | None = None, header_row: int = 1, include_hidden: bool = False, max_file_bytes: int = 200 * 1024 * 1024, max_rows: int = 200000, max_columns: int = 2000, max_memory_bytes: int = 128 * 1024 * 1024, query_budget=None, metadata_only: bool = False, allowed_tables: list[str] | None = None, allowed_columns: dict[str, list[str]] | None = None):
        path = Path(path)
        self._sheet_rows = {}
        self._has_boolean = False
        self._blob_types = {}
        self._error_columns = {}
        self._position_bytes = 0
        self._witness_table = None
        self.workbook_snapshot = None
        self.input_revision = None
        selected_tables = set(allowed_tables) if allowed_tables is not None else None
        selected_columns = allowed_columns or {}
        if allowed_tables is not None and len(allowed_tables) != len(selected_tables):
            raise AutoDataGraphError("duplicate_authorized_table")
        if selected_tables is not None and set(selected_columns) - selected_tables:
            raise AutoDataGraphError("unauthorized_column_scope")
        self.metadata_only = metadata_only
        self.issues: list[dict] = []
        self.issue_counts: dict[str, int] = {}
        self._pending_formula_columns: dict[str, set[str]] = {}
        if not path.is_file() or path.stat().st_size > max_file_bytes: raise AutoDataGraphError("excel_file_limit")
        if path.suffix.lower() != ".xlsx": raise AutoDataGraphError("excel_format_unsupported")
        if header_row < 1 or header_row > 100: raise AutoDataGraphError("excel_header_invalid")
        before = file_stamp(path)
        book = None
        try:
            if not metadata_only:
                with path.open("rb") as source_file:
                    self.input_revision = self.workbook_snapshot = hashlib.file_digest(source_file, "sha256").hexdigest()
            with zipfile.ZipFile(path) as archive:
                members = archive.infolist()
                max_uncompressed = max_memory_bytes * 4
                if sum(x.file_size for x in members) > max_uncompressed or len(members) > 10000:
                    raise AutoDataGraphError("excel_expansion_limit")
                if any("vbaproject" in x.filename.lower() or "externallinks/" in x.filename.lower() for x in members):
                    raise AutoDataGraphError("excel_active_content_forbidden")
                has_declarations, has_external_links = inspect_workbook_archive(archive, max_bytes=max_uncompressed)
                if has_external_links:
                    raise AutoDataGraphError("excel_active_content_forbidden")
                if has_declarations:
                    raise AutoDataGraphError("excel_xml_entities_forbidden")
            book = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)
            values_book = None if metadata_only else openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
        except AutoDataGraphError: raise
        except Exception:
            if book is not None:
                book.close()
            raise AutoDataGraphError("excel_parse_failed") from None
        tables, rows, physical_columns = [], {}, {}
        try:
            for ws in book.worksheets:
                if selected_tables is not None and f"{schema_name}.{ws.title}" not in selected_tables:
                    continue
                if ws.sheet_state != "visible" and not include_hidden: continue
                if (ws.max_column or 0) > max_columns: raise AutoDataGraphError("excel_column_limit")
                # A producer's dimension can omit real cells. Stream actual records.
                ws.reset_dimensions()
                if values_book is not None:
                    values_book[ws.title].reset_dimensions()
                source_rows = ws.iter_rows(min_row=header_row, max_row=header_row if metadata_only else None)
                value_rows = iter(()) if values_book is None else values_book[ws.title].iter_rows(min_row=header_row)
                header = next(source_rows, ()); next(value_rows, ())
                if metadata_only:
                    source_rows.close()
                if len(header) > max_columns: raise AutoDataGraphError("excel_column_limit")
                if not header: continue
                if any(c.data_type == "f" for c in header): raise AutoDataGraphError("excel_formula_header")
                if any(c.data_type == "e" for c in header): raise AutoDataGraphError("excel_error_header")
                last = max((i for i,c in enumerate(header) if c.value is not None), default=-1)
                if last < 0: continue
                names = [str(c.value) if c.value is not None else "" for c in header[:last+1]]
                if any(not n for n in names): raise AutoDataGraphError("excel_merged_or_missing_header_requires_schema")
                if len(names) != len(set(names)): raise AutoDataGraphError("excel_duplicate_header")
                table = TableSpec(source_id=source_id, schema=schema_name, name=ws.title, columns=[ColumnSpec(name=n, data_type="unknown" if metadata_only else "text") for n in names])
                hidden_rows, hidden_columns, merged_ranges = self._sheet_xml_metadata(
                    path, ws, include_hidden, column_count=len(names), header_row=header_row,
                    max_rows=max_rows, columns_only=metadata_only)
                visible = [i for i in range(len(names)) if i + 1 not in hidden_columns]
                physical_columns[table.qualified_name] = list(names)
                requested_columns = selected_columns.get(table.qualified_name)
                if requested_columns is not None and (not requested_columns or
                        not set(requested_columns) <= {names[i] for i in visible}):
                    raise AutoDataGraphError("authorized_column_unavailable")
                kept = [i for i in visible if requested_columns is None or names[i] in requested_columns]
                table.columns = [table.columns[i] for i in kept]
                table._workbook_ordinals = {names[i]: i + 1 for i in kept}
                if not kept: continue
                tables.append(table)
                if metadata_only:
                    # Header-only sources must not look like empty instance tables.
                    # execute() explicitly rejects queries instead of returning zero rows.
                    rows[table.qualified_name] = ()
                    continue
                excluded = set(visible) - set(kept)
                sheet_rows = self._sheet_rows[table.qualified_name] = array("I")
                def _format_cell(cell, cache):
                    value = _cell_value(cell, cache)
                    actual = cache if cell is not None and cell.data_type == "f" else cell
                    issue = None
                    if actual is not None and actual.data_type == "e":
                        issue = "excel_error_cell"
                    elif cell is not None and cell.data_type == "f" and value is None:
                        issue = "formula_cache_missing"
                    value = source_scalar(value)
                    if isinstance(value, int) and not isinstance(value, bool) and cell is not None and cell.number_format:
                        sections = cell.number_format.split(";")
                        fmt = sections[1] if value < 0 and len(sections) > 1 else sections[0]
                        if re.fullmatch("0{2,}", fmt):
                            value = ("-" + str(-value).zfill(len(fmt))) if value < 0 else str(value).zfill(len(fmt))
                    return value, issue

                def iterate(sheet=ws, sr=source_rows, vr=value_rows, keep=kept, hidden=hidden_rows,
                            column_names=tuple(names), excluded_columns=excluded, positions=sheet_rows,
                            merges=merged_ranges):
                    kept_col_nums = {i + 1 for i in keep}
                    merges_by_start: dict[int, list[tuple[int, int, int, int]]] = {}
                    for r1, c1, r2, c2 in merges:
                        if any(c in kept_col_nums for c in range(c1, c2 + 1)):
                            merges_by_start.setdefault(r1, []).append((r1, c1, r2, c2))
                    active_merges: list[tuple[int, int, int, int, object, str | None]] = []
                    for index, (raw, cached) in enumerate(zip(sr, vr), header_row + 1):
                        if index - header_row > max_rows: raise AutoDataGraphError("excel_row_limit")
                        if active_merges:
                            active_merges = [m for m in active_merges if m[2] >= index]
                        if index in hidden: continue
                        if len(raw) > max_columns: raise AutoDataGraphError("excel_column_limit")
                        for r1, c1, r2, c2 in merges_by_start.get(index, ()):
                            anchor_idx = c1 - 1
                            a_cell = raw[anchor_idx] if anchor_idx < len(raw) else None
                            a_cache = cached[anchor_idx] if anchor_idx < len(cached) else None
                            a_val, a_issue = _format_cell(a_cell, a_cache)
                            active_merges.append((r1, c1, r2, c2, a_val, a_issue))
                        converted = []
                        for i in keep:
                            cell = raw[i] if i < len(raw) else None
                            cache = cached[i] if i < len(cached) else None
                            value, issue = _format_cell(cell, cache)
                            if value is None and issue is None and active_merges:
                                col_num = i + 1
                                for r1, c1, r2, c2, a_val, a_issue in active_merges:
                                    if r1 <= index <= r2 and c1 <= col_num <= c2:
                                        value, issue = a_val, a_issue
                                        break
                            if issue:
                                affected = self._error_columns if issue == "excel_error_cell" else self._pending_formula_columns
                                affected.setdefault(f"{schema_name}.{sheet.title}", set()).add(column_names[i])
                                self.issue_counts[issue] = self.issue_counts.get(issue, 0) + 1
                                if len(self.issues) < 32:
                                    self.issues.append({"code": issue, "sheet": sheet.title, "row": index, "column": i + 1})
                            blob_type = _BLOB_TYPES.get(type(value))
                            if blob_type:
                                self._blob_types.setdefault((sheet.title, column_names[i]), set()).add(blob_type)
                            converted.append(value)
                        populated = any(v is not None for v in converted)
                        if not populated:
                            # Preserve the full import's row set. An explicit empty
                            # string counts as data; a formula without a cache does not.
                            populated = any(_cell_value(raw[i], cached[i] if i < len(cached) else None)
                                            is not None for i in excluded_columns if i < len(raw))
                        if populated:
                            record = tuple(converted)
                            if not self._has_boolean:
                                self._has_boolean = any(type(v) is bool for v in record)
                            if self.workbook_snapshot:
                                # Mirror the ordinary imported-row charge before yielding.
                                # At the existing limit, retain input data and discard the
                                # complete optional position index across every sheet.
                                required = self._input_bytes + row_bytes(record) + 64
                                self._position_bytes += positions.itemsize
                                if required + self._position_bytes > max_memory_bytes:
                                    for saved_positions in self._sheet_rows.values():
                                        del saved_positions[:]
                                    self._sheet_rows.clear()
                                    self._position_bytes = 0
                                    self.workbook_snapshot = None
                                else:
                                    positions.append(index)
                            yield tuple(_sqlite_cell(value) for value in record)
                rows[table.qualified_name] = iterate()
            available_tables = {table.qualified_name for table in tables}
            if selected_tables is not None and selected_tables - available_tables:
                raise AutoDataGraphError("authorized_table_unavailable_or_view")
            if set(selected_columns) - available_tables:
                raise AutoDataGraphError("unauthorized_column_scope")
            if not tables: raise AutoDataGraphError("excel_no_visible_tables")
            super().__init__(tables, rows, limits=limits, max_memory_bytes=max_memory_bytes, query_budget=query_budget)
            if not metadata_only:
                self._db.row_factory = lambda cursor, row: tuple(
                    _read_cell(value) for value in row)
                self._infer_loaded_types()
                self._comparison_types = {table.qualified_name: {c.name: c.data_type for c in table.columns}
                                          for table in self._tables}
                self._has_temporal = any(t in TEMPORAL_TYPES for cols in self._comparison_types.values()
                                         for t in cols.values())
            if before != file_stamp(path):
                raise AutoDataGraphError("excel_input_changed")
            self.input_stamp = before
            self.compiler = QueryCompiler(self._tables, dialect="sqlite", physical_columns=physical_columns)
        except AutoDataGraphError:
            if hasattr(self, "_db"): self.close()
            raise
        except Exception:
            if hasattr(self, "_db"): self.close()
            raise AutoDataGraphError("excel_parse_failed") from None
        finally:
            book.close()
            if values_book is not None:
                values_book.close()

    def _infer_loaded_types(self):
        """Classify all imported non-null cells using value-free SQL aggregates.

        SQLite's BLOB affinity preserves numeric cells versus textual codes. A
        mixed column remains projectable for discovery but cannot be filtered
        through typed predicates until its interpretation is resolved.
        """
        shapes = ("integer", "real", "text", "blob")
        for table in self._tables:
            for start in range(0, len(table.columns), 128):
                columns = table.columns[start:start + 128]
                projections = [f"MAX(CASE WHEN typeof({ident(column.name)}) = '{shape}' THEN 1 ELSE 0 END)"
                               for column in columns for shape in shapes]
                sql = f"SELECT {', '.join(projections)} FROM {ident(table.schema_name)}.{ident(table.name)}"
                cursor = BudgetedCursor(self._db.cursor(), self.query_budget, cancel=self._db.interrupt)
                began = time.monotonic()
                self._db.set_progress_handler(lambda: int(time.monotonic() > min(
                    self.query_budget.deadline, began + self.limits.timeout_ms / 1000)), 500)
                try:
                    cursor.execute(sql)
                    self.stats.queries += 1
                    counts = cursor.fetchone()
                    for i, column in enumerate(columns):
                        present = {shape for shape, count in zip(shapes, counts[i * 4:i * 4 + 4]) if count}
                        if not present or present == {"text"}: column.data_type = "text"
                        elif present == {"blob"}:
                            kinds = self._blob_types[(table.name, column.name)]
                            column.data_type = next(iter(kinds)) if len(kinds) == 1 else "mixed"
                        elif present == {"integer"}: column.data_type = "integer"
                        elif present <= {"integer", "real"}: column.data_type = "real"
                        else: column.data_type = "mixed"
                except sqlite3.Error:
                    self.query_budget.check_time()
                    raise AutoDataGraphError("excel_type_inference_failed") from None
                finally:
                    cursor.close(); self._db.set_progress_handler(None, 0)
                    self.stats.elapsed_seconds += time.monotonic() - began

    def project(self, table, columns, predicate=None, distinct=True, limit=None):
        if self.metadata_only:
            raise AutoDataGraphError("metadata_only_query_forbidden")
        required=set(columns)
        def predicate_columns(value):
            if isinstance(value, ScopeConjunction):
                return predicate_columns(value.user_predicate) | predicate_columns(value.partition_filter)
            if not isinstance(value,dict): return set()
            logical = set(value) & {"all", "any", "and", "not"}
            if logical:
                result = set()
                for op in logical:
                    children = [value[op]] if op == "not" else value[op]
                    if isinstance(children, list):
                        for child in children: result.update(predicate_columns(child))
                return result
            if "column" in value: return {value["column"]}
            return set(value)
        required.update(predicate_columns(predicate))
        if required & self._error_columns.get(table.qualified_name, set()):
            raise AutoDataGraphError("excel_error_cell_in_projection")
        if required & self._pending_formula_columns.get(table.qualified_name,set()):
            # A missing cache is unknown, never a real NULL. Publishing its
            # incomplete projection could wrongly retract previously known facts.
            raise AutoDataGraphError("formula_cache_missing_in_projection")
        yield from super().project(table,columns,predicate,distinct,limit)

    def _check_available_cells(self, query):
        """Missing formula caches and error cells remain unknown through every SQL entry point.

        The normal catalog guard validates first. Removing unavailable columns
        from a second catalog then catches their use in SELECT, filters, aliases,
        nested queries and joins without guessing references from SQL text.
        """
        if self.metadata_only:
            raise AutoDataGraphError("metadata_only_query_forbidden")
        for unavailable, code in ((self._error_columns, "excel_error_cell_in_projection"),
                                  (self._pending_formula_columns, "formula_cache_missing_in_projection")):
            if not unavailable:
                continue
            self.compiler.guard.validate(query.sql, query.parameters)
            tables = self.describe()
            for table in tables:
                missing = unavailable.get(table.qualified_name, set())
                table.columns = [column for column in table.columns if column.name not in missing]
            try:
                SQLGuard(tables, dialect="sqlite", physical_columns=self.compiler.guard.physical_columns).validate(
                    query.sql, query.parameters)
            except AutoDataGraphError as exc:
                if exc.code == "unauthorized_column":
                    raise AutoDataGraphError(code) from None
                raise

    def execute(self, query, *, row_limit=None):
        self._check_available_cells(query)
        yield from super().execute(query, row_limit=row_limit)

    def _boolean_column_ids(self, tree) -> set[int]:
        bool_ids: set[int] = set()
        outputs: dict[int, dict[str, bool]] = {}
        for scope in traverse_scope(tree):
            sources: dict[str, dict[str, bool]] = {}
            for alias, (_, source) in scope.selected_sources.items():
                if isinstance(source, exp.Table):
                    qualified = f"{source.db}.{source.name}" if source.db else source.name
                    cols = self._comparison_types.get(qualified, {})
                    tname = source.name
                    sources[alias] = {
                        c: (t == "boolean" or (t == "mixed" and "boolean" in self._blob_types.get((tname, c), ())))
                        for c, t in cols.items()
                    }
                else:
                    sources[alias] = outputs.get(id(source), {})
            for col in scope.find_all(exp.Column):
                flags = {flags_map[col.name] for alias, flags_map in sources.items()
                         if (not col.table or alias == col.table) and col.name in flags_map}
                if len(flags) == 1 and next(iter(flags)):
                    bool_ids.add(id(col))
            names = scope.outer_columns or scope.expression.named_selects
            if scope.union_scopes:
                branches = [list(outputs.get(id(child), {}).values()) for child in scope.union_scopes]
                outputs[id(scope)] = {name: any(vals) for name, vals in zip(names, zip(*branches))}
            else:
                out_flags = []
                for item in scope.expression.selects:
                    expr = item.this.unnest() if isinstance(item, exp.Alias) else item.unnest()
                    out_flags.append(isinstance(expr, exp.Column) and id(expr) in bool_ids)
                outputs[id(scope)] = dict(zip(names, out_flags))
        return bool_ids

    def _read_cursor(self, sql, parameters, derived_count_sources, row_limit):
        bindings = dict(parameters)
        tree = None
        if self._has_temporal:
            tree = sqlglot.parse_one(sql, read="sqlite")
            if bind_comparisons(tree, bindings, self._comparison_types):
                sql = render_select(tree, "sqlite")
        if self._has_boolean and re.search(r"\b(?:true|false)\b", sql, re.I):
            # Generated predicates bind Python booleans. Free-form authorized SQL
            # may instead compare a boolean cell with a boolean literal. Only rewrite
            # literals compared against actual boolean columns so integer columns
            # keep standard SQLite semantics.
            tree = tree if tree is not None else sqlglot.parse_one(sql, read="sqlite")
            bool_ids = self._boolean_column_ids(tree)
            literals = []
            for value in tree.find_all(exp.Boolean):
                node = value
                while isinstance(node.parent, exp.Paren):
                    node = node.parent
                comparison = node.parent
                if isinstance(comparison, (exp.EQ, exp.NEQ, exp.GT, exp.LT, exp.GTE, exp.LTE)):
                    sibling = comparison.expression if comparison.this is node else comparison.this
                    target = sibling.unnest() if sibling is not None else None
                    if isinstance(target, exp.Column) and id(target) in bool_ids:
                        literals.append(value)
                elif isinstance(comparison, exp.In) and comparison.this is not node:
                    subject = comparison.this.unnest() if comparison.this is not None else None
                    if isinstance(subject, exp.Column) and id(subject) in bool_ids:
                        literals.append(value)
            for value in literals:
                key = "_excel_bool"
                while key in bindings:
                    key += "_"
                bindings[key] = _sqlite_cell(value.this)
                value.replace(exp.Placeholder(this=key))
            if literals:
                sql = render_select(tree, "sqlite")
        bindings = {key: _sqlite_cell(value) for key, value in bindings.items()}
        yield from super()._read_cursor(sql, bindings, derived_count_sources, row_limit)

    def _authorize(self, action, arg1, arg2, db, trigger):
        if self._witness_table:
            if (action == sqlite3.SQLITE_READ and (db, arg1) == self._witness_table
                    and (arg2 or '').casefold() == 'rowid'):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and arg2 == 'lg_capture_row':
                return sqlite3.SQLITE_OK
        return super()._authorize(action, arg1, arg2, db, trigger)

    def sheet_row_snapshot(self, table):
        # SQLite's implicit row identifier is addressable through any alias the
        # imported table has not shadowed. A source cell must never serve as a locator.
        stored = self.compiler.tables.get(table.qualified_name)
        if stored is None or stored.source_id != table.source_id:
            raise AutoDataGraphError("unauthorized_object")
        names = {c.casefold() for c in stored.column_names}
        if {'rowid', '_rowid_', 'oid'} <= names:
            return None
        return self.workbook_snapshot

    @contextmanager
    def sheet_row_projection(self, table, columns, *, predicate, limit, witness_bytes):
        """Keep DISTINCT representatives and return-column budgets identical to normal projection.

        The private observer sees each qualifying source row while SQLite scans its immutable
        worksheet. Grouping and output still belong to the ordinary DISTINCT operator. The
        caller reads the locator only after exhausting the complete cursor, since duplicates
        may occur after the last newly observed tuple.
        """
        snapshot = self.sheet_row_snapshot(table)
        query = self.compiler.projection(table, columns, predicate=predicate, limit=limit)
        self._check_available_cells(query)
        if (not snapshot or len(columns) + 1 > self._db.getlimit(sqlite3.SQLITE_LIMIT_FUNCTION_ARG)
                or witness_bytes <= 0):
            yield self.project(table, columns, predicate=predicate, limit=limit), lambda row: None
            return
        params = {}
        fields = self.compiler.columns(table, columns)
        where = self.compiler.predicate(table, predicate, params)
        names = {c.casefold() for c in self.compiler.tables[table.qualified_name].column_names}
        alias = next(a for a in ('rowid', '_rowid_', 'oid') if a not in names)
        sql = (f"SELECT DISTINCT {', '.join(fields)} FROM {self.compiler.table(table)} "
               f"WHERE CASE WHEN {where} THEN lg_capture_row({ident(alias)}, {', '.join(fields)}) ELSE 0 END "
               "LIMIT :cap")
        params['cap'] = limit + 1
        positions = self._sheet_rows[table.qualified_name]
        members = {}
        used_bytes = 0

        def capture(sqlite_id, *values):
            nonlocal used_bytes
            if used_bytes > witness_bytes:
                return 1
            # Python tuple equality matches SQLite DISTINCT for these BLOB-affinity
            # file values, including integer 1 and real 1.0. Preserve types separately.
            float_mask = sum(1 << i for i, v in enumerate(values) if isinstance(v, float))
            if values not in members:
                used_bytes += row_bytes(values) + 256
                members[values] = (float_mask, array('I'))
            group = members[values]
            if group is not None:
                if group[0] == float_mask:
                    group[1].append(positions[sqlite_id - 1])
                    used_bytes += group[1].itemsize
                else:
                    # One SQL representative covers several concrete source types.
                    members[values] = None
            if used_bytes > witness_bytes:
                members.clear()
            return 1

        def witness(row):
            group = members.get(tuple(_sqlite_cell(row[c]) for c in columns))
            if group is None:
                return None
            ranges = []
            for index in sorted(group[1]):
                if ranges and ranges[-1][1] + 1 == index:
                    ranges[-1][1] = index
                else:
                    ranges.append([index, index])
            return {'kind': 'excel_rows_v1', 'snapshot': snapshot, 'rows': ranges}

        with self._lock:
            if self._closed:
                raise AutoDataGraphError('source_closed')
            self._db.create_function('lg_capture_row', -1, capture)
            self._witness_table = (table.schema_name, table.name)
            stream = self._read_cursor(sql, params, (), limit)
            try:
                yield stream, witness
            finally:
                stream.close()
                self._witness_table = None
                self._db.create_function('lg_capture_row', -1, None)

    @staticmethod
    def _sheet_xml_metadata(path, ws, include_hidden, *, column_count, header_row=1, max_rows=200000, columns_only=False):
        if include_hidden and columns_only:
            return set(), set(), []
        hidden_rows, hidden_columns = set(), set()
        merged_ranges: list[tuple[int, int, int, int]] = []
        # read_only worksheets omit dimension and merge metadata. Inspect XML without
        # materializing the sheet, using the internal path supplied by openpyxl.
        with zipfile.ZipFile(path) as archive:
            with archive.open(ws._worksheet_path) as stream:
                row_index = 0
                for event, elem in ET.iterparse(stream, events=("start", "end")):
                    tag = elem.tag.rsplit("}",1)[-1]
                    # Column dimensions precede sheetData in worksheet XML. A
                    # metadata-only load has no need to walk instance row flags.
                    if columns_only and event == "start" and tag == "sheetData":
                        break
                    if event != "end":
                        continue
                    if not include_hidden and tag == "row":
                        row_index = int(elem.attrib.get("r", row_index + 1))
                        if elem.attrib.get("hidden") in ("1", "true"):
                            hidden_rows.add(row_index)
                    elif not include_hidden and tag == "col" and elem.attrib.get("hidden") in ("1", "true"):
                        hidden_columns.update(range(max(1, int(elem.attrib["min"])),
                                                    min(column_count, int(elem.attrib["max"])) + 1))
                    elif not columns_only and tag == "mergeCell":
                        ref = elem.attrib.get("ref")
                        if ref:
                            try:
                                c1, r1, c2, r2 = range_boundaries(ref)
                                if r1 > header_row and r1 <= header_row + max_rows and c1 <= column_count:
                                    merged_ranges.append((r1, c1, min(r2, header_row + max_rows), min(c2, column_count)))
                            except ValueError:
                                pass
                    elem.clear()
        return hidden_rows, hidden_columns, merged_ranges

    @staticmethod
    def _hidden_positions(path, ws, include_hidden, *, column_count, columns_only=False):
        hidden_rows, hidden_columns, _ = ExcelSource._sheet_xml_metadata(
            path, ws, include_hidden, column_count=column_count, columns_only=columns_only)
        return hidden_rows, hidden_columns
    def capabilities(self):
        result = super().capabilities(); result.product = "excel_memory"
        return result
