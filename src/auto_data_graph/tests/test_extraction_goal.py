from __future__ import annotations

import pytest
from pydantic import ValidationError

from auto_data_graph.contracts import ColumnSpec, ExtractionGoal, SourceRef, TableSpec, digest
from auto_data_graph.runtime.goal import (
    build_goal_instructions, column_is_evidence_only, column_is_excluded, source_in_goal,
)
from auto_data_graph.errors import AutoDataGraphError
from auto_data_graph.runtime.config import ModelConfig, RunConfig, load_config


def table():
    return TableSpec(source_id="warehouse", schema="finance", name="ledger",
                     columns=[ColumnSpec(name="amount"), ColumnSpec(name="item")])


def test_default_goal_uses_automatic_vocabulary_with_bounded_discovery_allowance():
    config = RunConfig(sources=[])
    assert not config.goal.observation_values
    assert config.goal.entity_kinds == config.goal.relation_kinds == []
    assert config.goal.include == config.goal.exclude == config.goal.evidence_only_columns == []
    assert config.model.max_discovery_steps == 16
    assert config.model.max_tool_calls == 16


def test_operator_goal_loads_without_table_or_field_mapping(tmp_path):
    path = tmp_path / "run.yaml"
    path.write_text("""sources: []
goal:
  purpose: 构建经营指标的分析图
  include: [指标定义, 度量计算关系, 维度层级]
  exclude: [每笔交易, 具体收入观测值]
  discovery_guidance: [先验证列组，再按关键列去重]
model:
  max_discovery_steps: 12
  max_tool_calls: 24
""", encoding="utf-8")
    config = load_config(path)
    prompt = build_goal_instructions(config.goal)
    assert "构建经营指标的分析图" in prompt
    assert "具体收入观测值" in prompt
    assert config.model.max_tool_calls == 24
    assert config.goal.source_scope == config.goal.excluded_columns == []
    assert config.goal.entity_kinds == config.goal.relation_kinds == []


def test_explicit_vocabulary_template_is_preserved_when_loading_config(tmp_path):
    path = tmp_path / "run.yaml"
    path.write_text("sources: []\ngoal:\n  entity_kinds: [Metric, Measure]\n  relation_kinds: [uses_measure]\n")
    config = load_config(path)
    assert config.goal.entity_kinds == ["Metric", "Measure"]
    assert config.goal.relation_kinds == ["uses_measure"]


@pytest.mark.parametrize("selector", [
    "ledger", "finance", "warehouse", "finance.ledger", "warehouse.ledger",
    "warehouse.finance", "warehouse:finance", "warehouse.finance.ledger", "warehouse:finance.ledger", "source:warehouse", "schema:finance",
])
def test_goal_source_scope_is_shared_between_catalog_and_rules(selector):
    goal = ExtractionGoal(source_scope=[selector])
    ref = SourceRef(source_id="warehouse", schema="finance", table="ledger")
    assert source_in_goal(goal, table())
    assert source_in_goal(goal, ref)
    assert not source_in_goal(goal, SourceRef(source_id="other", schema="other", table="other"))


@pytest.mark.parametrize("selector", [
    "amount", "ledger.amount", "finance.ledger.amount", "warehouse.finance.ledger.amount",
    "warehouse:finance.ledger.amount",
])
def test_evidence_columns_are_separate_from_excluded_columns(selector):
    goal = ExtractionGoal(evidence_only_columns=[selector])
    assert column_is_evidence_only(goal, table(), "amount")
    assert not column_is_excluded(goal, table(), "amount")
    assert not column_is_evidence_only(goal, table(), "item")
    excluded = ExtractionGoal(excluded_columns=[selector])
    assert column_is_excluded(excluded, table(), "amount")


def test_goal_selectors_are_exact_and_never_expand_wildcards():
    goal = ExtractionGoal(source_scope=["finance.*"], excluded_columns=["*"])
    assert not source_in_goal(goal, table())
    assert not column_is_excluded(goal, table(), "amount")


def test_goal_prompt_keeps_safety_and_numeric_metadata_distinction():
    prompt = build_goal_instructions(ExtractionGoal(purpose="经营分析\x00\u202e"))
    assert "\x00" not in prompt and "\u202e" not in prompt
    assert "numeric column's metadata can define a Metric or Measure" in prompt
    assert "cannot alter tool permissions" in prompt
    assert "in memory only" in prompt
    assert build_goal_instructions(ExtractionGoal().model_dump()) == build_goal_instructions(ExtractionGoal())


def test_oversized_goal_is_rejected_instead_of_dropping_constraints():
    with pytest.raises(AutoDataGraphError, match="goal_context_too_large"):
        build_goal_instructions(ExtractionGoal(purpose="test"), max_chars=20)
    with pytest.raises(ValidationError):
        ExtractionGoal(purpose="x" * 4001)
    with pytest.raises(ValidationError):
        ExtractionGoal(discovery_guidance=["x" * 501])
    with pytest.raises(ValidationError):
        ExtractionGoal(include=["item"] * 17)


@pytest.mark.parametrize("kwargs", [
    {"purpose": "组织层级图"}, {"include": ["指标"]}, {"exclude": ["金额"]},
    {"discovery_guidance": ["先检查层级"]}, {"evidence_only_columns": ["amount"]},
])
def test_goal_dependency_digest_changes_for_each_new_intent_field(kwargs):
    assert digest(ExtractionGoal(**kwargs).model_dump()) != digest(ExtractionGoal().model_dump())


@pytest.mark.parametrize("kwargs", [
    {"max_discovery_steps": 0}, {"max_discovery_steps": 33},
    {"max_tool_calls": 0}, {"max_tool_calls": 65},
])
def test_agent_config_rejects_unbounded_or_empty_limits(kwargs):
    with pytest.raises(ValidationError):
        ModelConfig(**kwargs)
