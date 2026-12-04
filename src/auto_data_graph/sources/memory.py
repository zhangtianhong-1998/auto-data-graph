"""Synthetic and uploaded-file SQL execution, confined to an in-memory database."""
from __future__ import annotations
from contextlib import contextmanager
import sqlite3
import math
import threading
import time
from typing import Iterable, Mapping
from auto_data_graph.contracts import TableSpec, QueryLimits, CapabilityManifest
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.query import QueryCompiler
from auto_data_graph.query.compiler import ident
from .base import SourceAdapter, QueryStats, cursor_batches, row_bytes
from .budget import QueryBudget
from auto_data_graph.source_values import SourceText

class MemorySource(SourceAdapter):
    def __init__(self, tables: list[TableSpec], rows: Mapping[str, Iterable[dict | tuple]], *, limits: QueryLimits | None = None, max_memory_bytes: int = 128 * 1024 * 1024, query_budget: QueryBudget | None = None):
        self.limits = limits or QueryLimits(); self.stats = QueryStats(); self._closed = False
        self.query_budget = query_budget or QueryBudget()
        self._tables = [t.model_copy(deep=True) for t in tables]
        self._lock = threading.RLock(); self._depth = 0; self._cancelled = False
        self._derived_count_sources = frozenset()
        self._progress_stack: list = []
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        self._db.execute("PRAGMA temp_store=MEMORY")
        self._db.execute("PRAGMA cache_size=-16384")
        self._db.execute("PRAGMA trusted_schema=OFF")
        self._db.execute("PRAGMA case_sensitive_like=ON")
        self._db.execute("PRAGMA journal_mode=MEMORY")
        self._input_bytes = 0
        try:
            if len({t.qualified_name for t in tables}) != len(tables): raise AutoDataGraphError("duplicate_table")
            schemas = {t.schema_name for t in tables}
            if {"main", "temp"} & {s.casefold() for s in schemas}: raise AutoDataGraphError("reserved_schema")
            for schema in sorted(schemas): self._db.execute(f"ATTACH DATABASE ':memory:' AS {ident(schema)}")
            for table in self._tables:
                if len(table.column_names) != len(set(table.column_names)): raise AutoDataGraphError("duplicate_column")
                name = f"{ident(table.schema_name)}.{ident(table.name)}"
                self._db.execute(f"CREATE TABLE {name} ({', '.join(ident(c) + ' BLOB' for c in table.column_names)})")
                for raw in rows.get(table.qualified_name, ()):
                    self.query_budget.check_time()
                    row = tuple(raw.get(c) for c in table.column_names) if isinstance(raw, dict) else tuple(raw)
                    if len(row) != len(table.column_names): raise AutoDataGraphError("source_shape_invalid")
                    # SQLite bindings erase str-subclass driver tags. Never
                    # silently reinterpret a typed DB key as text in a replay.
                    if any(isinstance(v, SourceText) for v in row): raise AutoDataGraphError("source_value_type_unsupported")
                    if any(not isinstance(v, (str, int, float, bool, bytes, type(None))) for v in row): raise AutoDataGraphError("source_value_type_unsupported")
                    if any(isinstance(v,float) and not math.isfinite(v) for v in row): raise AutoDataGraphError("non_finite_source_value")
                    self._input_bytes += row_bytes(row) + 64
                    if self._input_bytes > max_memory_bytes: raise AutoDataGraphError("memory_budget_exhausted")
                    self._db.execute(f"INSERT INTO {name} VALUES ({', '.join('?' for _ in row)})", row)
            self._db.commit()
            self._db.execute("PRAGMA query_only=ON")
            readonly_flag = self._db.execute("PRAGMA query_only").fetchone()
            if not readonly_flag or readonly_flag[0] != 1:
                raise AutoDataGraphError("read_only_transaction_unverified")
            # Bound SQLite C-engine allocations so string concatenation or deep
            # expressions cannot exhaust host memory even inside a read-only query.
            self._db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, min(4 * 1024 * 1024, max(65536, max_memory_bytes)))
            self._db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 256 * 1024)
            self._db.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 128)
            self._db.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 64)
            self._db.set_authorizer(self._authorize)
        except Exception as e:
            self._db.close()
            if isinstance(e, AutoDataGraphError): raise
            raise AutoDataGraphError("memory_source_initialization_failed") from None
        self.compiler = QueryCompiler(self._tables, dialect="sqlite",
            physical_columns={t.qualified_name:t.column_names for t in self._tables})

    def _authorize(self, action, arg1, arg2, db, trigger):
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION}
        if action not in allowed: return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_READ:
            # SQLite can authorize COUNT(*) over a materialized CTE as a
            # zero-column read without a database name. Only names from the
            # currently revalidated query qualify; physical reads still pass
            # the catalog/column check and this grant ends with the cursor.
            if db is None and arg2 == '' and (arg1 or '').casefold() in self._derived_count_sources:
                return sqlite3.SQLITE_OK
            table = next((t for t in self._tables if t.schema_name == db and t.name == arg1), None)
            if table is None or arg2 and arg2 not in table.column_names: return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() not in {"count", "sum", "min", "max", "length", "coalesce", "abs", "like", "typeof"}:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    def describe(self): return [t.model_copy(deep=True) for t in self._tables]
    def capabilities(self):
        return CapabilityManifest(product="synthetic_memory", driver="sqlite3", version=sqlite3.sqlite_version,
            capabilities={k: "verified" for k in ["metadata_reading", "read_only_transaction", "parameter_binding", "distinct_projection", "cursor_paging", "statement_timeout", "query_cancel", "cte", "union_all"]}, consistent_snapshot=True, actual_database_verified=False)
    @contextmanager
    def snapshot(self):
        with self._lock:
            if self._closed: raise AutoDataGraphError("source_closed")
            self._depth += 1
            try: yield self
            finally: self._depth -= 1
    def execute(self, query, *, row_limit=None):
        with self._lock:
            if self._closed: raise AutoDataGraphError("source_closed")
            # Revalidate against this source's catalog; validated queries are not
            # transferable authority between adapters.
            validated = self.compiler.guard.validate(query.sql, query.parameters)
            yield from self._read_cursor(query.sql, query.parameters, validated.derived_count_sources, row_limit)

    def _read_cursor(self, sql, parameters, derived_count_sources, row_limit):
        """Execute an already authorized statement under the source lock and ordinary budgets."""
        with self._lock:
            self.query_budget.charge_query()
            if self._cancelled:
                raise AutoDataGraphError("query_cancelled")
            start = time.monotonic(); cursor = self._db.cursor()
            self.stats.queries += 1
            timeout_ms = self._effective_timeout_ms()
            handler = lambda: int(self._cancelled or (time.monotonic() - start) * 1000 > timeout_ms or time.monotonic() > self.query_budget.deadline)
            self._progress_stack.append(handler)
            self._db.set_progress_handler(handler, 500)
            previous_derived = self._derived_count_sources
            self._derived_count_sources = frozenset(derived_count_sources)
            try:
                with self.stats.measure_sql():
                    cursor.execute(sql, parameters)
                columns = tuple(d[0] for d in cursor.description)
                yield from cursor_batches(cursor, limits=self.limits, columns=columns, row_limit=self.limits.max_result_rows if row_limit is None else row_limit, stats=self.stats, deadline=start + timeout_ms / 1000, timeout_ms=timeout_ms, cancelled=lambda: self._cancelled, budget=self.query_budget)
            except AutoDataGraphError as exc:
                if exc.code == "query_timeout":
                    self.stats.query_timeout_count += 1
                raise
            except sqlite3.Error as exc:
                self.query_budget.check_time()
                code = ("query_cancelled" if self._cancelled else
                        "query_timeout" if (time.monotonic()-start)*1000 > timeout_ms else
                        "query_authorization_failed" if getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_AUTH else
                        "query_execution_failed")
                if code == "query_timeout":
                    self.stats.query_timeout_count += 1
                raise AutoDataGraphError(code) from None
            finally:
                self._derived_count_sources = previous_derived
                cursor.close()
                if self._progress_stack:
                    self._progress_stack.pop()
                if self._progress_stack:
                    self._db.set_progress_handler(self._progress_stack[-1], 500)
                else:
                    self._db.set_progress_handler(None, 0)
                elapsed = max(0.0, time.monotonic() - start)
                self.stats.elapsed_seconds += elapsed
    def cancel(self, query_id=None): self._cancelled = True; self._db.interrupt()
    def close(self):
        with self._lock:
            if not self._closed: self._db.close(); self._closed = True
