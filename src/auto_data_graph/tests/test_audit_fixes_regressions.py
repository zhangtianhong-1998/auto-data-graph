"""Regression tests for bugs identified and fixed during the independent software audit."""

from __future__ import annotations

import datetime
import io
import json
import math
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import openpyxl
import pytest
from fastapi.testclient import TestClient

from auto_data_graph.construction.contexts import materialize_business_context
from auto_data_graph.construction.fusion import deduplicate_supports, relation_identity
from auto_data_graph.construction.hierarchy_complementary_properties import complementary_columns
from auto_data_graph.construction.inheritance import freeze_inherited_graphs
from auto_data_graph.construction.merger import write_sharded_graph
from auto_data_graph.construction.overlap_review import _CallCounter
from auto_data_graph.construction.relation_fusion import (
    _apply_component_fusion,
    _hierarchy_types_semantically_compatible,
    _ordinary_types_semantically_compatible,
)
from auto_data_graph.construction.snapshot_registry import register_access_context, snapshot_id
from auto_data_graph.construction.workflow import resolve_workflow_plan
from auto_data_graph.construction.workspace import read_internal_yaml
from auto_data_graph.documents.core import load_document
from auto_data_graph.errors import AutoDataGraphError, BudgetExceeded
from auto_data_graph.query.compiler import QueryCompiler
from auto_data_graph.query.guard import MAX_CTES, SQLGuard
from auto_data_graph.retrieval.agent_context import agent_context
from auto_data_graph.retrieval.intent import _resolve_scope
from auto_data_graph.retrieval.retriever import SubgraphRetriever
from auto_data_graph.retrieval.semantic_subgraph import (
    _build_related_tables,
    _cohorts_compatible_with_contexts,
    _extract_drill_targets_and_strip_modifiers,
    _kind_hint_map,
    retrieve_semantic_subgraph,
)
from auto_data_graph.retrieval.store_sqlite import SQLiteGraphIndex
from auto_data_graph.retrieval.sync import sync_graph_to_retrieval
from auto_data_graph.retrieval.vector_local import LocalNumpyVectorStore
from auto_data_graph.runtime.config import (
    EmbeddingConfig,
    ExtractionGoal,
    RunConfig,
    WorkflowConfig,
    WorkflowEdgeConfig,
    WorkflowMergeNodeConfig,
    WorkflowUnitConfig,
    load_config,
)
from auto_data_graph.runtime.trace_lifecycle import emit_trace, execution_trace
from auto_data_graph.source_values import TimeText, source_scalar
from auto_data_graph.sources.base import TableSpec
from auto_data_graph.sources.budget import BudgetedCursor, QueryBudget
from auto_data_graph.sources.csv import CSVSource
from auto_data_graph.sources.excel import ExcelSource
from auto_data_graph.sources.memory import MemorySource
from auto_data_graph.sources.scoped import GoalScopedSource
from auto_data_graph.tests.test_graph_storage_integration import graph as make_storage_graph
from auto_data_graph.web.app import create_app
from auto_data_graph.web.database_access import parse_table_list_excel
from auto_data_graph.web.execution import _force_kill_process
from auto_data_graph.web.graph_view_cache import (
    clear_graph_views,
    clear_project_graph_views,
    load_graph_view,
)
from auto_data_graph.web.retrieval_jobs import RetrievalJobs
from auto_data_graph.web.workspace import Workspace


def _table_spec(schema: str, name: str, cols: list[str], source_id: str = "s1") -> TableSpec:
    return TableSpec(
        source_id=source_id,
        schema=schema,
        name=name,
        columns=[{"name": c, "data_type": "text"} for c in cols],
    )


# ---------------------------------------------------------------------------
# Stage 1: SQL Guard, Query Compiler, Data Sources & Runtime
# ---------------------------------------------------------------------------


def test_sql_guard_blocks_unaliased_from_subquery_cross_join():
    guard = SQLGuard(
        [_table_spec("public", "a", ["id"]), _table_spec("public", "b", ["id"])],
        dialect="postgres",
    )
    sql = "SELECT a_id FROM (SELECT id AS a_id FROM public.a) CROSS JOIN (SELECT id AS b_id FROM public.b)"
    with pytest.raises(AutoDataGraphError) as exc:
        guard.validate(sql)
    assert exc.value.code in {"join_predicate_required", "unsafe_sql", "sql_join_unconstrained"}


def test_sql_guard_blocks_cte_amplification_limit():
    guard = SQLGuard([_table_spec("public", "t", ["id"])], dialect="postgres")
    ctes = ["c0 AS (SELECT id FROM public.t)"]
    for i in range(1, MAX_CTES + 2):
        ctes.append(f"c{i} AS (SELECT a.id FROM c{i-1} a JOIN c{i-1} b ON a.id = b.id)")
    sql = "WITH " + ", ".join(ctes) + f" SELECT id FROM c{MAX_CTES + 1}"
    with pytest.raises(AutoDataGraphError) as exc:
        guard.validate(sql)
    assert exc.value.code == "unsafe_sql"


