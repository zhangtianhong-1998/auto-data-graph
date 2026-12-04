"""Strict parsing and authorization for compiler-produced read-only SQL.

The guard is a second boundary, not a substitute for the database role. Unknown
syntax, write/DDL/DCL/TCL statements, optimizer hints and custom functions fail
closed; catalog types must be trusted built-ins.
"""
from __future__ import annotations
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Iterable, Mapping
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType
from auto_data_graph.contracts import TableSpec
from auto_data_graph.errors import AutoDataGraphError
from .dialects import normalized_type

SAFE_TYPES = frozenset({"text", "varchar", "character varying", "character", "char", "nvarchar", "string", "integer", "int", "int2", "int4", "int8", "smallint", "bigint", "numeric", "decimal", "real", "double precision", "float", "float4", "float8", "boolean", "bool", "date", "timestamp", "timestamp without time zone", "timestamp with time zone", "timestamptz", "time", "blob", "bytea"})
SAFE_NODES = frozenset({"Select", "Union", "Intersect", "Subquery", "Table", "TableAlias", "Identifier", "Column", "Star", "From", "Join", "Where", "Group", "Having", "Order", "Ordered", "Limit", "Offset", "Distinct", "Alias", "Paren", "And", "Or", "Not", "EQ", "NEQ", "GT", "GTE", "LT", "LTE", "Is", "In", "Between", "Null", "Boolean", "Literal", "Placeholder", "Parameter", "Case", "If", "Count", "Sum", "Min", "Max", "Length", "Coalesce", "Abs", "Cast", "DataType", "DataTypeParam", "Add", "Sub", "Mul", "Div", "Neg", "With", "CTE", "Exists", "DPipe", "Tuple", "Filter", "Like", "Escape"})
MAX_CTES = 12
MAX_AST_NODES = 4096
MAX_JOINS = 16
MAX_SUBQUERIES = 24
MAX_DPIPES = 16
MAX_CTE_FANOUT = 64
MAX_STRING_AMP = 64

_MYSQL_SYSTEM_SCHEMAS = frozenset({"mysql", "information_schema", "performance_schema", "sys"})
_POSTGRES_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema", "pg_toast", "dbe_perf", "gs_package"})

_WRITE_STATEMENT_TYPES = (
    exp.DML, exp.DDL, exp.Insert, exp.Update, exp.Delete, exp.Merge,
    exp.Create, exp.Drop, exp.Alter, exp.TruncateTable, exp.Grant, exp.Revoke,
    exp.Command, exp.Into, exp.Lock, exp.Transaction, exp.Commit, exp.Rollback,
    exp.Set, exp.Use, exp.Pragma, exp.Attach, exp.Detach, exp.Copy, exp.LoadData,
    exp.Returning,
)
_WRITE_TOKEN_TYPES = frozenset({
    TokenType.INSERT, TokenType.UPDATE, TokenType.DELETE, TokenType.MERGE,
    TokenType.REPLACE, TokenType.DROP, TokenType.ALTER, TokenType.CREATE,
    TokenType.TRUNCATE, TokenType.GRANT, TokenType.REVOKE, TokenType.COMMIT,
    TokenType.ROLLBACK, TokenType.BEGIN, TokenType.SET, TokenType.EXECUTE,
    TokenType.LOAD, TokenType.COPY, TokenType.PRAGMA, TokenType.ATTACH,
    TokenType.DETACH, TokenType.LOCK, TokenType.KILL, TokenType.USE,
    TokenType.INTO, TokenType.RETURNING,
})
_WRITE_VAR_KEYWORDS = frozenset({
    "CALL", "VACUUM", "REINDEX", "SAVEPOINT", "RENAME", "FLUSH", "PURGE",
    "RESET", "HANDLER", "PREPARE", "DEALLOCATE", "DO", "UNLOCK", "EXEC",
})
_FORBIDDEN_QUERY_ARGS = ("locks", "into", "laterals", "pivots", "hints", "sample")
_FORBIDDEN_TABLE_ARGS = ("pivots", "hints", "laterals", "sample", "version", "format", "indexed")


