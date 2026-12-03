<script setup lang="ts">
import { computed } from 'vue'
import ReportPage from './ReportPage.vue'
import type { RunOntologySummary } from './types'

const props = defineProps<{
  report: unknown
  ontologySummary?: RunOntologySummary | null
}>()

const emit = defineEmits<{
  'open-ontology': []
}>()

type Check = { passed?: boolean | null; diagnostics?: Array<{ code?: string }>; metrics?: Record<string, number> }
type Draft = { draft_id: string; revision: number; status: string; entity_types: number; relation_types: number; mappings: number; unresolved?: string[]; decisions?: string[]; suggestions?: string[]; validation?: Check }
type Usage = { input_tokens?: number; output_tokens?: number; total_tokens?: number; cache_read_tokens?: number; cache_write_tokens?: number; max_input_tokens?: number; measured_calls?: number; dispatched_calls?: number | null; missing_usage_calls?: number; complete?: boolean; by_purpose?: { compaction?: { total_tokens?: number } } }
type StructurePublication = { draft_id: string; revision: number; path?: string; validation_id?: string }
type ConflictIsolation = { nodes?: number; edges?: number; coverage?: string }
type InstancePublication = { draft_id: string; revision: number; coverage?: string; published_nodes?: number; published_edges?: number; isolated_nodes?: number }
type Construction = {
  drafts?: Draft[]
  summary?: { draft_count?: number; published_drafts?: number; published_structures?: number; entity_type_count?: number; relation_type_count?: number; mapping_count?: number }
  execution?: { model_runtime?: string; data_validation?: string; structure_validation?: string; instance_enumeration?: string; structure_publications?: StructurePublication[]; conflict_isolation?: ConflictIsolation; instance_publications?: InstancePublication[] }
  acceptance?: { independent_gold?: string; customer_database?: string }
  usage?: Usage
  statistics?: { complete?: boolean; nodes?: number; edges?: number; entity_types?: Record<string, { nodes: number; unique_labels: number; unique_source_labels?: number; aliases: number }>; relation_types?: Record<string, { edges: number; multiple_parent_nodes: number; acyclic: boolean; cycle_nodes: number; acyclic_declared: boolean }> }
}
const report = computed(() => props.report as { construction?: Construction; validation?: { construction_target?: string }; counts?: { structures_published?: number; business_nodes?: number; business_edges?: number } } | null)
const data = computed(() => report.value?.construction)
const ont = computed(() => props.ontologySummary || null)
const structureOnly = computed(() => report.value?.validation?.construction_target === 'structure')
const structurePublications = computed(() => data.value?.execution?.structure_publications || [])
const entityStats = computed(() => Object.entries(data.value?.statistics?.entity_types || {}))
const relationStats = computed(() => Object.entries(data.value?.statistics?.relation_types || {}))
const revisionKey = (draft: { draft_id: string; revision: number }) => `${draft.draft_id}:${draft.revision}`
const structureRevisions = computed(() => new Set(structurePublications.value.map(revisionKey)))
const isolated = computed(() => data.value?.execution?.conflict_isolation)
const subsetPublications = computed(() => {
  const publications = new Map<string, InstancePublication>()
  for (const item of data.value?.execution?.instance_publications || []) {
    const key = revisionKey(item)
    if (item.coverage === 'conflict_isolated' && !publications.has(key)) publications.set(key, item)
  }
  return publications
})
const subsetPublication = (draft: Draft) => subsetPublications.value.get(revisionKey(draft))
const publishedStructures = computed(() => data.value?.summary?.published_structures ?? report.value?.counts?.structures_published ?? (data.value?.execution?.structure_publications ? structurePublications.value.length : undefined))
const modelLabels: Record<string, string> = { executed: '已执行真实模型调用', test_double: '仅模拟调用', not_run: '未执行', interrupted: '调用过程被中断' }
const checkLabels: Record<string, string> = { passed: '已通过', failed: '未通过', conflict_isolated: '冲突已隔离，仍需修订', not_run: '未执行', incomplete: '尚未完成' }
const acceptanceLabels: Record<string, string> = { passed: '已验收', failed: '未通过', not_run: '尚未验收', partial: '尚未完成' }
const draftLabels: Record<string, string> = { candidate: '草稿已保存', validated: '数据检查已通过', published: '已发布', needs_revision: '需要修订', stale: '来源已变化，需重验' }
const draftCheck = (draft: Draft) => draft.validation?.passed === true ? '已通过' : draft.validation?.passed === false ? '未通过' : '未执行'
const structurePublished = (draft: Draft) => structureRevisions.value.has(revisionKey(draft))
const structureDraftCheck = (draft: Draft) => structurePublished(draft) || data.value?.execution?.structure_validation === 'passed' ? '已通过' : '未记录单项结果'
const quantity = (value: number | null | undefined) => typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value.toLocaleString('zh-CN') : '未记录'
const usageValue = (value: number | undefined) => (data.value?.usage?.measured_calls || data.value?.usage?.complete) ? quantity(value) : '未记录'
const compactionTokens = computed(() => data.value?.usage?.by_purpose?.compaction?.total_tokens ?? (data.value?.usage?.complete ? 0 : undefined))