def test_query_compiler_rejects_bool_limit_and_non_finite_float():
    t = _table_spec("app", "t", ["id", "val"])
    compiler = QueryCompiler([t], dialect="sqlite")
    with pytest.raises(AutoDataGraphError) as exc1:
        compiler.projection(t, ["id"], limit=True)
    assert exc1.value.code == "invalid_result_limit"

    with pytest.raises(AutoDataGraphError) as exc2:
        compiler.unpivot_probe(t, [{"code_column": "id", "name_column": "val", "role": "lvl1"}], limit=True)
    assert exc2.value.code == "invalid_result_limit"

    with pytest.raises(AutoDataGraphError) as exc3:
        compiler.unpivot_probe(t, [{"code_column": "id", "name_column": "val", "role": "lvl1"}], limit=0)
    assert exc3.value.code == "invalid_result_limit"

    with pytest.raises(AutoDataGraphError) as exc4:
        compiler.check_value_domain(t, "val", [math.nan])
    assert exc4.value.code == "invalid_domain"

    with pytest.raises(AutoDataGraphError) as exc5:
        compiler.check_value_domain(t, "val", [math.inf])
    assert exc5.value.code == "invalid_domain"


def test_source_scalar_supports_timedelta_and_still_rejects_bytes():
    val = source_scalar(datetime.timedelta(hours=1, minutes=2, seconds=3))
    assert isinstance(val, TimeText)
    assert str(val) == "01:02:03"

    neg = source_scalar(datetime.timedelta(seconds=-90))
    assert isinstance(neg, TimeText)
    assert str(neg) == "-00:01:30"

    with pytest.raises(AutoDataGraphError) as exc:
        source_scalar(b"\x01\x02")
    assert exc.value.code == "source_value_type_unsupported"


def test_excel_rejects_unsupported_zip_compression_and_non_xml_xxe(tmp_path: Path):
    xxe_path = tmp_path / "xxe.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["id", "name"])
    ws.append(["1", "Alpha"])
    wb.save(xxe_path)
    with zipfile.ZipFile(xxe_path, "a") as zf:
        zf.writestr("customPart.bin", '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><a/>')
    with pytest.raises(AutoDataGraphError) as exc:
        ExcelSource(xxe_path, source_id="ex")
    assert exc.value.code == "excel_xml_entities_forbidden"

    lzma_path = tmp_path / "lzma.xlsx"
    with zipfile.ZipFile(lzma_path, "w", compression=zipfile.ZIP_LZMA) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
    with pytest.raises(AutoDataGraphError) as exc2:
        ExcelSource(lzma_path, source_id="ex2")
    assert exc2.value.code == "excel_expansion_limit"


def _exec_rows(src, sql: str) -> list[dict]:
    q = src.compiler.guard.validate(sql)
    out = []
    for batch in src.execute(q):
        for row in batch.rows():
            out.append(dict(zip(batch.columns, row)))
    return out


def test_excel_propagates_vertical_merged_cells_and_rejects_error_header(tmp_path: Path):
    merged_path = tmp_path / "merged.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Org"
    ws.append(["Region", "Site", "Amount"])
    ws.append(["North", "S1", 10])
    ws.append([None, "S2", 20])
    ws.merge_cells("A2:A3")
    wb.save(merged_path)

    src = ExcelSource(merged_path, source_id="ex_merge")
    try:
        rows = _exec_rows(src, 'SELECT "Region", "Site", "Amount" FROM public."Org" ORDER BY "Site"')
        assert len(rows) == 2
        assert rows[0]["Region"] == "North"
        assert rows[1]["Region"] == "North"
    finally:
        src.close()

    err_path = tmp_path / "err_hdr.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.title = "Bad"
    ws2.append(["#REF!", "val"])
    ws2.append(["a", 1])
    wb2.save(err_path)
    with pytest.raises(AutoDataGraphError) as exc:
        ExcelSource(err_path, source_id="ex_err")
    assert exc.value.code == "excel_error_header"


def test_excel_multi_section_and_negative_leading_zero_formatting(tmp_path: Path):
    wb_path = tmp_path / "lz.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Codes"
    ws.append(["code_multi", "code_neg", "code_zero"])
    ws.append([7, -7, 0])
    ws["A2"].number_format = "0000;0000;0000;@"
    ws["B2"].number_format = "0000"
    ws["C2"].number_format = "0000;0000;0000"
    wb.save(wb_path)

    src = ExcelSource(wb_path, source_id="ex_lz")
    try:
        rows = _exec_rows(src, 'SELECT code_multi, code_neg, code_zero FROM public."Codes"')
        assert len(rows) == 1
        assert rows[0]["code_multi"] == "0007"
        assert rows[0]["code_neg"] == "-0007"
        assert rows[0]["code_zero"] == "0000"
    finally:
        src.close()


