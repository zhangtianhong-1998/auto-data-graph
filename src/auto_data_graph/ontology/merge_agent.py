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

你的输出必须是单个合法 JSON 对象（不要输出 Markdown 围栏或多余字段），严格使用以下结构与字段名：
{
  "concept_merges": [
    {
      "canonical_name": "metric",
      "display_name": "经营指标",
      "members": [{"branch_id": "extract_1", "concept_name": "report_item"}, {"branch_id": "extract_2", "concept_name": "metric"}],
      "key_names": ["code"],
      "materialization_mode": "materialized",
      "description": "简要中文说明",
      "surface_names": ["指标", "KPI"],
      "reason": "合并理由"
    }
  ],
  "key_normalizations": [
    {
      "concept_name": "metric",
      "source_id": "excel_1",
      "schema": "public",
      "table": "bridge_table",
      "key_normalizers": {"kpi_code": ["trim", "upper", "strip_prefix:KPI_", "strip_leading_zeros"]},
      "reason": "清洗前缀"
    }
  ],
  "cross_branch_relations": [
    {
      "name": "measured_by_org",
      "display_name": "归属组织",
      "source_concept": "metric",
      "target_concept": "organization",
      "relation_role": "reference",
      "description": "跨分支关系说明",
      "mapping": {
        "source_id": "db_fin",
        "schema": "public",
        "table": "wide_finance",
        "source_key_columns": ["metric_id"],
        "target_key_columns": ["org_id"],
        "target_lookup": {
          "source_id": "db_org",
          "schema": "public",
          "table": "wide_org",
          "match_columns": ["org_code"],
          "key_columns": ["org_code"]
        }
      },
      "reason": "实证依据"
    }
  ],
  "pitfall_resolutions": [
    {
      "code": "P05",
      "action": "set_virtual",
      "targets": ["raw_detail_row"],
      "reason": "超高基数明细表保留本体并转为 SQL 按需查询"
    }
  ],
  "rationale": "总体融合说明"
}

