"""Bounded Ontology-Level Merge Agent (Step M2 of ``ontology_merge``).

Consumes the compact M1 cross-branch evidence matrix + automated P01–P08 pitfalls
report, optionally asks the configured LLM to synthesize a structured
``OntologyMergePlan`` (concept unification, key prefix cleaning, new cross-branch
relations, and pitfall resolutions), verifies proposed cross-branch links against
authorized read-only data via ``check_cross_source_reference``, and gracefully
falls back to the deterministic baseline whenever LLM is unavailable.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from auto_data_graph.contracts import canonical
from auto_data_graph.cross_source import check_cross_source_reference
from auto_data_graph.errors import AutoDataGraphError, BudgetExceeded
from auto_data_graph.runtime.budget import BudgetAllocator, Cost
from auto_data_graph.runtime.model_endpoint import output_token_field
from auto_data_graph.sources.base import TableSpec

from .compiler import strip_definition_variant
from .merge_engine import (
    ConceptMergeDecision,
    ConceptRef,
    CrossBranchRelationDecision,
    KeyNormalizationBinding,
    OntologyMergePlan,
    PitfallResolutionDecision,
    analyze_branch_evidence_matrix,
    apply_ontology_merge_plan,
    build_deterministic_merge_plan,
)
from .models import OntologySpec

_SYSTEM_PROMPT = """你是企业级数据本体架构师，负责将多个并行抽取分支产出的局部候选本体（附带实证证据包与自动体检报告）融合为一份唯一、干净、中文命名规范的统一本体。

请仔细阅读输入中的：
1. branches: 每个分支发现的候选概念、中文名、属性、关系与物理表映射；
2. shared_tables & exact_table_key_collisions: 多个分支共享的桥接表（如公共 Excel/字典表）及同表同主键冲突；
3. concept_merge_candidates: 跨分支概念的原始键值重合度、去前缀后重合度、英文拼写编辑距离与中文别名重叠；
4. cross_branch_link_candidates: 分支未闭合外键列与另一分支概念主键的哈希交集线索；
5. pitfalls: 自动体检发现的 P01–P08 结构坏味道。