def test_excel_boolean_rewrite_is_scope_aware(tmp_path: Path):
    wb_path = tmp_path / "bool_scope.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "flags"
    ws1.append(["id", "flag"])
    ws1.append(["a", True])
    ws1.append(["b", False])
    ws2 = wb.create_sheet("counts")
    ws2.append(["id", "flag"])
    ws2.append(["a", 1])
    ws2.append(["b", 2])
    wb.save(wb_path)

    src = ExcelSource(wb_path, source_id="ex_bool")
    try:
        rows = _exec_rows(src, "SELECT id, flag FROM public.counts WHERE flag = 1")
        assert len(rows) == 1 and rows[0]["flag"] == 1
        bool_rows = _exec_rows(src, "SELECT id FROM public.flags WHERE flag = TRUE")
        assert [r["id"] for r in bool_rows] == ["a"]
    finally:
        src.close()


def test_goal_scoped_source_sheet_row_snapshot_checks_open_and_scope(tmp_path: Path):
    wb_path = tmp_path / "scoped.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "allowed"
    ws1.append(["id"])
    ws1.append(["1"])
    ws2 = wb.create_sheet("forbidden")
    ws2.append(["id"])
    ws2.append(["2"])
    wb.save(wb_path)

    base = ExcelSource(wb_path, source_id="ex_scoped")
    tables_by_name = {t.name: t for t in base.describe()}
    scoped = GoalScopedSource(base, ExtractionGoal(source_scope=["ex_scoped:public.allowed"]))
    try:
        assert scoped.sheet_row_snapshot(tables_by_name["allowed"]) is not None
        with pytest.raises(AutoDataGraphError) as exc:
            scoped.sheet_row_snapshot(tables_by_name["forbidden"])
        assert exc.value.code == "unauthorized_object"
    finally:
        scoped.close()
    with pytest.raises(AutoDataGraphError) as exc2:
        scoped.sheet_row_snapshot(tables_by_name["allowed"])
    assert exc2.value.code == "source_closed"


def test_budgeted_cursor_fetchmany_charges_budget():
    class FakeCursor:
        def __init__(self):
            self._rows = [("row1", 10), ("row2", 20), ("row3", 30)]

        def fetchmany(self, size=1):
            out = self._rows[:size]
            self._rows = self._rows[size:]
            return out

        def fetchall(self):
            out = list(self._rows)
            self._rows = []
            return out

        def fetchone(self):
            return self._rows.pop(0) if self._rows else None

    budget = QueryBudget(max_returned_rows=2, max_returned_bytes=10_000)
    cur = BudgetedCursor(FakeCursor(), budget)
    first = cur.fetchmany(2)
    assert len(first) == 2
    assert budget.returned_rows == 2
    with pytest.raises(AutoDataGraphError) as exc:
        cur.fetchmany(1)
    assert exc.value.code == "returned_rows_budget_exhausted"


def test_memory_source_nested_execution_restores_progress_handler_and_blocks_case_reserved_schema():
    with pytest.raises(AutoDataGraphError) as exc:
        MemorySource([_table_spec("MAIN", "t", ["id"], source_id="m")], {"MAIN.t": [{"id": "1"}]})
    assert exc.value.code == "reserved_schema"

    src = MemorySource([_table_spec("app", "t", ["id"], source_id="m2")], {"app.t": [{"id": "1"}, {"id": "2"}]})
    try:
        outer = src._read_cursor("SELECT id FROM app.t", (), (), 10)
        try:
            first_batch = next(outer)
            assert first_batch is not None
            assert len(src._progress_stack) == 1
            inner_batches = list(src._read_cursor("SELECT id FROM app.t", (), (), 10))
            assert inner_batches
            # Outer progress handler must remain on stack after inner cursor finishes
            assert len(src._progress_stack) == 1
        finally:
            outer.close()
        assert len(src._progress_stack) == 0
    finally:
        src.close()


def test_csv_source_rejects_bool_header_row(tmp_path: Path):
    p = tmp_path / "a.csv"
    p.write_text("id,name\n1,A\n", encoding="utf-8")
    with pytest.raises(AutoDataGraphError) as exc:
        CSVSource(
            p,
            source_id="c",
            encoding="utf-8",
            delimiter=",",
            header=True,
            null_values=[],
            type_inference="none",
            header_row=True,
        )
    assert exc.value.code == "csv_format_config_invalid"


def test_run_trace_redacts_embedding_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("TEST_EMBED_SECRET_ENV", "embed-env-secret-999")
    cfg = RunConfig(
        sources=[],
        record_trace=True,
        embedding=EmbeddingConfig(
            provider="openai_compatible",
            base_url="http://127.0.0.1:8002/v1",
            model="test-embed",
            api_key="embed-literal-secret-123",
            api_key_env="TEST_EMBED_SECRET_ENV",
        ),
    )
    trace_path = tmp_path / "trace.jsonl"
    with execution_trace(cfg, path=trace_path) as trace:
        assert trace is not None
        emit_trace("test", {"k1": "embed-literal-secret-123", "k2": "embed-env-secret-999"})
    raw = trace_path.read_text(encoding="utf-8")
    assert "embed-literal-secret-123" not in raw
    assert "embed-env-secret-999" not in raw


def test_load_config_rejects_yaml_aliases(tmp_path: Path):
    p = tmp_path / "cfg.yaml"
    p.write_text("a: &x [1, 2]\nb: *x\n", encoding="utf-8")
    with pytest.raises(AutoDataGraphError) as exc:
        load_config(p)
    assert exc.value.code == "config_invalid"