@lru_cache(maxsize=16)
def _strict_parser_type(parser_type):
    """Reject SQLGlot's command fallback before it logs the source SQL.

    ErrorLevel.RAISE controls parse errors, but not unsupported-command warnings.
    A per-dialect subclass avoids changing process-wide logging or parser state.
    """
    class StrictParser(parser_type):
        def _warn_unsupported(self):
            raise ValueError("unsupported_sql")

    return StrictParser


def _has_forbidden_raw_comment(sql: str, dialect: str) -> bool:
    """Scan outside string and quoted-identifier literals for hints or executable comments.

    SQLGlot drops the leading '+' on some optimizer hints (e.g. ``SELECT DISTINCT /*+ ... */``
    in MySQL) and leaves GaussDB/PostgreSQL ``/*+ ... */`` hints as ordinary comments.
    Scanning raw block comments outside quotes catches all executable comments and hints
    across dialects without falsely rejecting ordinary comments or string data.
    """
    i = 0
    n = len(sql)
    is_mysql = dialect == "mysql"
    is_sqlite = dialect == "sqlite"
    is_postgres = dialect == "postgres"
    while i < n:
        ch = sql[i]
        if ch == "'":
            i += 1
            while i < n:
                c = sql[i]
                if is_mysql and c == "\\" and i + 1 < n:
                    i += 2
                elif c == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                elif c == "'":
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                c = sql[i]
                if is_mysql and c == "\\" and i + 1 < n:
                    i += 2
                elif c == '"' and i + 1 < n and sql[i + 1] == '"':
                    i += 2
                elif c == '"':
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch == "`" and (is_mysql or is_sqlite):
            i += 1
            while i < n:
                if sql[i] == "`" and i + 1 < n and sql[i + 1] == "`":
                    i += 2
                elif sql[i] == "`":
                    i += 1
                    break
                else:
                    i += 1
            continue
        if ch == "[" and is_sqlite:
            i += 1
            while i < n and sql[i] != "]":
                i += 1
            if i < n:
                i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] not in ("\n", "\r"):
                i += 1
            continue
        if is_mysql and ch == "#":
            i += 1
            while i < n and sql[i] not in ("\n", "\r"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            i += 2
            # Check comment body immediately after /* (and after whitespace)
            rest = sql[i:]
            head_raw = rest[:2].upper()
            head_stripped = rest.lstrip()[:2].upper()
            if (head_raw.startswith(("!", "+", "M!"))
                    or head_stripped.startswith(("!", "+", "M!"))):
                return True
            while i < n and depth > 0:
                if is_postgres and sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                    nested = sql[i:]
                    if (nested[:2].upper().startswith(("!", "+", "M!"))
                            or nested.lstrip()[:2].upper().startswith(("!", "+", "M!"))):
                        return True
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            continue
        i += 1
    return False


def is_write_or_mutation_sql(sql: str, dialect: str = "postgres") -> bool:
    """Classify whether a SQL string attempts a write, DDL, DCL, TCL, or locking mutation.

    Used strictly for safe guardrail diagnostics (never echoes user SQL).
    """
    if not isinstance(sql, str) or not sql.strip():
        return False
    try:
        tokens = sqlglot.Dialect.get_or_raise(dialect).tokenize(sql)
    except Exception:
        return False
    prev_type = None
    for tok in tokens:
        if tok.token_type in _WRITE_TOKEN_TYPES:
            return True
        if (tok.token_type == TokenType.VAR
                and tok.text.upper() in _WRITE_VAR_KEYWORDS
                and prev_type in (None, TokenType.SEMICOLON, TokenType.L_PAREN)):
            return True
        prev_type = tok.token_type
    return False


def is_forbidden_system_schema(schema: str, dialect: str) -> bool:
    folded = (schema or "").casefold()
    if not folded:
        return False
    if dialect == "mysql":
        return folded in _MYSQL_SYSTEM_SCHEMAS
    if dialect == "postgres":
        return folded in _POSTGRES_SYSTEM_SCHEMAS or folded.startswith("pg_")
    return False


def _ident_name(ident_node: Any, dialect: str) -> str:
    if ident_node is None:
        return ""
    if isinstance(ident_node, exp.Identifier):
        name = ident_node.name
        return name.lower() if dialect == "postgres" and not ident_node.quoted else name
    name = str(ident_node)
    return name.lower() if dialect == "postgres" else name


def _source_alias_name(node: exp.Expression, fallback: str, dialect: str) -> str:
    alias_node = node.args.get("alias")
    if isinstance(alias_node, exp.TableAlias) and isinstance(alias_node.this, exp.Identifier):
        return _ident_name(alias_node.this, dialect)
    if isinstance(node, exp.Table) and isinstance(node.this, exp.Identifier):
        return _ident_name(node.this, dialect)
    return fallback.lower() if dialect == "postgres" else fallback


def _select_output_names(expression: exp.Expression, dialect: str) -> list[str]:
    if isinstance(expression, exp.SetOperation):
        left = expression.this
        while isinstance(left, exp.Subquery):
            left = left.this
        return _select_output_names(left, dialect) if left is not None else []
    if not isinstance(expression, exp.Select):
        return []
    names: list[str] = []
    for item in expression.selects:
        if isinstance(item, exp.Alias):
            names.append(_ident_name(item.args.get("alias"), dialect))
        elif isinstance(item, exp.Column):
            names.append(_ident_name(item.this, dialect))
        else:
            raw = item.alias_or_name
            names.append(raw.lower() if dialect == "postgres" else raw)
    return names


def checked_query_scopes(tree):
    """Require a scope for every SELECT, including expressions on set operations."""
    scopes = list(traverse_scope(tree))
    covered = {id(scope.expression) for scope in scopes}
    if any(id(node) not in covered for node in tree.find_all(exp.Select, exp.SetOperation)):
        raise AutoDataGraphError("unsupported_query_scope")
    sources = {id(node) for scope in scopes for node, _ in scope.selected_sources.values()}
    columns = {id(column) for scope in scopes for column in scope.find_all(exp.Column)}
    if (any(id(table) not in sources for table in tree.find_all(exp.Table))
            or any(id(column) not in columns for column in tree.find_all(exp.Column))):
        raise AutoDataGraphError("unsupported_query_scope")
    return scopes


def checked_tokens(dialect, sql):
    if not isinstance(sql, str) or "\x00" in sql or _has_forbidden_raw_comment(sql, dialect):
        raise AutoDataGraphError("unsafe_sql")
    implementation = sqlglot.Dialect.get_or_raise(dialect)
    tokens = implementation.tokenize(sql)
    if any(
        token.token_type == TokenType.HINT
        or any(comment.lstrip().upper().startswith(("!", "M!", "+")) for comment in token.comments)
        for token in tokens
    ):
        raise AutoDataGraphError("unsafe_sql")
    return tokens


def assert_readonly_sql(
    sql: str,
    dialect: str = "postgres",
    *,
    parameters: Mapping[str, Any] | None = None,
    check_parameters: bool = True,
) -> exp.Expression:
    """Parse and statically verify that SQL is a single bounded read-only query.

    Enforces strict read-only AST allowlisting (no INSERT/UPDATE/DELETE/DDL/DCL/TCL,
    no locking clauses, no INTO OUTFILE, no recursive CTEs, no cross joins, no hints,
    and bounded AST complexity). Raises AutoDataGraphError on any violation.
    """
    try:
        dialect_impl = sqlglot.Dialect.get_or_raise(dialect)
        tokens = checked_tokens(dialect, sql)
        parser = _strict_parser_type(dialect_impl.parser_class)(
            dialect=dialect_impl, error_level=sqlglot.ErrorLevel.RAISE,
        )
        statements = parser.parse(tokens, sql)
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union, exp.Intersect)):
            raise ValueError
        tree = statements[0]
        node_count = 0
        cte_count = 0
        join_count = 0
        subquery_count = 0
        dpipe_count = 0
        for node in tree.walk():
            node_count += 1
            if node_count > MAX_AST_NODES:
                raise ValueError
            if type(node).__name__ not in SAFE_NODES or isinstance(node, _WRITE_STATEMENT_TYPES):
                raise ValueError
            if isinstance(node, (exp.Select, exp.Union, exp.Intersect)):
                if any(node.args.get(arg) for arg in _FORBIDDEN_QUERY_ARGS):
                    raise ValueError
            if isinstance(node, exp.Table):
                if any(node.args.get(arg) for arg in _FORBIDDEN_TABLE_ARGS):
                    raise ValueError
            if isinstance(node, exp.CTE):
                cte_count += 1
                if cte_count > MAX_CTES:
                    raise ValueError
            if isinstance(node, exp.Subquery):
                subquery_count += 1
                if subquery_count > MAX_SUBQUERIES:
                    raise ValueError
            if isinstance(node, exp.DPipe):
                dpipe_count += 1
                if dpipe_count > MAX_DPIPES:
                    raise ValueError
            if isinstance(node, exp.Parameter):
                # This interface accepts named compiler binds only.
                raise ValueError
            if isinstance(node, exp.With) and node.args.get("recursive"):
                raise ValueError
            if isinstance(node, exp.Star) and not isinstance(node.parent, exp.Count):
                raise AutoDataGraphError("wildcard_projection_forbidden")
            if isinstance(node, exp.Join):
                join_count += 1
                if join_count > MAX_JOINS:
                    raise ValueError
                on = node.args.get("on")
                if node.args.get("kind") == "CROSS" or on is None:
                    raise ValueError
                # Authorization below requires an equality connecting the
                # newly joined source. Other read-only predicates may narrow
                # that join without changing ON/WHERE (notably LEFT JOIN).
            if isinstance(node, exp.Offset):
                raise ValueError
            if isinstance(node, exp.Limit):
                lim_expr = node.expression
                if isinstance(lim_expr, exp.Literal):
                    if not lim_expr.is_int:
                        raise AutoDataGraphError("invalid_result_limit")
                    if int(lim_expr.this) < 0:
                        raise AutoDataGraphError("invalid_result_limit")
                elif isinstance(lim_expr, exp.Placeholder):
                    if check_parameters:
                        if not lim_expr.name or lim_expr.name not in (parameters or {}):
                            raise ValueError
                        bound_limit = (parameters or {})[lim_expr.name]
                        if type(bound_limit) is not int or bound_limit < 0:
                            raise AutoDataGraphError("invalid_result_limit")
                else:
                    raise AutoDataGraphError("invalid_result_limit")
            if isinstance(node, exp.Cast) and node.args["to"].sql().lower() not in SAFE_TYPES:
                raise ValueError
            if isinstance(node, exp.Placeholder) and check_parameters:
                if not node.name or node.name not in (parameters or {}):
                    raise ValueError
        return tree
    except AutoDataGraphError:
        raise
    except Exception:
        raise AutoDataGraphError("unsafe_sql") from None