治理规则：
1. concept_merges: 将语义等价、同表同键、拼写差异（如 ropoffice vs repoffice）或同义分裂（如 report_item vs metric）的概念合并为唯一规范概念，统一简洁的英文 lower_snake_case 名称与简洁中文 display_name（≤16字），彻底消除 __def_* 变体。
2. key_normalizations: 仅当原始重合率接近 0 而去前缀重合率显著更高时绑定声明式操作（仅限 trim / upper / lower / casefold / nfkc / strip_leading_zeros / strip_prefix:<前缀> / strip_suffix:<后缀> / regex_extract:<正则>）。
3. cross_branch_relations: 仅对证据充分的跨分支实体对新建跨分支关系与映射（跨表查找在 target_lookup 中必须使用 match_columns 与 key_columns）。禁止凭空臆造无数据支撑的关系。
4. pitfall_resolutions: action 仅限 set_virtual / drop_relation / fix_relation_constraints / keep。若某项无决策则输出空数组 []。"""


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
    raw_pitfalls = (matrix.get('pitfalls') or {}).get('pitfalls') or []
    high_pri = [p for p in raw_pitfalls if p.get('code') != 'P02']
    p02_items = [p for p in raw_pitfalls if p.get('code') == 'P02'][:15]
    bounded_pitfalls = (high_pri[:25] + p02_items)[:40]

    return {
        'goal_purpose': goal_purpose[:1200],
        'branches': branch_summaries,
        'shared_tables': matrix.get('shared_tables') or [],
        'exact_table_key_collisions': (matrix.get('exact_table_key_collisions') or [])[:32],
        'concept_merge_candidates': (matrix.get('concept_merge_candidates') or [])[:48],
        'cross_branch_link_candidates': (matrix.get('cross_branch_link_candidates') or [])[:32],
        'pitfalls': bounded_pitfalls,
    }


def _strip_extra_fields(data: dict[str, Any], allowed: set[str]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k in allowed and v is not None}


def _normalize_lookup_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    normalized = dict(raw)
    if 'schema' not in normalized and 'schema_name' in normalized:
        normalized['schema'] = normalized.pop('schema_name')
    if 'key_columns' not in normalized and 'target_key_columns' in normalized:
        normalized['key_columns'] = normalized.pop('target_key_columns')
    return _strip_extra_fields(
        normalized,
        {'source_id', 'table', 'schema', 'predicate', 'match_columns', 'key_columns', 'cardinality', 'on_missing', 'key_normalizers'},
    )


def _parse_merge_plan_resilient(raw_plan: dict[str, Any]) -> tuple[OntologyMergePlan, list[dict[str, str]]]:
    """Validate an LLM OntologyMergePlan, tolerating benign extra/alias keys & isolating single bad items."""
    from pydantic import ValidationError
    from .yaml_codec import _pydantic_diagnostics

    try:
        return OntologyMergePlan.model_validate(raw_plan), []
    except ValidationError:
        pass

    dropped: list[dict[str, str]] = []
    concept_merges: list[ConceptMergeDecision] = []
    key_normalizations: list[KeyNormalizationBinding] = []
    cross_branch_relations: list[CrossBranchRelationDecision] = []
    pitfall_resolutions: list[PitfallResolutionDecision] = []

    raw_cm = raw_plan.get('concept_merges')
    if isinstance(raw_cm, list):
        for idx, item in enumerate(raw_cm[:256]):
            if not isinstance(item, dict):
                continue
            cand = dict(item)
            if 'canonical_name' not in cand:
                for alias in ('name', 'target_name', 'target_concept'):
                    if isinstance(cand.get(alias), str):
                        cand['canonical_name'] = cand.pop(alias)
                        break
            raw_members = cand.get('members') or cand.get('source_concepts')
            if isinstance(raw_members, list):
                fixed_members = []
                for m in raw_members:
                    if isinstance(m, dict):
                        mm = dict(m)
                        if 'branch_id' not in mm and 'branch' in mm:
                            mm['branch_id'] = mm.pop('branch')
                        if 'concept_name' not in mm and 'concept' in mm:
                            mm['concept_name'] = mm.pop('concept')
                        if 'concept_name' not in mm and 'name' in mm:
                            mm['concept_name'] = mm.pop('name')
                        fixed_members.append(_strip_extra_fields(mm, {'branch_id', 'concept_name'}))
                cand['members'] = fixed_members
            clean = _strip_extra_fields(
                cand,
                {'canonical_name', 'display_name', 'members', 'key_names', 'materialization_mode', 'description', 'surface_names', 'reason'},
            )
            try:
                concept_merges.append(ConceptMergeDecision.model_validate(clean))
            except ValidationError as exc:
                for d in _pydantic_diagnostics(exc)[:2]:
                    dropped.append({'path': f'concept_merges[{idx}].{d["path"]}', 'hint': d['hint']})

    raw_kn = raw_plan.get('key_normalizations')
    if isinstance(raw_kn, list):
        for idx, item in enumerate(raw_kn[:256]):
            if not isinstance(item, dict):
                continue
            cand = dict(item)
            if 'schema' not in cand and 'schema_name' in cand:
                cand['schema'] = cand.pop('schema_name')
            if 'concept_name' not in cand and 'concept' in cand:
                cand['concept_name'] = cand.pop('concept')
            clean = _strip_extra_fields(
                cand,
                {'concept_name', 'source_id', 'schema', 'table', 'key_normalizers', 'reason'},
            )
            try:
                key_normalizations.append(KeyNormalizationBinding.model_validate(clean))
            except ValidationError as exc:
                for d in _pydantic_diagnostics(exc)[:2]:
                    dropped.append({'path': f'key_normalizations[{idx}].{d["path"]}', 'hint': d['hint']})

    raw_cbr = raw_plan.get('cross_branch_relations')
    if isinstance(raw_cbr, list):
        for idx, item in enumerate(raw_cbr[:256]):
            if not isinstance(item, dict):
                continue
            cand = dict(item)
            if isinstance(cand.get('mapping'), dict):
                m = dict(cand['mapping'])
                if 'schema' not in m and 'schema_name' in m:
                    m['schema'] = m.pop('schema_name')
                if 'source_lookup' in m:
                    m['source_lookup'] = _normalize_lookup_dict(m['source_lookup'])
                if 'target_lookup' in m:
                    m['target_lookup'] = _normalize_lookup_dict(m['target_lookup'])
                cand['mapping'] = _strip_extra_fields(
                    m,
                    {'source_id', 'schema', 'table', 'source_key_columns', 'target_key_columns', 'key_normalizers', 'source_lookup', 'target_lookup', 'equal_endpoints'},
                )
            clean = _strip_extra_fields(
                cand,
                {'name', 'display_name', 'source_concept', 'target_concept', 'relation_role', 'hierarchy_orientation', 'acyclic', 'description', 'mapping', 'evidence_overlap_rate', 'reason'},
            )
            try:
                cross_branch_relations.append(CrossBranchRelationDecision.model_validate(clean))
            except ValidationError as exc:
                for d in _pydantic_diagnostics(exc)[:2]:
                    dropped.append({'path': f'cross_branch_relations[{idx}].{d["path"]}', 'hint': d['hint']})

    raw_pr = raw_plan.get('pitfall_resolutions')
    if isinstance(raw_pr, list):
        for idx, item in enumerate(raw_pr[:256]):
            if not isinstance(item, dict):
                continue
            cand = dict(item)
            if 'targets' not in cand and isinstance(cand.get('target'), str):
                cand['targets'] = [cand.pop('target')]
            clean = _strip_extra_fields(cand, {'code', 'action', 'targets', 'reason'})
            try:
                pitfall_resolutions.append(PitfallResolutionDecision.model_validate(clean))
            except ValidationError as exc:
                for d in _pydantic_diagnostics(exc)[:2]:
                    dropped.append({'path': f'pitfall_resolutions[{idx}].{d["path"]}', 'hint': d['hint']})

    any_raw = any(
        isinstance(raw_plan.get(k), list) and len(raw_plan[k]) > 0
        for k in ('concept_merges', 'key_normalizations', 'cross_branch_relations', 'pitfall_resolutions')
    )
    any_valid = bool(concept_merges or key_normalizations or cross_branch_relations or pitfall_resolutions)
    if any_raw and not any_valid:
        raise AutoDataGraphError('invalid_merge_plan')

    rationale = str(raw_plan.get('rationale') or '')[:8000]
    plan = OntologyMergePlan(
        concept_merges=concept_merges,
        key_normalizations=key_normalizations,
        cross_branch_relations=cross_branch_relations,
        pitfall_resolutions=pitfall_resolutions,
        rationale=rationale,
    )
    return plan, dropped[:16]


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
                        agent_plan, dropped_items = _parse_merge_plan_resilient(raw_plan)
                        if dropped_items:
                            audit['dropped_plan_items'] = dropped_items
                        chosen_plan = _compose_with_deterministic_baseline(agent_plan, baseline_plan)
                        audit['status'] = 'agent_merged'
                    except AutoDataGraphError as exc:
                        audit['model_calls'] = counter.calls
                        if exc.code in {'query_cancelled', 'run_cancelled'}:
                            raise
                        audit['status'] = 'deterministic_fallback'
                        audit['reason'] = exc.code
                    except Exception as exc:
                        from pydantic import ValidationError
                        from .yaml_codec import _pydantic_diagnostics

                        audit['model_calls'] = counter.calls
                        audit['status'] = 'deterministic_fallback'
                        audit['reason'] = 'invalid_merge_plan'
                        if isinstance(exc, ValidationError):
                            audit['plan_validation_diagnostics'] = _pydantic_diagnostics(exc)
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