# ---------------------------------------------------------------------------
# Stage 2: Construction, Fusion, Workflow, & Evaluation
# ---------------------------------------------------------------------------


def test_hierarchy_complementary_properties_protects_provenance_display_columns():
    address = ("s1", "public", "org")
    keys = ("region_code",)
    boundary = SimpleNamespace(predicate=None, scope="public")
    nodes = {
        "n1": {
            "id": "n1",
            "type": "Region",
            "supports": [
                {
                    "source_id": "s1",
                    "schema": "public",
                    "table": "org",
                    "business_context": {"status": "global", "dimensions": {}},
                    "properties": {"disp_val": ["North"], "extra_val": ["E1"]},
                    "provenance": {
                        "key_columns": ["region_code"],
                        "label_column": "label_col",
                        "columns": ["region_code", "label_col", "disp_col", "extra_col"],
                        "display_columns": {"zh": "disp_col"},
                        "property_columns": {"disp_val": "disp_col", "extra_val": "extra_col"},
                    },
                }
            ],
        },
        "n2": {
            "id": "n2",
            "type": "Region",
            "supports": [
                {
                    "source_id": "s1",
                    "schema": "public",
                    "table": "org",
                    "business_context": {"status": "global", "dimensions": {}},
                    "properties": {},
                    "provenance": {
                        "key_columns": ["region_code"],
                        "label_column": "label_col",
                        "columns": ["region_code", "label_col"],
                        "property_columns": {},
                    },
                }
            ],
        },
    }
    members = {
        nid: SimpleNamespace(
            address=address,
            observations=[(keys, "label_col", "North", boundary, None)],
            has_slot_label_conflict=False,
            bindings={keys: [(keys, "label_col", "North", boundary, None)]},
        )
        for nid in ("n1", "n2")
    }
    physical_groups = {(address, keys, "R1"): {"n1", "n2"}}
    comp = complementary_columns(nodes, members, physical_groups)
    # `disp_col` is referenced in `provenance['display_columns']`, so it MUST be protected
    # and excluded from complementary optional columns, while `extra_col` is allowed.
    optional_for_n1 = comp["n1"].get((keys, "label_col"), set())
    assert "disp_col" not in optional_for_n1
    assert "extra_col" in optional_for_n1


def test_deduplicate_supports_does_not_mutate_input_provenance():
    sup1 = {
        "source_id": "s1",
        "schema": "public",
        "table": "t1",
        "row_count": 1,
        "evidence_refs": ["ref1"],
        "provenance": {"key_columns": ["id"], "evidence_refs": ["ref1"]},
        "identity_origins": [{"identity": {"id": "1"}, "key": "id"}],
    }
    sup2 = {
        "source_id": "s1",
        "schema": "public",
        "table": "t1",
        "row_count": 1,
        "evidence_refs": ["ref2"],
        "provenance": {"key_columns": ["id"], "evidence_refs": ["ref2"]},
        "identity_origins": [{"identity": {"id": "1"}, "key": "id2"}],
    }
    orig_refs = list(sup1["provenance"]["evidence_refs"])
    orig_origins = list(sup1["identity_origins"])
    item = {"id": "n1", "type": "Thing", "supports": [sup1, sup2]}
    deduplicate_supports(item)
    assert len(item["supports"]) == 1
    assert sup1["provenance"]["evidence_refs"] == orig_refs
    assert sup1["identity_origins"] == orig_origins


def test_overlap_review_call_counter_enforces_max_calls():
    class DummyBudget:
        def check_deadline(self):
            return None

    counter = _CallCounter(DummyBudget(), None, max_calls=2)
    counter.transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True}))
    req = httpx.Request("GET", "https://example.invalid/v1/chat")
    assert counter.handle_request(req).status_code == 200
    assert counter.handle_request(req).status_code == 200
    with pytest.raises(BudgetExceeded) as exc:
        counter.handle_request(req)
    assert exc.value.code == "model_call_budget_exhausted"
    assert counter.calls == 2