@dataclass(frozen=True, repr=False)
class ValidatedQuery:
    sql: str = field(repr=False)
    parameters: dict[str, Any] = field(default_factory=dict, repr=False)
    operator: str = "select"
    result_columns: tuple[str, ...] = ()
    scan_estimate: int | None = None
    derived_count_sources: tuple[str, ...] = ()
    def __repr__(self) -> str:
        return f"ValidatedQuery(operator={self.operator!r}, parameters={len(self.parameters)})"
    def __reduce_ex__(self, protocol):
        raise AutoDataGraphError("ephemeral_serialization_forbidden")

class SQLGuard:
    @staticmethod
    def _conjuncts(expression):
        """Only an unconditional AND term can establish a bounded join."""
        if isinstance(expression, exp.Paren):
            return SQLGuard._conjuncts(expression.this)
        if isinstance(expression, exp.And):
            return SQLGuard._conjuncts(expression.left) + SQLGuard._conjuncts(expression.right)
        return [expression]

    def __init__(self, tables: Iterable[TableSpec], *, dialect: str = "postgres",
                 physical_columns: Mapping[str, Iterable[str]] | None = None):
        self.tables = {t.qualified_name: t for t in tables}
        self.dialect = dialect
        # Kept separate from the authorized projection. GROUP BY / ORDER BY
        # must never bind a physical column hidden by the application allowlist.
        # An incomplete catalog cannot prove no clash for GROUP BY.
        self.physical_columns = {name: frozenset(columns) for name, columns in
                                 (physical_columns or {}).items() if name in self.tables}

    def _table_name(self, source: exp.Table) -> str:
        db = _ident_name(source.args.get("db"), self.dialect)
        tbl = _ident_name(source.this, self.dialect)
        return f"{db}.{tbl}" if db else tbl

    def _output_alias(self, column, scope):
        if column.table or column.db or column.catalog:
            return False
        col_name = _ident_name(column.this, self.dialect)
        select_names = _select_output_names(scope.expression, self.dialect)
        if select_names.count(col_name) != 1:
            return False
        parent = column.parent
        if (isinstance(parent, exp.Ordered) and parent.this is column
                and isinstance(parent.parent, exp.Order)
                and parent.parent.parent is scope.expression):
            # Bare ORDER BY output aliases bind the already-authorized result,
            # including compound SELECT output. Never permit shadowing a known
            # hidden physical column (prevents quoting/case-folding side channels).
            for _, source in scope.selected_sources.values():
                if isinstance(source, exp.Table):
                    name = self._table_name(source)
                    physical = self.physical_columns.get(name)
                    if physical is not None and name in self.tables:
                        authorized_folded = {c.name.casefold() for c in self.tables[name].columns}
                        hidden_folded = {p.casefold() for p in physical} - authorized_folded
                        if col_name.casefold() in hidden_folded:
                            return False
            return True
        if not (isinstance(parent, exp.Group) and parent.parent is scope.expression):
            return False
        for _, source in scope.selected_sources.values():
            if isinstance(source, exp.Table):
                name = self._table_name(source)
                physical = self.physical_columns.get(name)
                # SQLite/MySQL resolve column names without case, and Postgres
                # folds unquoted names. A case variant of a hidden input must
                # never become an apparent output alias. Conservatively cover
                # quoted variants as well rather than infer server collation.
                if physical is None or col_name.casefold() in {n.casefold() for n in physical}:
                    return False
            elif col_name.casefold() in {n.casefold() for n in
                                         (source.outer_columns or _select_output_names(source.expression, self.dialect))}:
                return False
        return True

    def validate(self, sql: str, parameters: dict[str, Any] | None = None, *, operator: str = "select", result_columns: Iterable[str] = ()) -> ValidatedQuery:
        try:
            tree = assert_readonly_sql(sql, self.dialect, parameters=parameters, check_parameters=True)
            self._authorize(tree)
            derived = tuple(sorted({node.alias_or_name.casefold() for node in tree.find_all(exp.CTE)
                                    if node.alias_or_name}))
            return ValidatedQuery(sql, dict(parameters or {}), operator, tuple(result_columns),
                                  derived_count_sources=derived)
        except AutoDataGraphError:
            raise
        except Exception:
            raise AutoDataGraphError("unsafe_sql") from None

    def _exposed_columns(self, source: Scope) -> list[str]:
        if source.outer_columns:
            expr_parent = source.expression.parent
            alias_node = expr_parent.args.get("alias") if isinstance(expr_parent, exp.Expression) else None
            if isinstance(alias_node, exp.TableAlias) and alias_node.columns:
                return [_ident_name(c, self.dialect) for c in alias_node.columns]
            return [c.lower() if self.dialect == "postgres" else c for c in source.outer_columns]
        return _select_output_names(source.expression, self.dialect)

    def _authorize(self, tree: exp.Expression) -> None:
        validated_joins = set()
        validated_columns = set()
        # Post-order tracking across scopes:
        # - scope_real_cols: output columns backed by at least one real table column (non-constant)
        # - scope_row_amp / scope_str_amp: CTE/derived-table amplification bounds
        scope_real_cols: dict[int, set[str]] = {}
        scope_row_amp: dict[int, int] = {}
        scope_str_amp: dict[int, int] = {}

        for scope in checked_query_scopes(tree):
            # Map resolved source alias -> (node, source)
            resolved_sources: dict[str, tuple[exp.Expression, Any]] = {}
            for raw_alias, (node, source) in scope.selected_sources.items():
                res_alias = _source_alias_name(node, raw_alias, self.dialect)
                resolved_sources[res_alias] = (node, source)

            # First validate all referenced physical tables in this scope
            for _, (_, source) in resolved_sources.items():
                if isinstance(source, exp.Table):
                    if source.catalog:
                        raise AutoDataGraphError("unauthorized_object")
                    db = _ident_name(source.args.get("db"), self.dialect)
                    if is_forbidden_system_schema(db, self.dialect):
                        raise AutoDataGraphError("unauthorized_object")
                    name = self._table_name(source)
                    if name not in self.tables:
                        raise AutoDataGraphError("unauthorized_object")
                    # Type checks apply to referenced columns below. An unrelated
                    # custom-type column must not disable safe text projections.

            def _is_real_source_column(col: exp.Column, alias_key: str) -> bool:
                entry = resolved_sources.get(alias_key)
                if entry is None:
                    return False
                _, src = entry
                if isinstance(src, exp.Table):
                    return True
                col_name = _ident_name(col.this, self.dialect)
                return col_name in scope_real_cols.get(id(src), set())

            from_clause = scope.expression.args.get("from_") or scope.expression.args.get("from")
            from_alias = (
                _source_alias_name(from_clause.this, from_clause.this.alias_or_name, self.dialect)
                if from_clause is not None else ""
            )
            bound = {from_alias} if from_alias else set()
            bound_folded = {from_alias.casefold()} if from_alias else set()
            for join in scope.expression.args.get("joins", []):
                alias = _source_alias_name(join.this, join.this.alias_or_name, self.dialect)
                if not alias or alias in bound or alias.casefold() in bound_folded:
                    raise AutoDataGraphError("invalid_join_alias")
                on = join.args.get("on")
                parts = self._conjuncts(on)
                connected = False
                for part in parts:
                    if any(
                        (col_tbl := _ident_name(column.args.get("table"), self.dialect))
                        and col_tbl not in bound | {alias}
                        for column in part.find_all(exp.Column)
                    ):
                        raise AutoDataGraphError("unbound_join_alias")
                    if not isinstance(part, exp.EQ) or not isinstance(part.left, exp.Column) or not isinstance(part.right, exp.Column):
                        continue
                    left = _ident_name(part.left.args.get("table"), self.dialect)
                    right = _ident_name(part.right.args.get("table"), self.dialect)
                    if not left or not right or {left, right} - (bound | {alias}):
                        raise AutoDataGraphError("unbound_join_alias")
                    if ((left == alias and right in bound) or (right == alias and left in bound)):
                        # Both join keys must trace to real table columns, never constant
                        # projections like `(SELECT 1 AS k ...) a JOIN (SELECT 1 AS k ...) b ON a.k = b.k`.
                        if _is_real_source_column(part.left, left) and _is_real_source_column(part.right, right):
                            connected = True
                if not connected:
                    raise AutoDataGraphError("unbounded_join_forbidden")
                bound.add(alias)
                bound_folded.add(alias.casefold())
                validated_joins.add(id(join))

            # Scalar-subquery scopes can propagate unqualified child columns as
            # apparent external references before SQLGlot resolves names. Child
            # scopes are visited first, so skip only the exact AST nodes already
            # authorized there. A genuinely unbound/correlated child reference
            # still fails its own authorization; names alone never grant reuse.
            own_columns = list(scope.find_all(exp.Column))
            columns = [column for column in scope.columns if id(column) not in validated_columns
                       and not self._output_alias(column, scope)]
            checked_ids = {id(column) for column in columns}
            for column in own_columns:
                if id(column) in checked_ids:
                    continue
                # sqlglot's optimizer view omits unqualified HAVING columns and
                # apparent output aliases inside ORDER/DISTINCT expressions.
                # Those expressions can bind physical input columns instead;
                # authorization must inspect them even when optimization does
                # not. Bare ORDER/GROUP aliases need the scope-specific checks
                # above. HAVING aliases must repeat their expression (or use an
                # outer SELECT) in this SQL subset.
                if not self._output_alias(column, scope):
                    columns.append(column)
            for column in columns:
                if column.is_star:
                    raise AutoDataGraphError("wildcard_projection_forbidden")
                if column.catalog:
                    raise AutoDataGraphError("unauthorized_column")
                col_db = _ident_name(column.args.get("db"), self.dialect)
                col_table = _ident_name(column.args.get("table"), self.dialect)
                col_name = _ident_name(column.this, self.dialect)
                matches = []
                for alias, (_, source) in resolved_sources.items():
                    if col_table and col_table != alias:
                        continue
                    if isinstance(source, exp.Table):
                        if col_db and col_db != _ident_name(source.args.get("db"), self.dialect):
                            continue
                        name = self._table_name(source)
                        selected = next((c for c in self.tables[name].columns if c.name == col_name), None)
                        # Uploaded cells may have heterogeneous primitive types.
                        # SQLite can project them without invoking a user type;
                        # comparisons are separately rejected by Predicate/1.0.
                        declared_type = normalized_type(selected.data_type, self.dialect) if selected else None
                        if selected and declared_type not in SAFE_TYPES and not (
                                self.dialect == "sqlite" and declared_type == "mixed" or
                                self.dialect == "mysql" and declared_type == "json"):
                            raise AutoDataGraphError("untrusted_column_type")
                        matches.append(selected is not None)
                    else:
                        if col_db:
                            continue
                        # A CTE/derived-table column list renames the inner
                        # projection. Its source columns were authorized in
                        # the child scope; only the exposed names are visible
                        # here. Ignoring this list rejects ordinary unpivot
                        # queries such as WITH items(code) AS (SELECT l1_code…).
                        exposed = self._exposed_columns(source)
                        matches.append(col_name in exposed)
                if not any(matches):
                    # Output aliases are already resolved/excluded by Scope;
                    # never treat an arbitrary selected name as authorization.
                    raise AutoDataGraphError("unauthorized_column")
                if not col_table and sum(matches) > 1:
                    raise AutoDataGraphError("ambiguous_column")
            for star in scope.stars:
                # COUNT(*) is the only admitted wildcard; SELECT * exposes columns.
                if not isinstance(star.parent, exp.Count):
                    raise AutoDataGraphError("wildcard_projection_forbidden")
            validated_columns.update(id(column) for column in own_columns)

            # Compute non-constant output columns and CTE/string amplification for this scope.
            if scope.union_scopes:
                child_reals = [scope_real_cols.get(id(child), set()) for child in scope.union_scopes]
                exposed_names = self._exposed_columns(scope)
                branch_name_lists = [_select_output_names(child.expression, self.dialect) for child in scope.union_scopes]
                real_out: set[str] = set()
                for idx, out_name in enumerate(exposed_names):
                    if all(
                        idx < len(b_names) and b_names[idx] in b_reals
                        for b_names, b_reals in zip(branch_name_lists, child_reals)
                    ):
                        real_out.add(out_name)
                scope_real_cols[id(scope)] = real_out
                row_amp = sum(scope_row_amp.get(id(child), 1) for child in scope.union_scopes)
                str_amp = max((scope_str_amp.get(id(child), 1) for child in scope.union_scopes), default=1)
            else:
                def _expr_has_real_col(expr: exp.Expression) -> bool:
                    for c in expr.find_all(exp.Column):
                        ct = _ident_name(c.args.get("table"), self.dialect)
                        cn = _ident_name(c.this, self.dialect)
                        for al, (_, src) in resolved_sources.items():
                            if ct and ct != al:
                                continue
                            if isinstance(src, exp.Table):
                                return True
                            if cn in scope_real_cols.get(id(src), set()):
                                return True
                    return False

                exposed_names = self._exposed_columns(scope)
                real_out = set()
                if isinstance(scope.expression, exp.Select):
                    for idx, item in enumerate(scope.expression.selects):
                        if idx < len(exposed_names):
                            target = item.this if isinstance(item, exp.Alias) else item
                            if target is not None and _expr_has_real_col(target):
                                real_out.add(exposed_names[idx])
                scope_real_cols[id(scope)] = real_out

                # Bound exponential CTE self-join fan-out & chained DPipe string bombs.
                cte_counts = Counter(
                    id(src) for _, (_, src) in resolved_sources.items()
                    if isinstance(src, Scope) and src.is_cte
                )
                row_amp = 1
                max_child_str = 1
                for _, (_, src) in resolved_sources.items():
                    if isinstance(src, Scope):
                        child_amp = scope_row_amp.get(id(src), 1)
                        if src.is_cte and cte_counts[id(src)] > 1:
                            child_amp = max(2, child_amp * 2)
                        row_amp *= child_amp
                        max_child_str = max(max_child_str, scope_str_amp.get(id(src), 1))
                local_dpipes = sum(1 for _ in scope.find_all(exp.DPipe))
                str_amp = max_child_str * (local_dpipes + 1) if local_dpipes else max_child_str

            if row_amp > MAX_CTE_FANOUT or str_amp > MAX_STRING_AMP:
                raise AutoDataGraphError("unsafe_sql")
            scope_row_amp[id(scope)] = row_amp
            scope_str_amp[id(scope)] = str_amp

        if any(id(join) not in validated_joins for join in tree.find_all(exp.Join)):
            raise AutoDataGraphError("unsupported_join_shape")
