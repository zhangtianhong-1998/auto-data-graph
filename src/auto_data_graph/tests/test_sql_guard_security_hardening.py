"""Comprehensive security & anti-write guardrail tests for SQLGuard, adapters, MCP, and SQL preview."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from auto_data_graph.contracts import ColumnSpec, ExtractionGoal, TableSpec
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.mcp import RuntimeMCPService
from auto_data_graph.query import SQLGuard, assert_readonly_sql, is_write_or_mutation_sql
from auto_data_graph.query.compiler import mysql_driver_sql, postgres_driver_sql
from auto_data_graph.runtime.budget import BudgetAllocator
from auto_data_graph.runtime.source_tools import ToolExecutor
from auto_data_graph.sources.gauss import GaussSource
from auto_data_graph.sources.memory import MemorySource
from auto_data_graph.web.app import create_app
from auto_data_graph.web.sql_preview import _sql_result


def _items_table(*cols: str, schema: str = "public", name: str = "items") -> TableSpec:
    return TableSpec(
        source_id="s1",
        schema=schema,
        name=name,
        columns=[ColumnSpec(name=c, data_type="text") for c in cols],
    )


# ---------------------------------------------------------------------------
# 1. Anti-Write / Anti-Mutation Guardrails (INSERT / UPDATE / DELETE / DDL / DCL / TCL)
# ---------------------------------------------------------------------------

WRITE_AND_MUTATION_STATEMENTS = [
    "INSERT INTO public.items (code) VALUES ('x')",
    "INSERT INTO public.items (code) SELECT code FROM public.items",
    "UPDATE public.items SET code = 'hacked'",
    "UPDATE public.items SET code = 'hacked' WHERE code = 'a'",
    "DELETE FROM public.items",
    "DELETE FROM public.items WHERE code = 'a'",
    "REPLACE INTO public.items (code) VALUES ('x')",
    "MERGE INTO public.items t USING public.items s ON t.code = s.code WHEN MATCHED THEN DELETE",
    "DROP TABLE public.items",
    "ALTER TABLE public.items ADD COLUMN hacked TEXT",
    "CREATE TABLE public.evil (id INT)",
    "TRUNCATE TABLE public.items",
    "GRANT ALL ON public.items TO public",
    "REVOKE SELECT ON public.items FROM public",
    "WITH d AS (DELETE FROM public.items RETURNING code) SELECT code FROM d",
    "WITH u AS (UPDATE public.items SET code = 'x' RETURNING code) SELECT code FROM u",
    "WITH i AS (INSERT INTO public.items (code) VALUES ('x') RETURNING code) SELECT code FROM i",
    "SELECT code FROM public.items; DELETE FROM public.items",
    "SELECT code FROM public.items; UPDATE public.items SET code = 'x'",
    "SELECT code FROM public.items; DROP TABLE public.items",
    "SELECT code FROM public.items FOR UPDATE",
    "SELECT code FROM public.items FOR SHARE",
    "SELECT code INTO public.backup FROM public.items",
    "SELECT code FROM public.items INTO OUTFILE '/tmp/dump'",
    "CALL dangerous_proc()",
    "COPY public.items TO '/tmp/dump'",
    "LOAD DATA INFILE '/tmp/in' INTO TABLE public.items",
    "PRAGMA query_only = OFF",
    "ATTACH DATABASE '/tmp/x.db' AS evil",
    "SET SESSION transaction_read_only = OFF",
    "BEGIN; DELETE FROM public.items; COMMIT",
    "VACUUM",
]


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite"])
@pytest.mark.parametrize("sql", WRITE_AND_MUTATION_STATEMENTS)
def test_sqlguard_and_assert_readonly_unconditionally_block_all_write_mutations(dialect, sql):
    guard = SQLGuard([_items_table("code")], dialect=dialect)
    with pytest.raises(AutoDataGraphError) as exc:
        guard.validate(sql)
    assert exc.value.code == "unsafe_sql"

    with pytest.raises(AutoDataGraphError) as exc2:
        assert_readonly_sql(sql, dialect)
    assert exc2.value.code == "unsafe_sql"


@pytest.mark.parametrize("sql", [
    "INSERT INTO public.items (code) VALUES ('x')",
    "UPDATE public.items SET code = 'x'",
    "DELETE FROM public.items",
    "DROP TABLE public.items",
    "ALTER TABLE public.items ADD COLUMN c TEXT",
    "CREATE TABLE public.x (id INT)",
    "TRUNCATE TABLE public.items",
    "WITH d AS (DELETE FROM public.items RETURNING code) SELECT code FROM d",
    "SELECT code FROM public.items; DELETE FROM public.items",
])
def test_tool_executor_and_mcp_flag_readonly_violation_and_never_mutate_data(tmp_path, sql):
    # 1. ToolExecutor (construction-time agent boundary)
    table = _items_table("code")
    with MemorySource([table], {table.qualified_name: [("A",), ("B",)]}) as src:
        tools = ToolExecutor(src, ExtractionGoal(), BudgetAllocator(), allow_source_samples=True)
        res = tools.execute("execute_readonly_sql", {"sql": sql})
        assert res["status"] == "error"
        assert res["code"] == "unsafe_sql"
        assert res.get("readonly_violation") is True
        assert "strictly forbidden" in res.get("guidance", "").lower()
        assert src.stats.queries == 0
        # Verify underlying data is completely untouched
        check = tools.execute("execute_readonly_sql", {"sql": "SELECT code FROM public.items ORDER BY code"})
        assert check["status"] == "ok" and check["data"]["rows"] == [["A"], ["B"]]
        tools.close()

    # 2. Runtime MCP + REST API (external agent boundary)
    client = TestClient(create_app(tmp_path / "ws", frontend_dir=tmp_path / "missing"))
    assert client.post("/api/projects", json={"name": "ro", "project_id": "ro"}).status_code == 201
    etag = client.get("/api/projects/ro/config").headers["etag"]
    r = client.post(
        "/api/projects/ro/files",
        headers={"If-Match": etag},
        files={"file": ("items.csv", b"code\nA\nB\n", "text/csv")},
    )
    assert r.status_code == 201
    meta = client.post("/api/projects/ro/metadata/refresh").json()
    sid = meta["tables"][0]["source_id"]
    svc = RuntimeMCPService(client.app.state.workspace, "ro", allow_sql_execution=True)

    v = svc.validate_sql(sid, sql)
    assert v["valid"] is False and v["code"] == "unsafe_sql"
    assert v.get("readonly_violation") is True

    ex = svc.execute_readonly_sql(sid, sql)
    assert ex["status"] == "error" and ex["code"] == "unsafe_sql"
    assert ex.get("readonly_violation") is True
    assert is_write_or_mutation_sql(sql, "sqlite") is True

    # Data remains intact
    ok = svc.execute_readonly_sql(sid, "SELECT code FROM public.items ORDER BY code")
    assert ok["status"] == "ok" and ok["rows"] == [["A"], ["B"]] and ok["readonly_enforced"] is True


def test_memory_source_enforces_sqlite_query_only_and_engine_limits():
    table = _items_table("code")
    with MemorySource([table], {table.qualified_name: [("A",)]}) as src:
        # C-engine PRAGMA query_only=ON + authorizer block raw writes even if SQLGuard were bypassed
        with pytest.raises(sqlite3.DatabaseError):
            src._db.execute("DELETE FROM public.items")
        with pytest.raises(sqlite3.DatabaseError):
            src._db.execute("INSERT INTO public.items VALUES ('B')")
        with pytest.raises(sqlite3.DatabaseError):
            src._db.execute("UPDATE public.items SET code = 'X'")
        with pytest.raises(sqlite3.DatabaseError):
            src._db.execute("DROP TABLE public.items")
        # Engine-level memory/expression bounds are installed (far below SQLite's 1GB default)
        assert src._db.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) <= 4 * 1024 * 1024
        assert src._db.getlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH) <= 128
        assert src._db.getlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT) <= 64


# ---------------------------------------------------------------------------
# 2. High-Severity Fix: Postgres/GaussDB Identifier Folding & ORDER BY Hidden Column Bypass
# ---------------------------------------------------------------------------

def test_postgres_unquoted_case_folding_cannot_read_hidden_column_or_unauthorized_table():
    # Authorized mixed-case column "Code", hidden lowercase column "code"
    t_col = _items_table("Code")
    g_col = SQLGuard([t_col], dialect="postgres", physical_columns={"public.items": ["Code", "code"]})
    with pytest.raises(AutoDataGraphError, match="unauthorized_column"):
        g_col.validate("SELECT Code FROM public.items")
    vq = g_col.validate('SELECT "Code" FROM public.items')
    assert postgres_driver_sql(vq) == 'SELECT "Code" FROM "public"."items"'

    # Authorized mixed-case table public."Items", unauthorized lowercase public.items
    t_tbl = _items_table("id", name="Items")
    g_tbl = SQLGuard([t_tbl], dialect="postgres", physical_columns={"public.Items": ["id"]})
    with pytest.raises(AutoDataGraphError, match="unauthorized_object"):
        g_tbl.validate("SELECT id FROM public.Items")
    vq_tbl = g_tbl.validate('SELECT id FROM public."Items"')
    assert postgres_driver_sql(vq_tbl) == 'SELECT "id" FROM "public"."Items"'

    # Authorized lowercase column "code" referenced as unquoted CODE folds safely to "code"
    t_low = _items_table("code")
    g_low = SQLGuard([t_low], dialect="postgres", physical_columns={"public.items": ["code", "secret"]})
    vq_low = g_low.validate("SELECT CODE FROM PUBLIC.ITEMS")
    assert postgres_driver_sql(vq_low) == 'SELECT "code" FROM "public"."items"'


@pytest.mark.parametrize("sql", [
    'SELECT code AS "Secret" FROM public.items ORDER BY Secret',
    'SELECT code AS "SECRET" FROM public.items ORDER BY SECRET',
    'SELECT code AS secret FROM public.items ORDER BY secret',
    'SELECT code AS secret FROM public.items ORDER BY secret DESC',
])
def test_postgres_order_by_cannot_shadow_or_oracle_hidden_physical_column(sql):
    guard = SQLGuard(
        [_items_table("code")],
        dialect="postgres",
        physical_columns={"public.items": ["code", "secret"]},
    )
    with pytest.raises(AutoDataGraphError, match="unauthorized_column"):
        guard.validate(sql)


def test_postgres_order_by_quoted_unquoted_mismatch_blocked_even_without_physical_columns():
    guard = SQLGuard([_items_table("code")], dialect="postgres")
    with pytest.raises(AutoDataGraphError, match="unauthorized_column"):
        guard.validate('SELECT code AS "Secret" FROM public.items ORDER BY Secret')
    # Legitimate matching output alias still succeeds
    assert guard.validate('SELECT code AS "Secret" FROM public.items ORDER BY "Secret"')
    assert guard.validate('SELECT code AS code_alias FROM public.items ORDER BY code_alias')


# ---------------------------------------------------------------------------
# 3. High-Severity Fix: MCP/REST goal.source_scope & _SENSITIVE Column Enforcement + LIMIT 1.5
# ---------------------------------------------------------------------------

def test_mcp_and_rest_sql_enforce_goal_source_scope_sensitive_columns_group_alias_and_safe_limit(tmp_path):
    client = TestClient(create_app(tmp_path / "ws", frontend_dir=tmp_path / "missing"), raise_server_exceptions=False)
    assert client.post("/api/projects", json={"name": "sec", "project_id": "sec"}).status_code == 201
    ws = client.app.state.workspace

    etag = client.get("/api/projects/sec/config").headers["etag"]
    r1 = client.post(
        "/api/projects/sec/files",
        headers={"If-Match": etag},
        files={"file": ("allowed.csv", b"id,name,password,secret_note\n1,Alice,P@SS123,TOP_SECRET\n", "text/csv")},
    )
    assert r1.status_code == 201
    r2 = client.post(
        "/api/projects/sec/files",
        headers={"If-Match": r1.headers["etag"]},
        files={"file": ("restricted.csv", b"id,salary\n1,999999\n", "text/csv")},
    )
    assert r2.status_code == 201

    meta = client.post("/api/projects/sec/metadata/refresh").json()
    sid_a = next(t["source_id"] for t in meta["tables"] if t["name"] == "allowed")
    sid_r = next(t["source_id"] for t in meta["tables"] if t["name"] == "restricted")

    cfg = ws.get_config("sec")
    ws.save_config("sec", {
        **cfg,
        "goal": {
            **cfg.get("goal", {}),
            "source_scope": [f"{sid_a}:public.allowed"],
            "excluded_columns": ["secret_note"],
        },
    })
    svc = RuntimeMCPService(ws, "sec", allow_sql_execution=True)

    # 1. Table outside goal.source_scope is blocked in validate_sql, execute_readonly_sql, REST, and get_table_schema
    assert svc.validate_sql(sid_r, "SELECT id, salary FROM public.restricted")["valid"] is False
    ex_r = client.post("/api/projects/sec/sql/execute", json={"source_id": sid_r, "sql": "SELECT id, salary FROM public.restricted"})
    assert ex_r.status_code == 200 and ex_r.json()["status"] == "error"
    assert "999999" not in ex_r.text

    schema_tables = svc.get_table_schema()["tables"]
    assert [t["table"] for t in schema_tables] == ["allowed"]
    cols = {c["name"] for c in schema_tables[0]["columns"]}
    assert "name" in cols and "password" not in cols and "secret_note" not in cols

    # 2. Sensitive column `password` is blocked even without manual excluded_columns entry
    v_pw = svc.validate_sql(sid_a, "SELECT id, password FROM public.allowed")
    assert v_pw["valid"] is False and v_pw["code"] == "unauthorized_column"
    ex_pw = svc.execute_readonly_sql(sid_a, "SELECT id, password FROM public.allowed")
    assert ex_pw["status"] == "error" and ex_pw["code"] == "unauthorized_column"
    assert "P@SS123" not in json.dumps(ex_pw)

    # 3. Float LIMIT 1.5 returns structured error (HTTP 200), never HTTP 500
    resp_lim = client.post("/api/projects/sec/sql/execute", json={"source_id": sid_a, "sql": "SELECT id FROM public.allowed LIMIT 1.5"})
    assert resp_lim.status_code == 200
    assert resp_lim.json()["status"] == "error"
    assert resp_lim.json()["code"] == "invalid_result_limit"

    # 4. Valid GROUP BY output alias works consistently in both validate_sql and execute_readonly_sql
    grp_sql = "SELECT name AS grp, COUNT(*) AS cnt FROM public.allowed GROUP BY grp"
    assert svc.validate_sql(sid_a, grp_sql)["valid"] is True
    grp_res = svc.execute_readonly_sql(sid_a, grp_sql)
    assert grp_res["status"] == "ok" and grp_res["rows"] == [["Alice", 1]]

    # 5. GROUP BY alias colliding with hidden/sensitive physical column is still blocked
    assert svc.validate_sql(sid_a, "SELECT name AS password, COUNT(*) FROM public.allowed GROUP BY password")["valid"] is False
    assert svc.execute_readonly_sql(sid_a, "SELECT name AS password, COUNT(*) FROM public.allowed GROUP BY password")["status"] == "error"


# ---------------------------------------------------------------------------
# 4. Medium-Severity Fixes: Hints, System Schemas, Constant-Key Cartesian Join, CTE/DPipe Bombs, SQL Preview
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("dialect,sql", [
    ("mysql", "SELECT DISTINCT /*+ MAX_EXECUTION_TIME(1000000) */ code FROM public.items"),
    ("mysql", "SELECT /*+ SET_VAR(max_execution_time=999999) */ code FROM public.items"),
    ("mysql", "SELECT code FROM public.items /*!50000 LIMIT 1 */"),
    ("postgres", "SELECT /*+ SET(statement_timeout '600s') */ code FROM public.items"),
    ("postgres", "SELECT /*+ Set(query_dop 64) */ code FROM public.items"),
    ("sqlite", "SELECT /*+ evil */ code FROM public.items"),
    ("postgres", "SELECT 'a\x00b' FROM public.items"),
    ("mysql", "SELECT 'a\x00b' FROM public.items"),
    ("sqlite", "SELECT 'a\x00b' FROM public.items"),
])
def test_hints_executable_comments_and_nul_bytes_blocked_across_dialects(dialect, sql):
    guard = SQLGuard([_items_table("code")], dialect=dialect)
    with pytest.raises(AutoDataGraphError, match="unsafe_sql"):
        guard.validate(sql)


def test_ordinary_comments_and_hint_like_string_literals_remain_allowed():
    t = _items_table("code")
    g_m = SQLGuard([t], dialect="mysql")
    vq = g_m.validate("SELECT '/*!50000 data */' AS note, '/*+ text */' AS note2 FROM public.items /* harmless */")
    assert "harmless" not in mysql_driver_sql(vq)


@pytest.mark.parametrize("schema", ["pg_catalog", "information_schema", "pg_toast", "pg_temp_1", "dbe_perf", "gs_package", "PG_CATALOG"])
def test_postgres_and_gauss_block_system_schemas_even_if_misregistered(schema):
    t = _items_table("oid", schema=schema, name="pg_class")
    with pytest.raises(AutoDataGraphError, match="unauthorized_object"):
        SQLGuard([t], dialect="postgres").validate(f'SELECT "oid" FROM "{schema}"."pg_class"')
    with pytest.raises(AutoDataGraphError, match="system_catalog_forbidden"):
        GaussSource("fixture-dsn", allowed_tables=[f"{schema}.pg_class"], connect_factory=lambda _: None)


@pytest.mark.parametrize("dialect", ["postgres", "mysql", "sqlite"])
def test_constant_key_derived_table_cartesian_join_and_cte_string_bombs_blocked(dialect):
    guard = SQLGuard([_items_table("code")], dialect=dialect)

    # Constant-column fake equijoin bypass of CROSS JOIN ban
    fake_join = (
        "SELECT a.code, b.code "
        "FROM (SELECT 1 AS k, code FROM public.items) a "
        "JOIN (SELECT 1 AS k, code FROM public.items) b ON a.k = b.k"
    )
    with pytest.raises(AutoDataGraphError, match="unbounded_join_forbidden"):
        guard.validate(fake_join)

    # Real column derived-table join remains allowed
    real_join = (
        "SELECT a.code, b.code "
        "FROM (SELECT code AS k, code FROM public.items) a "
        "JOIN (SELECT code AS k, code FROM public.items) b ON a.k = b.k"
    )
    assert guard.validate(real_join)

    # Exponential CTE self-join fan-out bomb (c0 -> c1 -> c2 -> c3 -> c4)
    cte_bomb = (
        "WITH c0 AS (SELECT code FROM public.items), "
        "c1 AS (SELECT a.code FROM c0 a JOIN c0 b ON a.code = b.code), "
        "c2 AS (SELECT a.code FROM c1 a JOIN c1 b ON a.code = b.code), "
        "c3 AS (SELECT a.code FROM c2 a JOIN c2 b ON a.code = b.code) "
        "SELECT COUNT(*) FROM c3"
    )
    with pytest.raises(AutoDataGraphError, match="unsafe_sql"):
        guard.validate(cte_bomb)

    # Exponential DPipe string concatenation memory bomb
    if dialect != "mysql":
        str_bomb = (
            "WITH c0 AS (SELECT 'aaaaaaaaaa' AS s FROM public.items), "
            "c1 AS (SELECT s||s||s||s||s||s||s||s||s||s AS s FROM c0), "
            "c2 AS (SELECT s||s||s||s||s||s||s||s||s||s AS s FROM c1) "
            "SELECT LENGTH(s) FROM c2"
        )
        with pytest.raises(AutoDataGraphError, match="unsafe_sql"):
            guard.validate(str_bomb)


def test_column_db_mismatch_and_case_colliding_join_aliases_blocked():
    guard = SQLGuard([_items_table("code")], dialect="postgres")
    with pytest.raises(AutoDataGraphError, match="unauthorized_column"):
        guard.validate("SELECT other_db.items.code FROM public.items")
    with pytest.raises(AutoDataGraphError, match="invalid_join_alias"):
        guard.validate("SELECT a.code, A.code FROM public.items a JOIN public.items A ON a.code = A.code")


@pytest.mark.parametrize("sid,sql", [
    ("pg", "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM t) SELECT n FROM t, public.items"),
    ("pg", "SELECT a.code FROM public.items a CROSS JOIN public.items b"),
    ("pg", "SELECT /*+ SET(statement_timeout '600s') */ code FROM public.items"),
    ("pg", "INSERT INTO public.items (code) VALUES ('x')"),
    ("pg", "UPDATE public.items SET code = 'x'"),
    ("my", "SELECT JSON_EXTRACT(code, '$.a') FROM business.items"),
    ("my", "SELECT DISTINCT /*+ MAX_EXECUTION_TIME(1000000) */ code FROM business.items"),
])
def test_sql_preview_enforces_strict_sqlguard_allowlist(sid, sql):
    catalogs = {
        "pg": ("postgres", {"public": {"items": {"code": "UNKNOWN"}}}),
        "my": ("mysql", {"business": {"items": {"code": "UNKNOWN"}}}),
    }
    with pytest.raises(AutoDataGraphError, match="sql_preview_invalid_output"):
        _sql_result(json.dumps({"source_id": sid, "sql": sql}), catalogs)