const derivedNodesCount = computed(() =>
  ont.value?.derived_nodes ?? data.value?.statistics?.nodes ?? report.value?.counts?.business_nodes ?? null,
)
const derivedEdgesCount = computed(() =>
  ont.value?.derived_edges ?? data.value?.statistics?.edges ?? report.value?.counts?.business_edges ?? null,
)

function conceptLabel(kind: string): string {
  return ont.value?.concept_labels?.[kind] || kind
}

function relationLabel(kind: string): string {
  return ont.value?.relation_labels?.[kind] || kind
}
</script>

<template>
  <section v-if="ont" class="two-layer-pipeline" aria-label="本体与派生实例两层产出">
    <div class="layer-card ontology-layer-card">
      <div class="layer-card-head">
        <div>
          <span class="badge blue">阶段一 · 本体模型层</span>
          <h4>概念、关系与物理表映射（{{ ont.version_id }}）</h4>
        </div>
        <button class="btn small primary" type="button" @click="emit('open-ontology')">查看本体拓扑图</button>
      </div>
      <div class="layer-metrics">
        <div>
          <small>本体概念</small>
          <strong>{{ ont.concept_count }}</strong>
          <span v-if="ont.variant_concepts > 0" class="layer-warn">{{ ont.canonical_concept_families }} 家族 · {{ ont.variant_concepts }} 变体</span>
        </div>
        <div>
          <small>本体关系</small>
          <strong>{{ ont.relation_count }}</strong>
          <span v-if="ont.variant_relations > 0" class="layer-warn">{{ ont.canonical_relation_families }} 家族 · {{ ont.variant_relations }} 变体</span>
        </div>
        <div>
          <small>物理表列映射</small>
          <strong>{{ ont.mapping_count }}</strong>
        </div>
        <div>
          <small>约束规则</small>
          <strong>{{ ont.rule_count }}</strong>
        </div>
      </div>
      <p class="field-hint">
        本次构建先沉淀可治理、可用 YAML 编辑的语义本体层；所有下游业务实例均由此本体连接物理数据源派生。
      </p>
    </div>

    <div class="layer-arrow" aria-hidden="true">→</div>

    <div class="layer-card instance-layer-card">
      <div class="layer-card-head">
        <div>
          <span class="badge green">阶段二 · 派生实例图谱</span>
          <h4>从本体物化派生的实体与关系</h4>
        </div>
        <span v-if="ont.materialized_graph_version" class="badge mono">{{ ont.materialized_graph_version }}</span>
      </div>
      <div class="layer-metrics">
        <div>
          <small>派生实例节点</small>
          <strong>{{ quantity(derivedNodesCount) }}</strong>
        </div>
        <div>
          <small>派生实例关系</small>
          <strong>{{ quantity(derivedEdgesCount) }}</strong>
        </div>
      </div>
      <p class="field-hint">
        实例图谱为本体的确定性物化视图；后续在「本体模型」中调整 YAML 或合并变体后，可跳过 LLM 直接重新派生。
      </p>
    </div>
  </section>

  <section v-if="data" class="construction-report" aria-label="图谱构建结果">
    <h3>{{ structureOnly ? '图谱结构构建结果' : '本体抽取与实例派生详情' }}</h3>
    <p v-if="structureOnly" class="construction-summary">已发布 {{ quantity(publishedStructures) }} 个结构方案 · {{ quantity(data.summary?.entity_type_count) }} 类对象定义 · {{ quantity(data.summary?.relation_type_count) }} 类关系定义 · {{ quantity(data.summary?.mapping_count) }} 个字段映射</p>
    <p v-else class="construction-summary">已发布 {{ data.summary?.published_drafts ?? 0 }} 个图谱草稿包 · {{ data.summary?.entity_type_count ?? 0 }} 类实体 · {{ data.summary?.relation_type_count ?? 0 }} 类关系 · {{ data.summary?.mapping_count ?? 0 }} 个字段映射</p>
    <p class="field-hint">{{ structureOnly ? '结构方案保存本体概念、关系和字段映射，可用于后续零 LLM 实例派生。' : '一个草稿包可包含多个来源表、本体概念与关系映射，再按映射规则确定性物化实例。' }}</p>
    <dl class="construction-checks">
      <div><dt>模型执行</dt><dd>{{ modelLabels[data.execution?.model_runtime || 'not_run'] || '状态未提供' }}</dd></div>
      <template v-if="structureOnly">
        <div><dt>结构检查</dt><dd>{{ checkLabels[data.execution?.structure_validation || 'not_run'] || '状态未提供' }}</dd></div>
        <div><dt>实例枚举与数据验证</dt><dd>{{ data.execution?.instance_enumeration === 'not_requested' ? '本次未请求' : '未记录执行结果' }}</dd></div>
      </template>
      <div v-else><dt>全量数据检查</dt><dd>{{ checkLabels[data.execution?.data_validation || 'not_run'] || '状态未提供' }}</dd></div>
      <div><dt>独立真值评测</dt><dd>{{ acceptanceLabels[data.acceptance?.independent_gold || 'not_run'] || '尚未验收' }}</dd></div>
      <div><dt>客户数据库验收</dt><dd>{{ acceptanceLabels[data.acceptance?.customer_database || 'not_run'] || '尚未验收' }}</dd></div>
    </dl>
    <p v-if="structureOnly" class="field-hint" aria-label="结构产物范围">本次检查对象、关系定义和字段映射，未枚举或验证实例数据。结构方案发布不代表实例图谱完整；业务解释来自 Agent，独立评测与客户验收分别记录。</p>
    <p v-else class="field-hint">发布表示已通过所记录的数据检查。业务解释来自 Agent，独立评测与客户验收分别记录。</p>
    <p v-if="!structureOnly && isolated?.nodes" class="note amber" aria-label="冲突隔离结果">已发布无冲突部分；{{ isolated.nodes }} 个节点及 {{ isolated.edges ?? 0 }} 条关联边已隔离，原始候选与冲突证据保留。目标仍有缺口，修订并重验后可恢复相关节点。</p>
    <section v-if="structurePublications.length" aria-label="已发布结构方案">
      <h4>已发布结构方案</h4>
      <ReportPage :items="structurePublications" label="结构方案" v-slot="{ items }">
        <ul><li v-for="item in items" :key="`${item.draft_id}:${item.revision}`"><strong>{{ item.draft_id }} · 修订 {{ item.revision }}</strong><p v-if="item.path" class="structure-path">产物路径：<code>{{ item.path }}</code></p></li></ul>
      </ReportPage>
      <p class="field-hint">路径相对于本次运行的 construction 目录，产物为结构 YAML。</p>
    </section>
    <section v-if="data.usage" aria-label="模型用量">
      <h4>模型用量</h4>
      <dl class="construction-checks">
        <div><dt>已记录输入 tokens（含缓存）</dt><dd>{{ usageValue(data.usage.input_tokens) }}</dd></div>
        <div><dt>已记录输出 tokens</dt><dd>{{ usageValue(data.usage.output_tokens) }}</dd></div>
        <div><dt>已记录合计 tokens</dt><dd>{{ usageValue(data.usage.total_tokens) }}</dd></div>
        <div><dt>其中摘要调用 tokens</dt><dd>{{ usageValue(compactionTokens) }}</dd></div>
      </dl>
      <p class="field-hint">缓存读取 {{ usageValue(data.usage.cache_read_tokens) }} · 缓存写入 {{ usageValue(data.usage.cache_write_tokens) }} · 单次输入峰值 {{ usageValue(data.usage.max_input_tokens) }} tokens。摘要调用已计入合计。</p>
      <p :class="data.usage.complete ? 'field-hint' : 'note amber'">{{ data.usage.complete ? '用量统计完整' : '用量统计不完整' }}：已记录 {{ quantity(data.usage.measured_calls) }} / 已派发 {{ quantity(data.usage.dispatched_calls) }} 次调用。<template v-if="!data.usage.complete">{{ quantity(data.usage.missing_usage_calls) }} 次调用缺少用量；已记录数值不能代表完整消耗，缺失用量不计为零。</template></p>
    </section>
    <template v-if="!structureOnly && data.statistics?.complete">
      <h4>派生实例图谱统计</h4><p>{{ data.statistics.nodes }} 个节点 · {{ data.statistics.edges }} 条关系。以下计数由程序根据当前可见图谱计算。</p>
      <ReportPage v-if="entityStats.length" :items="entityStats" label="实体类型" v-slot="{ items }">
        <div class="table-scroll"><table><thead><tr><th>本体概念</th><th>派生节点</th><th>不同展示名称</th><th>不同来源名称</th><th>别名</th></tr></thead><tbody><tr v-for="[kind, stats] in items" :key="kind"><th><strong>{{ conceptLabel(kind) }}</strong><div v-if="conceptLabel(kind) !== kind" class="field-hint mono">{{ kind }}</div></th><td>{{ stats.nodes }}</td><td>{{ stats.unique_labels }}</td><td>{{ stats.unique_source_labels ?? '未记录' }}</td><td>{{ stats.aliases }}</td></tr></tbody></table></div>
      </ReportPage>
      <ReportPage v-if="relationStats.length" :items="relationStats" label="关系类型" v-slot="{ items }">
        <div class="table-scroll"><table><thead><tr><th>本体关系</th><th>派生边</th><th>多入边节点</th><th>当前图是否有环</th><th>映射要求无环</th></tr></thead><tbody><tr v-for="[kind, stats] in items" :key="kind"><th><strong>{{ relationLabel(kind) }}</strong><div v-if="relationLabel(kind) !== kind" class="field-hint mono">{{ kind }}</div></th><td>{{ stats.edges }}</td><td>{{ stats.multiple_parent_nodes }}</td><td>{{ stats.acyclic ? '无环' : `有环（${stats.cycle_nodes} 个节点）` }}</td><td>{{ stats.acyclic_declared ? '是' : '未声明' }}</td></tr></tbody></table></div>
      </ReportPage>
    </template>
    <ReportPage :items="data.drafts || []" label="草稿" v-slot="{ items }">
      <article v-for="draft in items" :key="`${draft.draft_id}:${draft.revision}`" class="construction-draft">
        <h4>{{ draft.draft_id }} · 修订 {{ draft.revision }} <span class="badge">{{ structureOnly ? (structurePublished(draft) ? '结构方案已发布' : '结构映射草稿') : (draftLabels[draft.status] || draft.status) }}</span></h4>
        <p v-if="structureOnly">{{ draft.entity_types }} 类对象定义 · {{ draft.relation_types }} 类关系定义 · {{ draft.mappings }} 个映射 · 结构检查：{{ structureDraftCheck(draft) }}</p>
        <p v-else>{{ draft.entity_types }} 类概念 · {{ draft.relation_types }} 类关系 · {{ draft.mappings }} 个映射 · 数据检查：{{ draftCheck(draft) }}</p>
        <p v-if="!structureOnly && subsetPublication(draft)" class="note amber">本修订的无冲突部分已发布：{{ subsetPublication(draft)?.published_nodes }} 个节点、{{ subsetPublication(draft)?.published_edges }} 条边；隔离 {{ subsetPublication(draft)?.isolated_nodes }} 个冲突节点。完整草稿的数据检查仍未通过。</p>
        <p v-if="!structureOnly && draft.validation?.diagnostics?.length" class="note amber">检查诊断：{{ draft.validation.diagnostics.map(item => item.code || '未提供代码').join('、') }}</p>
        <section v-if="draft.unresolved?.length" aria-label="目标缺口"><h5>目标缺口</h5><ul><li v-for="(item, i) in draft.unresolved" :key="i">{{ item }}</li></ul></section>
        <section v-if="draft.decisions?.length" aria-label="已采用的解释"><h5>已采用的解释</h5><ul><li v-for="(item, i) in draft.decisions" :key="i">{{ item }}</li></ul></section>
        <section v-if="draft.suggestions?.length" aria-label="可选建议"><h5>可选建议</h5><p class="field-hint">供后续选择，不影响本次目标完成状态。</p><ul><li v-for="(item, i) in draft.suggestions" :key="i">{{ item }}</li></ul></section>
      </article>
    </ReportPage>
  </section>
