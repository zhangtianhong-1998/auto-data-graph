"""Exercise metadata outputs and catalog safety checks."""
import pytest

from auto_data_graph.catalog import declared_catalog, semantic_catalog, write_catalog
from auto_data_graph.contracts import ColumnSpec, TableSpec, ExtractionGoal, ForeignKeySpec
from auto_data_graph.metadata import MetadataGraph, publish_metadata
from auto_data_graph.sources import MemorySource


def table(name, source="s", columns=("key", "label", "amount")):
    return TableSpec(source_id=source, name=name,
                     columns=[ColumnSpec(name=c, comment=c) for c in columns])


def test_composite_constraints_keep_order_and_group():
    parent = table("parent", columns=("tenant", "code", "label"))
    parent.unique_keys = [["tenant", "code"]]
    child = table("child", columns=("namespace", "ref"))
    child.foreign_keys = [ForeignKeySpec(name="two_part_fk", columns=["namespace", "ref"],
        target_schema="public", target_table="parent", target_columns=["tenant", "code"])]
    with MemorySource([parent, child], {"public.parent": [], "public.child": []}) as source:
        graph_builder = MetadataGraph()
        publish_metadata(graph_builder, source)
        graph = graph_builder.view({"public"})
        constraint = next(n for n in graph["nodes"] if n["kind"] == "Constraint" and n["label"] == "two_part_fk")
        local = [e for e in graph["edges"] if e["source"] == constraint["id"] and e["relation"] == "constraint_column"]
        remote = [e for e in graph["edges"] if e["source"] == constraint["id"] and e["relation"] == "constraint_target"]
        assert {e["qualifiers"]["column_position"] for e in local} == {1, 2}
        assert {e["qualifiers"]["column_position"] for e in remote} == {1, 2}
        assert len([n for n in graph["nodes"] if n["kind"] == "Constraint"]) == 2


def test_catalog_rejects_tampered_revision_before_write(tmp_path):
    with MemorySource([table("a")], {"public.a": []}) as source:
        declaration = declared_catalog([source])
        interpretation = semantic_catalog(declaration, ExtractionGoal())
    bad = declaration.model_copy(update={"revision": "../../outside"})
    with pytest.raises(ValueError):
        write_catalog(tmp_path, bad, interpretation)
    assert not list(tmp_path.iterdir())