def test_relation_fusion_respects_explicit_relation_role_and_aborts_atomically_on_collision():
    defs = {
        "r_parent": {
            "description": "组织层级关系",
            "relation_role": "parent_of",
            "source_type": "Org",
            "target_type": "Org",
        },
        "r_peer": {
            "description": "组织层级关系",
            "relation_role": "collaborates_with",
            "source_type": "Org",
            "target_type": "Org",
        },
    }
    assert not _hierarchy_types_semantically_compatible("r_parent", "r_peer", defs, "Org")
    assert not _ordinary_types_semantically_compatible("r_parent", "r_peer", defs, "Org", "Org")

    canonical_id = relation_identity({"type": "rel_a", "source": "n1", "target": "n2"})
    e1 = {"id": "e1", "type": "rel_a", "source": "n1", "target": "n2", "properties": {}, "supports": []}
    e2 = {"id": "e2", "type": "rel_b", "source": "n1", "target": "n2", "properties": {}, "supports": []}
    e3 = {"id": "e3", "type": "rel_a", "source": "n3", "target": "n4", "properties": {}, "supports": []}
    e4 = {"id": "e4", "type": "rel_b", "source": "n3", "target": "n4", "properties": {}, "supports": []}
    blocker = {"id": canonical_id, "type": "unrelated", "source": "n9", "target": "n10", "properties": {}, "supports": []}
    graph = {
        "nodes": [],
        "edges": [e1, e2, e3, e4, blocker],
        "definitions": {
            "entities": {},
            "relations": {
                "rel_a": {"type": "rel_a", "source_type": "Org", "target_type": "Org"},
                "rel_b": {"type": "rel_b", "source_type": "Org", "target_type": "Org"},
            },
        },
    }
    snapshot = json.loads(json.dumps(graph["edges"]))
    fused_groups, collapsed = _apply_component_fusion(
        graph,
        rel_defs=graph["definitions"]["relations"],
        comp_types={"rel_a", "rel_b"},
        compat_groups={("n1", "n2"): [e1, e2], ("n3", "n4"): [e3, e4]},
        target_endpoints_for_group=lambda _k, g: (g[0]["source"], g[0]["target"]),
        canonical_def={"type": "rel_a", "source_type": "Org", "target_type": "Org"},
        fallback_def=None,
        deduplicate_changed=True,
        touched_rel_types=set(),
    )
    assert (fused_groups, collapsed) == (0, 0)
    assert graph["edges"] == snapshot


def test_materialize_business_context_checks_scalar_type_not_just_value():
    mapping = SimpleNamespace(
        business_context=SimpleNamespace(
            status="scoped",
            values={},
            columns={"year": "yr_col"},
        )
    )
    # Identity declares value=2025 with scalar_kind='text', while row yields integer 2025
    identity_ctx = {
        "status": "scoped",
        "dimensions": {"year": 2025},
        "value_types": {"year": "text"},
    }
    res = materialize_business_context(mapping, {"yr_col": 2025}, identity_context=identity_ctx)
    assert res["status"] == "unknown"
    assert any(c.get("reason") == "business_context_identity_conflict" for c in res.get("conflicts", []))


def test_workflow_pure_cycle_raises_cycle_detected():
    wf = WorkflowConfig.model_construct(
        enabled=True,
        legacy_merge=False,
        max_parallel_workers=2,
        enable_co_projection=False,
        units=[WorkflowUnitConfig(unit_id="u1", source_ids=["s1"])],
        merge_nodes=[
            WorkflowMergeNodeConfig(node_id="m1", merge_mode="deterministic"),
            WorkflowMergeNodeConfig(node_id="m2", merge_mode="deterministic"),
        ],
        edges=[
            WorkflowEdgeConfig(edge_id="e1", source="u1", target="m1"),
            WorkflowEdgeConfig(edge_id="e2", source="m1", target="m2"),
            WorkflowEdgeConfig(edge_id="e3", source="m2", target="m1"),
        ],
    )
    with pytest.raises(AutoDataGraphError) as exc:
        resolve_workflow_plan(wf)
    assert exc.value.code == "workflow_cycle_detected"


def test_frozen_evaluation_handles_model_without_usage_attr(tmp_path: Path):
    import inspect
    from auto_data_graph.evaluation import frozen

    src = inspect.getsource(frozen)
    assert "documents=load_documents" not in src
    assert "getattr(config.model, 'usage'" in src or "getattr(model" in src


# ---------------------------------------------------------------------------
# Stage 3: Retrieval, Vectorization, Agent Context, & Documents
# ---------------------------------------------------------------------------


def test_sqlite_index_chinese_description_bigram_search_and_large_id_batch_and_multisupport_edge_merge(tmp_path: Path):
    graph = {
        "support_visibility_version": 1,
        "definitions": {
            "entities": [{"type": "Device", "description": "设备", "key_names": ["code"]}],
            "relations": [{"type": "connects", "description": "连接"}],
        },
        "nodes": [
            {
                "id": f"n{i}",
                "type": "Device",
                "identity": {"code": f"D{i}"},
                "supports": [
                    {
                        "source_id": "s1",
                        "schema": "pub",
                        "table": "t",
                        "scope_ref": "public",
                        "label": f"测试设备{i}",
                        "description": "负责核心供电调度与负载均衡控制" if i == 0 else "常规辅助组件",
                        "properties": {},
                        "provenance": {"key_columns": ["code"]},
                    }
                ],
            }
            for i in range(560)
        ],
        "edges": [
            {
                "id": "e_multi",
                "type": "connects",
                "source": "n0",
                "target": "n1",
                "properties": {},
                "supports": [
                    {
                        "provenance": {"source": {"source_id": "s1", "schema": "pub", "table": "t1"}},
                        "row_count": 10,
                        "scope_ref": "public",
                    },
                    {
                        "provenance": {"source": {"source_id": "s1", "schema": "pub", "table": "t3"}},
                        "row_count": 1,
                        "scope_ref": "internal",
                    },
                ],
            },
            {
                "id": "e_other",
                "type": "connects",
                "source": "n0",
                "target": "n2",
                "properties": {},
                "supports": [
                    {
                        "provenance": {"source": {"source_id": "s1", "schema": "pub", "table": "t2"}},
                        "row_count": 5,
                        "scope_ref": "public",
                    },
                ],
            },
        ],
    }
    ret_dir = tmp_path / "retrieval"
    sync_graph_to_retrieval(graph, ret_dir, generation="g1")
    retriever = SubgraphRetriever(ret_dir)
    idx = retriever.index
    assert idx.has_type_definitions is True

    pub_cohorts = retriever.authorized_cohorts(["public"], None)
    all_cohorts = retriever.authorized_cohorts(["public", "internal"], None)

    hits = idx.search_lexical("供电调度", scopes=pub_cohorts, field="description", limit=5)
    assert any(h["node_id"] == "n0" for h in hits)

    all_ids = [f"n{i}" for i in range(560)]
    loaded = idx.load_authorized_nodes(all_ids, scopes=pub_cohorts)
    assert len(loaded) == 560

    between = idx.edges_between({"n0", "n1", "n2"}, scopes=all_cohorts)
    multi = [e for e in between if e["id"] == "e_multi"]
    assert len(multi) == 1
    assert set(multi[0]["source_tables"]) == {"s1.pub.t1", "s1.pub.t3"}

    idx.replace_index(nodes=[], scope_views=[], terms=[], edges=[], type_definitions=[])
    assert idx.has_type_definitions is False