</template>
<style scoped>
.two-layer-pipeline{display:grid;grid-template-columns:minmax(0,1.25fr) auto minmax(0,1fr);gap:12px;align-items:stretch;margin:16px 0}
@media (max-width:860px){.two-layer-pipeline{grid-template-columns:1fr}.layer-arrow{display:none}}
.layer-card{border:1px solid var(--line,#e2e8f0);border-radius:10px;padding:14px 16px;background:var(--surface-subtle,#fafbfc);display:grid;gap:10px;align-content:start}
.ontology-layer-card{border-color:#bfdbfe;background:#f8fbff}
.instance-layer-card{border-color:#a7f3d0;background:#f7fdfb}
.layer-card-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px;flex-wrap:wrap}
.layer-card-head h4{margin:6px 0 0;font-size:13.5px;color:#0f172a}
.layer-arrow{display:grid;place-items:center;font-size:20px;font-weight:700;color:#94a3b8}
.layer-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(92px,1fr));gap:8px}
.layer-metrics>div{padding:8px 10px;border-radius:8px;background:#ffffff;border:1px solid #eef2f6}
.layer-metrics small{display:block;color:#64748b;font-size:11px}
.layer-metrics strong{display:block;margin-top:2px;font-size:15px;color:#0f172a;font-variant-numeric:tabular-nums}
.layer-warn{display:block;margin-top:2px;font-size:10.5px;color:#b45309}
.construction-report{margin:20px 0;font-size:13px;line-height:1.7}.construction-report h3{margin:0 0 10px}.construction-report h4{margin:16px 0 6px;overflow-wrap:anywhere}.construction-report h5{font-size:12px;margin:12px 0 4px}.construction-summary{font-weight:600}.construction-checks{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:16px 0}.construction-checks dt{color:var(--muted);font-size:11px}.construction-checks dd{margin:3px 0 0}.construction-draft{margin-top:18px;padding-top:2px;border-top:1px solid var(--line)}.construction-report ul{padding-left:20px;margin:5px 0}.construction-report li{margin:5px 0;white-space:pre-wrap;overflow-wrap:anywhere}.construction-report table{width:100%;border-collapse:collapse;font-size:12px}.construction-report th,.construction-report td{text-align:left;padding:7px;border-bottom:1px solid var(--line)}
</style>