你的输出必须是严格符合 OntologyMergePlan JSON Schema 的对象，完成以下 4 项治理决策：
1. concept_merges: 将语义等价、同表同键、拼写差异（如 ropoffice vs repoffice）或同义分裂（如 report_item vs metric）的概念合并为唯一规范概念，统一简洁的英文 lower_snake_case 名称与简洁中文 display_name（≤16字），彻底消除 __def_* 变体。
2. key_normalizations: 当两张表表示同一概念但 raw_overlap_containment 接近 0 而 stripped_overlap_containment 显著更高时，绑定安全声明式 key_normalizers（仅限 trim / upper / lower / casefold / nfkc / strip_leading_zeros / strip_prefix:<前缀> / strip_suffix:<后缀> / regex_extract:<正则>）。
3. cross_branch_relations: 仅对证据充分（高键重合度或共享桥接表实证）的跨分支实体对新建跨分支关系与映射（不同表之间使用 target_lookup）。禁止凭空臆造无数据支撑的关系。
4. pitfall_resolutions: 处置自动体检发现的坏味道——如删除双重拆分的冗余分段层级边（drop_relation）、修正矛盾的关系约束（fix_relation_constraints），以及将目标未要求逐行图谱化的超高基数原始明细表概念切换为虚拟概念（set_virtual，保留本体与 SQL Schema 供下游 SQL 查询）。"""


class _MergeBudget(BudgetAllocator):
    def __init__(self, seconds: float, check_cancelled: Callable[[], None] | None):
        super().__init__(Cost(seconds=max(1.0, seconds)))
        self._check_cancelled = check_cancelled

    def check_deadline(self) -> None:
        if self._check_cancelled:
            self._check_cancelled()
        super().check_deadline()

    def remaining_seconds(self) -> float:
        if self._check_cancelled:
            self._check_cancelled()
        return super().remaining_seconds()


class _SingleCallCounter(httpx.BaseTransport):
    """Count dispatched LLM requests while enforcing merge call & deadline budgets."""

    def __init__(self, budget: BudgetAllocator, on_call: Callable[[], None] | None, *, max_calls: int = 2):
        self.transport: httpx.HTTPTransport | None = None
        self.budget = budget
        self.on_call = on_call
        self.max_calls = max_calls
        self.calls = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.budget.check_deadline()
        if self.calls >= self.max_calls:
            raise BudgetExceeded('model_call_budget_exhausted')
        if self.transport is None:
            self.transport = httpx.HTTPTransport()
        self.calls += 1
        if self.on_call:
            self.on_call()
        return self.transport.handle_request(request)

    def close(self) -> None:
        if self.transport is not None:
            self.transport.close()
            self.transport = None


def _compact_briefing(
    branches: list[tuple[str, OntologySpec, dict[str, Any]]],
    matrix: dict[str, Any],
    *,
    goal_purpose: str = '',
) -> dict[str, Any]:
    """Serialize a token-bounded structural + empirical briefing for the Merge Agent."""
    branch_summaries = []
    for bid, spec, dossier in branches:
        branch_summaries.append({
            'branch_id': bid,
            'tables_covered': dossier.get('tables_covered') or [],
            'concepts': [
                {
                    'name': c.name,
                    'display_name': c.display_name,
                    'key_names': c.key_names,
                    'surface_names': c.surface_names[:8],
                    'description': c.description[:240],
                    'materialization_mode': c.materialization_mode,
                    'mappings': [
                        {
                            'source_id': m.source_id,
                            'schema': m.schema_name,
                            'table': m.table,
                            'target_kind': m.target_kind,
                            'key_columns': m.key_columns,
                            'label_column': m.label_column,
                            'key_normalizers': m.key_normalizers,
                        }
                        for m in spec.mappings
                        if m.target_kind in {'entity', 'metadata_column'} and m.target_id == c.name
                    ][:8],
                }
                for c in spec.concepts[:64]
            ],
            'relations': [
                {
                    'name': r.name,
                    'display_name': r.display_name,
                    'source_concept': r.source_concept,
                    'target_concept': r.target_concept,
                    'relation_role': r.relation_role,
                    'hierarchy_orientation': r.hierarchy_orientation,
                    'acyclic': r.acyclic,
                }
                for r in spec.relations[:64]
            ],
        })
    return {
        'goal_purpose': goal_purpose[:1200],
        'branches': branch_summaries,
        'shared_tables': matrix.get('shared_tables') or [],
        'exact_table_key_collisions': matrix.get('exact_table_key_collisions') or [],
        'concept_merge_candidates': (matrix.get('concept_merge_candidates') or [])[:48],
        'cross_branch_link_candidates': (matrix.get('cross_branch_link_candidates') or [])[:32],
        'pitfalls': (matrix.get('pitfalls') or {}).get('pitfalls') or [],
    }


def _extract_json_content(reply: dict[str, Any]) -> dict[str, Any]:
    choices = reply.get('choices') or []
    if not choices:
        raise AutoDataGraphError('invalid_merge_plan')
    msg = choices[0].get('message') or {}
    text = msg.get('content')
    if isinstance(text, list):
        text = ''.join(part.get('text', '') for part in text if isinstance(part, dict))
    if not isinstance(text, str) or not text.strip():
        raise AutoDataGraphError('invalid_merge_plan')
    cleaned = text.strip()
    if cleaned.startswith('```'):
        lines = cleaned.splitlines()
        cleaned = '\n'.join(lines[1:-1] if lines and lines[-1].strip().startswith('```') else lines[1:]).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise AutoDataGraphError('invalid_merge_plan')
    return parsed


def _compose_with_deterministic_baseline(
    agent_plan: OntologyMergePlan,
    baseline: OntologyMergePlan,
) -> OntologyMergePlan:
    """Guarantee deterministic exact-collision merges & P08 fixes are never dropped by LLM output."""
    covered_refs: set[tuple[str, str]] = {
        (ref.branch_id, ref.concept_name)
        for dec in agent_plan.concept_merges
        for ref in dec.members
    }
    used_names: set[str] = {strip_definition_variant(dec.canonical_name) for dec in agent_plan.concept_merges}
    merged_concepts: list[ConceptMergeDecision] = list(agent_plan.concept_merges)

    for bdec in baseline.concept_merges:
        unassigned = [ref for ref in bdec.members if (ref.branch_id, ref.concept_name) not in covered_refs]
        if len(unassigned) >= 2:
            cname = bdec.canonical_name
            if cname in used_names:
                i = 2
                while f'{cname}_{i}' in used_names:
                    i += 1
                cname = f'{cname}_{i}'
            used_names.add(cname)
            merged_concepts.append(bdec.model_copy(update={'canonical_name': cname, 'members': unassigned}))
            for ref in unassigned:
                covered_refs.add((ref.branch_id, ref.concept_name))

    seen_norms = {
        (strip_definition_variant(n.concept_name), n.source_id, n.schema_name, n.table)
        for n in agent_plan.key_normalizations
    }
    norms = list(agent_plan.key_normalizations)
    for bnorm in baseline.key_normalizations:
        nk = (strip_definition_variant(bnorm.concept_name), bnorm.source_id, bnorm.schema_name, bnorm.table)
        if nk not in seen_norms:
            norms.append(bnorm)
            seen_norms.add(nk)

    seen_res = {(r.code, r.action, tuple(r.targets)) for r in agent_plan.pitfall_resolutions}
    resolutions = list(agent_plan.pitfall_resolutions)
    for bres in baseline.pitfall_resolutions:
        rk = (bres.code, bres.action, tuple(bres.targets))
        if rk not in seen_res:
            resolutions.append(bres)
            seen_res.add(rk)

    return OntologyMergePlan(
        concept_merges=merged_concepts,
        key_normalizations=norms,
        cross_branch_relations=list(agent_plan.cross_branch_relations),
        pitfall_resolutions=resolutions,
        rationale=agent_plan.rationale or baseline.rationale,
    )


def verify_cross_branch_relations(
    plan: OntologyMergePlan,
    *,
    adapters: dict[str, Any] | None = None,
    tables: list[TableSpec] | None = None,
    min_overlap_rate: float = 0.05,
) -> tuple[OntologyMergePlan, list[dict[str, Any]]]:
    """Empirically verify proposed cross-branch relations against authorized data (Fail-Closed)."""
    if not plan.cross_branch_relations or not adapters or not tables:
        return plan, []

    table_map: dict[tuple[str, str, str], TableSpec] = {
        (t.source_id, t.schema_name, t.name): t for t in tables
    }
    verified: list[CrossBranchRelationDecision] = []
    rejected: list[dict[str, Any]] = []

    for cbr in plan.cross_branch_relations:
        rm = cbr.mapping
        src_tkey = (rm.source_id, rm.schema_name, rm.table)
        src_tspec = table_map.get(src_tkey)
        src_adapter = adapters.get(rm.source_id)
        if src_tspec is None or src_adapter is None:
            rejected.append({'relation': cbr.name, 'reason': 'unauthorized_source_table'})
            continue

        # Cross-table lookup verification when target_lookup or source_lookup is declared
        lookup = rm.target_lookup or rm.source_lookup
        if lookup is not None and lookup.source_id != '__base_graph__':
            tgt_tkey = (lookup.source_id, lookup.schema_name, lookup.table)
            tgt_tspec = table_map.get(tgt_tkey)
            tgt_adapter = adapters.get(lookup.source_id)
            if tgt_tspec is None or tgt_adapter is None:
                rejected.append({'relation': cbr.name, 'reason': 'unauthorized_target_lookup_table'})
                continue
            if getattr(src_tspec, 'fact_data_allowed', True) and getattr(tgt_tspec, 'fact_data_allowed', True):
                src_cols = list(rm.target_key_columns if rm.target_lookup is not None else rm.source_key_columns)
                tgt_cols = list(lookup.match_columns)
                try:
                    check = check_cross_source_reference(
                        src_adapter, src_tspec, src_cols,
                        tgt_adapter, tgt_tspec, tgt_cols,
                        source_normalizers=rm.key_normalizers or None,
                        target_normalizers=lookup.key_normalizers or None,
                    )
                except Exception:
                    rejected.append({'relation': cbr.name, 'reason': 'reference_check_failed'})
                    continue
                if not check.get('complete'):
                    rejected.append({'relation': cbr.name, 'reason': 'reference_check_incomplete'})
                    continue
                non_null = max(0, int(check.get('source_ref_tuples') or 0) - int(check.get('null_refs') or 0))
                matched = int(check.get('unique_matches') or 0) + int(check.get('ambiguous') or 0)
                rate = (matched / non_null) if non_null > 0 else 0.0
                if matched <= 0 or rate < min_overlap_rate:
                    rejected.append({
                        'relation': cbr.name,
                        'reason': 'insufficient_empirical_overlap',
                        'overlap_rate': round(rate, 4),
                    })
                    continue
                verified.append(cbr.model_copy(update={'evidence_overlap_rate': round(rate, 4)}))
                continue

        # Same-table relation: verify referenced columns exist on authorized table
        col_names = {c.name for c in src_tspec.columns}
        needed = set(rm.source_key_columns) | set(rm.target_key_columns)
        if not needed <= col_names:
            rejected.append({'relation': cbr.name, 'reason': 'unauthorized_relation_column'})
            continue
        verified.append(cbr)

    return plan.model_copy(update={'cross_branch_relations': verified}), rejected


def run_ontology_merge(
    branches: list[tuple[str, OntologySpec, dict[str, Any]]],
    *,
    config=None,
    name: str = 'UnifiedOntology',
    purpose: str = '',
    adapters: dict[str, Any] | None = None,
    tables: list[TableSpec] | None = None,
    api_key: str | None = None,
    check_cancelled: Callable[[], None] | None = None,
    on_model_call: Callable[[], None] | None = None,
    max_calls: int | None = None,
    remaining_seconds: float | None = None,
    high_cardinality_threshold: int = 2000,
) -> tuple[OntologySpec, dict[str, Any]]:
    """Execute full M1 + M2 + M3 ontology_merge pipeline over parallel branch candidates."""
    if check_cancelled:
        check_cancelled()

    matrix = analyze_branch_evidence_matrix(
        branches, high_cardinality_threshold=high_cardinality_threshold
    )
    baseline_plan = build_deterministic_merge_plan(branches, matrix)

    audit: dict[str, Any] = {
        'mode': 'ontology_merge',
        'status': 'deterministic',
        'reason': None,
        'model_calls': 0,
        'token_usage': {},
        'matrix_summary': {
            'branch_count': matrix['branch_count'],
            'shared_tables': len(matrix['shared_tables']),
            'exact_table_key_collisions': len(matrix['exact_table_key_collisions']),
            'concept_merge_candidates': len(matrix['concept_merge_candidates']),
            'cross_branch_link_candidates': len(matrix['cross_branch_link_candidates']),
            'pre_merge_pitfalls': (matrix.get('pitfalls') or {}).get('summary') or {},
        },
        'rejected_cross_branch_relations': [],
    }

    chosen_plan = baseline_plan
    model = getattr(config, 'resolved_model', None) if config is not None else None
    has_non_trivial_work = bool(
        matrix['concept_merge_candidates']
        or matrix['cross_branch_link_candidates']
        or (matrix.get('pitfalls') or {}).get('pitfalls')
    )

    if model is not None and has_non_trivial_work:
        mode = getattr(model, 'mode', 'disabled')
        base_url = getattr(model, 'base_url', '')
        model_name = getattr(model, 'model', '')
        call_limits = [v for v in (getattr(model, 'max_calls', None), max_calls) if v is not None]
        call_limit = min(call_limits) if call_limits else 2
        if mode in {'in_environment', 'approved_external'} and base_url and model_name and call_limit > 0:
            url = urlsplit(base_url)
            insecure = (
                url.scheme == 'http'
                and url.hostname not in {'localhost', '127.0.0.1', '::1'}
                and not getattr(model, 'allow_insecure_http', False)
            )
            key = api_key if api_key is not None else (
                model.api_key.get_secret_value() if getattr(model, 'api_key', None) else os.getenv(getattr(model, 'api_key_env', ''))
            )
            if insecure:
                audit['reason'] = 'insecure_model_endpoint'
            elif not key:
                audit['reason'] = 'model_credentials_unavailable'
            else:
                from auto_data_graph.runtime.llm_transport import (
                    reported_token_usage,
                    request_completion,
                    response_format_for,
                )
                seconds = (
                    getattr(config, 'max_run_seconds', 300.0)
                    if remaining_seconds is None
                    else min(remaining_seconds, getattr(config, 'max_run_seconds', 300.0))
                )
                if seconds > 0:
                    budget = _MergeBudget(seconds, check_cancelled)
                    counter = _SingleCallCounter(budget, on_model_call, max_calls=min(2, call_limit))
                    out_field = getattr(model, 'output_token_field', None) or output_token_field(model_name)
                    briefing = _compact_briefing(branches, matrix, goal_purpose=purpose)
                    payload: dict[str, Any] = {
                        'model': model_name,
                        'stream': getattr(model, 'stream', False),
                        out_field: getattr(model, 'max_output_tokens', 8192),
                        'response_format': response_format_for(
                            OntologyMergePlan.model_json_schema(),
                            getattr(model, 'response_format', 'json_schema'),
                        ),
                        'messages': [
                            {'role': 'system', 'content': _SYSTEM_PROMPT},
                            {'role': 'user', 'content': canonical(briefing)},
                        ],
                    }
                    if payload['stream'] and getattr(model, 'stream_options_include_usage', False):
                        payload['stream_options'] = {'include_usage': True}
                    try:
                        reply = request_completion(model, budget, counter, key, payload)
                        audit['model_calls'] = counter.calls
                        audit['token_usage'] = reported_token_usage(reply.get('usage'))
                        raw_plan = _extract_json_content(reply)
                        agent_plan = OntologyMergePlan.model_validate(raw_plan)
                        chosen_plan = _compose_with_deterministic_baseline(agent_plan, baseline_plan)
                        audit['status'] = 'agent_merged'
                    except AutoDataGraphError as exc:
                        audit['model_calls'] = counter.calls
                        if exc.code in {'query_cancelled', 'run_cancelled'}:
                            raise
                        audit['status'] = 'deterministic_fallback'
                        audit['reason'] = exc.code
                    except Exception:
                        audit['model_calls'] = counter.calls
                        audit['status'] = 'deterministic_fallback'
                        audit['reason'] = 'invalid_merge_plan'
                    finally:
                        counter.close()
                else:
                    audit['reason'] = 'wall_time_budget_exhausted'
        else:
            audit['reason'] = 'model_not_configured'

    verified_plan, rejected_links = verify_cross_branch_relations(
        chosen_plan, adapters=adapters, tables=tables
    )
    audit['rejected_cross_branch_relations'] = rejected_links

    unified_spec, compile_report = apply_ontology_merge_plan(
        branches, verified_plan, name=name, purpose=purpose
    )
    full_report = {
        **audit,
        'compile': compile_report,
        'shared_tables': matrix['shared_tables'],
        'plan_summary': {
            'concept_merges': len(verified_plan.concept_merges),
            'key_normalizations': len(verified_plan.key_normalizations),
            'cross_branch_relations': len(verified_plan.cross_branch_relations),
            'pitfall_resolutions': len(verified_plan.pitfall_resolutions),
        },
    }
    return unified_spec, full_report