def test_semantic_subgraph_no_context_leak_and_en_kind_strip_and_single_table_sufficient_with_constraints():
    from auto_data_graph.retrieval.locales.base import get_language_pack

    fake_retriever = SimpleNamespace(
        cohort_contexts={
            "c_north": {
                "status": "scoped",
                "dimensions": {"region": "North"},
                "value_types": {"region": "text"},
            }
        },
    )
    res = _cohorts_compatible_with_contexts(
        fake_retriever,
        ["c_north"],
        [{"status": "scoped", "dimensions": {"region": "South"}, "value_types": {"region": "text"}}],
    )
    assert res == []

    en_pack = get_language_pack(("en",))
    stripped, _modifiers, drill_hints = _extract_drill_targets_and_strip_modifiers(
        "all factory of Alpha",
        ["Alpha"],
        {"factory": {"Factory"}},
        lang_pack=en_pack,
    )
    assert any("Factory" in kinds for kinds in drill_hints.values())
    assert "alpha" in stripped.lower()

    node_for_table = {
        "id": "n1",
        "kind": "Factory",
        "display_name": "F1",
        "identity": {"id": "1"},
        "matched_slots": ["F1"],
        "observations": [
            {
                "provenance": {
                    "source": {"source_id": "s1", "schema": "pub", "table": "f"},
                    "key_columns": ["id"],
                }
            }
        ],
    }
    tables_ok = _build_related_tables(
        nodes=[node_for_table],
        edges=[],
        total_connected_slots=1,
        total_query_slots=1,
        has_unapplied_constraints=False,
    )
    assert tables_ok and tables_ok[0]["single_table_sufficient"] is True
    tables_constrained = _build_related_tables(
        nodes=[node_for_table],
        edges=[],
        total_connected_slots=1,
        total_query_slots=1,
        has_unapplied_constraints=True,
    )
    assert tables_constrained and tables_constrained[0]["single_table_sufficient"] is False


def test_semantic_subgraph_excludes_negated_entities_and_bridges_via_hub(tmp_path: Path):
    def sup(label: str):
        return [{"source_id": "s", "schema": "p", "table": "t", "scope_ref": "public", "label": label, "properties": {}}]

    edge_sup = [{"source_id": "s", "schema": "p", "table": "t", "scope_ref": "public"}]
    graph = {
        "support_visibility_version": 1,
        "definitions": {
            "entities": [
                {"type": "Org", "description": "组织", "key_names": ["code"]},
                {"type": "Product", "description": "产品", "key_names": ["code"]},
                {"type": "Hub", "description": "调度平台", "key_names": ["code"]},
                {"type": "Leaf", "description": "末梢", "key_names": ["code"]},
            ],
            "relations": [
                {"type": "uses", "description": "使用"},
                {"type": "tracks", "description": "跟踪"},
                {"type": "contains", "description": "包含"},
                {"type": "owns", "description": "归属"},
            ],
        },
        "nodes": [
            {"id": "A", "type": "Org", "identity": {"code": "A"}, "supports": sup("华东中心")},
            {"id": "B", "type": "Product", "identity": {"code": "B"}, "supports": sup("储能电池")},
            {"id": "H", "type": "Hub", "identity": {"code": "H"}, "supports": sup("总调度平台")},
            {"id": "X", "type": "Org", "identity": {"code": "X"}, "supports": sup("测试分部")},
        ]
        + [
            {"id": f"L{i}", "type": "Leaf", "identity": {"code": f"L{i}"}, "supports": sup(f"末梢{i}")}
            for i in range(40)
        ],
        "edges": [
            {"id": "e_ah", "type": "uses", "source": "A", "target": "H", "properties": {}, "supports": edge_sup},
            {"id": "e_hb", "type": "tracks", "source": "H", "target": "B", "properties": {}, "supports": edge_sup},
            {"id": "e_ax", "type": "contains", "source": "A", "target": "X", "properties": {}, "supports": edge_sup},
        ]
        + [
            {"id": f"e_hl{i}", "type": "owns", "source": "H", "target": f"L{i}", "properties": {}, "supports": edge_sup}
            for i in range(40)
        ],
    }
    ret_dir = tmp_path / "hub_ret"
    sync_graph_to_retrieval(graph, ret_dir, generation="g1")

    def fake_extractor(query: str):
        return {
            "mentions": ["华东中心", "储能电池"],
            "exclusions": ["测试分部"],
            "constraints": [],
            "background": [],
        }

    retriever = SubgraphRetriever(ret_dir, mention_extractor=fake_extractor)
    out = retrieve_semantic_subgraph(
        retriever,
        query="华东中心 储能电池 不含测试分部",
        scopes=["public"],
        method="keyword",
        max_depth=2,
        hub_degree_limit=20,
    )
    assert out["subgraphs"]
    sg = out["subgraphs"][0]
    entity_ids = {e["id"] for e in sg["entities"]}
    assert {"A", "B", "H"} <= entity_ids
    assert "X" not in entity_ids


def test_agent_context_flags_truncation_and_supports_custom_budgets_and_missing_typedef_fields():
    answer = {
        "query": "q",
        "scopes": ["public"],
        "subgraphs": [{"rank": i, "label": f"S{i}", "connectivity": "full"} for i in range(7)],
        "related_tables": [{"table": f"t{i}"} for i in range(20)],
        "type_definitions": [{"category": "entities", "type": "Thing"}],
        "nodes": [],
        "edges": [],
        "truncated": False,
        "truncation_reasons": [],
    }
    ctx = agent_context(answer, section_budgets={"nodes": 2000})
    assert ctx["truncated"] is True
    assert ctx["evidence_truncated"] is True
    assert len(ctx["subgraphs"]) == 5
    assert len(ctx["related_tables"]) == 16
    assert ctx["type_definitions"][0]["type"] == "Thing"


def test_intent_resolve_scope_ignores_generic_chinese_modifiers():
    class FakeRetriever:
        cohort_contexts = {"c1": {"status": "scoped", "dimensions": {"project": "Alpha"}}}

        def authorized_cohorts(self, scopes, selection):
            return ["c1"]

        def search_nodes(self, *args, **kwargs):
            return []

    _sel, _text, unresolved = _resolve_scope(
        FakeRetriever(),
        ["public"],
        None,
        ["查看这个项目的历史版本统计"],
        [],
    )
    assert unresolved == []

    # An actual unknown project name must still be flagged as unresolved
    _sel2, _text2, unresolved2 = _resolve_scope(
        FakeRetriever(),
        ["public"],
        None,
        ["查看Beta项目的统计"],
        [],
    )
    assert unresolved2 != []


def test_vector_local_float64_norm_rejects_non_finite(tmp_path: Path):
    vi = LocalNumpyVectorStore(tmp_path / "vec")
    items = [{"node_id": "n1", "kind": "Device", "scope_ref": "public", "field": "name", "card_text": "Device 1"}]
    with pytest.raises(ValueError, match="vector_non_finite"):
        vi.replace_all(items, np.array([[1.0, np.nan]], dtype=np.float32))

    vi.replace_all(items, np.array([[1e20, 1e20]], dtype=np.float32))
    hits = vi.search_batch(np.array([[1e20, 1e20]], dtype=np.float32), scopes=["public"], field="name", top_k=1)
    assert hits and hits[0] and hits[0][0]["node_id"] == "n1" and hits[0][0]["score"] > 0.99


def test_markdown_parser_inline_backticks_and_ancestor_ordering(tmp_path: Path):
    md = tmp_path / "doc.md"
    md.write_text(
        "# Top\n"
        "Inline ```code``` should not start a multiline fence.\n"
        "## ChildA\n"
        "Detail A\n"
        "## ChildB\n"
        "### GrandB\n"
        "Detail B\n",
        encoding="utf-8",
    )
    doc = load_document(md)
    headings = [s.heading for s in doc.sections]
    assert headings == ["Top", "ChildA", "ChildB", "GrandB"]
    grand = next(s for s in doc.sections if s.heading == "GrandB")
    assert grand.heading_path == ["Top", "ChildB", "GrandB"]


# ---------------------------------------------------------------------------
# Stage 4a: Web Backend & Worker
# ---------------------------------------------------------------------------


def test_web_allowed_origins_env_applied_to_request_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AUTO_DATA_GRAPH_ALLOWED_ORIGINS", "https://trusted.example.com")
    app = create_app(tmp_path)
    client = TestClient(app)
    ok = client.post(
        "/api/projects",
        json={"project_id": "p_origin", "name": "Origin"},
        headers={"Origin": "https://trusted.example.com"},
    )
    assert ok.status_code == 201
    denied = client.post(
        "/api/projects",
        json={"project_id": "p_bad", "name": "Bad"},
        headers={"Origin": "https://evil.example.com"},
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "origin_forbidden"


def test_web_retrieval_jobs_cancel_stops_inflight_sync(tmp_path: Path):
    ws = Workspace(tmp_path)
    ws.create("Proj 1", "proj1")
    jobs = RetrievalJobs(ws)
    started = threading.Event()
    cancelled_seen = threading.Event()

    def fake_work(cancel_event):
        started.set()
        for _ in range(200):
            if cancel_event.is_set():
                cancelled_seen.set()
                raise AutoDataGraphError("retrieval_job_cancelled", "cancelled")
            time.sleep(0.01)
        return {"status": "done"}

    jobs.start("proj1", 1, fake_work)
    assert started.wait(timeout=2.0)
    resp = jobs.cancel("proj1")
    assert resp["cancel_requested"] is True
    assert cancelled_seen.wait(timeout=2.0)
    deadline = time.time() + 2.0
    while time.time() < deadline:
        st = jobs.status("proj1")
        if st and st.get("status") == "cancelled":
            break
        time.sleep(0.02)
    st = jobs.status("proj1")
    assert st is not None and st["status"] == "cancelled"
    assert st["error_code"] == "retrieval_job_cancelled"
    jobs.shutdown()


def test_web_retrieval_and_structure_enforce_revoked_inherited_grant(tmp_path: Path):
    ws = Workspace(tmp_path / "ws")
    ws.create("Base", "base_p")
    ws.create("Child", "child_p")

    def _publish(cfg, label):
        root = Path(cfg.output_dir) / "construction"
        policy = register_access_context(root, cfg)
        val = make_storage_graph(cfg, label, label)
        write_sharded_graph(root, val, context_fingerprint=label, result_policy_id=policy)
        return snapshot_id(read_internal_yaml(root / "manifest.yaml")["current_graph"], root=root)

    _publish(ws.result_config("base_p"), "base")
    child_cfg = ws.get_config("child_p")
    child_cfg["inherited_graphs"] = [{"inherit_id": "base", "source_project_id": "base_p", "allowed_scopes": ["public"]}]
    ws.save_config("child_p", child_cfg)
    resolved_child = ws.result_config("child_p")
    freeze_inherited_graphs(resolved_child, Path(resolved_child.output_dir) / "construction", workspace=ws)
    _publish(resolved_child, "child")

    revoked_base = ws.get_config("base_p")
    revoked_base["scopes"] = ["restricted"]
    ws.save_config("base_p", revoked_base)

    with TestClient(create_app(ws.root, frontend_dir=tmp_path / "absent")) as client:
        for method, url in [
            ("GET", "/api/projects/child_p/graph/structure"),
            ("GET", "/api/projects/child_p/retrieval/status"),
            ("POST", "/api/projects/child_p/retrieval/jobs"),
            ("POST", "/api/projects/child_p/retrieval/sync"),
        ]:
            resp = client.request(method, url)
            assert resp.status_code in {400, 403}, f"{method} {url} -> {resp.status_code}: {resp.text}"
            assert resp.json()["error"]["code"] == "inherited_graph_scope_not_authorized"


def test_web_retrieval_jobs_cancel_endpoint_and_force_kill_helper(tmp_path: Path):
    app = create_app(tmp_path)
    client = TestClient(app)
    assert client.post("/api/projects", json={"project_id": "p_can", "name": "Cancel"}).status_code == 201
    resp = client.post("/api/projects/p_can/retrieval/jobs/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "idle"

    killed = []

    class DummyProc:
        pid = -999999

        def kill(self):
            killed.append(True)

    _force_kill_process(DummyProc())
    assert killed == [True]


def test_web_clear_project_graph_views_only_evicts_target_project(tmp_path: Path):
    clear_graph_views()
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    builds = {"a": 0, "b": 0}

    def build_a():
        builds["a"] += 1
        return ({"nodes": [{"id": "a1"}], "edges": []}, "gen_a")

    def build_b():
        builds["b"] += 1
        return ({"nodes": [{"id": "b1"}], "edges": []}, "gen_b")

    key_a = {"version": "v1", "kind": "business", "path": "a", "access": "pub", "scopes": ["public"]}
    key_b = {"version": "v1", "kind": "business", "path": "b", "access": "pub", "scopes": ["public"]}
    load_graph_view(proj_a, key_a, build_a)
    load_graph_view(proj_b, key_b, build_b)
    assert builds == {"a": 1, "b": 1}

    clear_project_graph_views(proj_a)
    load_graph_view(proj_a, key_a, build_a)
    load_graph_view(proj_b, key_b, build_b)
    assert builds == {"a": 2, "b": 1}
    clear_graph_views()


def test_parse_table_list_excel_handles_sparse_rows():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["schema", "table_name"])
    ws.append(["public", "orders"])
    ws.append(["public"])
    ws.append([])
    buf = io.BytesIO()
    wb.save(buf)
    tables = parse_table_list_excel(buf.getvalue())
    assert tables == ["public.orders"]
