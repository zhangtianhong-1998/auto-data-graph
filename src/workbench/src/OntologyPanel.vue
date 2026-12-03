<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue'
import { ApiError, ensureSession, json, projectPath, request, responseRevision } from './api'
import OntologyGraph from './OntologyGraph.vue'
import TechnicalDetails from './TechnicalDetails.vue'
import type {
  DualContextResponse,
  OntologyConceptSpec,
  OntologyConsolidationSummary,
  OntologyDerivedStats,
  OntologyExportResponse,
  OntologyMaterializationResult,
  OntologyPitfallsReport,
  OntologyRelationSpec,
  OntologyResponse,
  OntologyRetrieveResponse,
  OntologySpec,
  OntologyVariantSummary,
  OntologyVersionRecord,
  OntologyVersionSummary,
  TableSchemaResponse,
} from './types'

const props = defineProps<{
  projectId: string
  configRevision?: string
  busy?: boolean
}>()

const emit = defineEmits<{
  materialized: [revision?: string]
  revision: [revision: string]
}>()

type OntologyViewMode = 'graph' | 'catalog' | 'yaml'

const loading = ref(false)
const mutating = ref(false)
const panelError = ref('')
const notice = ref('')
const record = ref<OntologyVersionRecord | null>(null)
const versions = ref<OntologyVersionSummary[]>([])
const selectedVersionId = ref('')
const variantSummary = ref<OntologyVariantSummary | null>(null)
const derivedStats = ref<OntologyDerivedStats | null>(null)
const pitfallsReport = ref<OntologyPitfallsReport | null>(null)
const lastConsolidation = ref<OntologyConsolidationSummary | null>(null)

// 3-mode workspace: visual topology graph (default), structured catalog tables, YAML editor
const viewMode = ref<OntologyViewMode>('graph')
const yamlTextarea = ref<HTMLTextAreaElement | null>(null)

// YAML-first editing & Fail-Closed materialization state
const specYamlDraft = ref('')
const serverSpecYaml = ref('')
const autoMaterialize = ref(true)
const activateWithoutMaterialize = ref(true)
const lastMaterialization = ref<OntologyMaterializationResult | null>(null)

// Export / Import state
const exporting = ref(false)
const exportResult = ref<OntologyExportResponse | null>(null)
const activeOssieFile = ref('ontology.yaml')
const copiedExport = ref(false)

const importFormat = ref<'ossie' | 'owl_turtle' | 'owl_jsonld'>('ossie')
const importOntologyYaml = ref('')
const importMappingYaml = ref('')
const importModelYaml = ref('')
const importOwlContent = ref('')
const importName = ref('')
const importAutoMaterialize = ref(false)

// Agent Runtime Preview (Ontology Recall -> Dual-Path Context -> Table Schema)
const previewQuery = ref('')
const previewLoading = ref(false)
const previewError = ref('')
const ontologyRecall = ref<OntologyRetrieveResponse | null>(null)
const dualContext = ref<DualContextResponse | null>(null)
const tableSchemas = ref<TableSchemaResponse | null>(null)

let loadEpoch = 0
let loadController: AbortController | undefined

const locked = computed(() => Boolean(props.busy || loading.value || mutating.value))
const activeVersion = computed(() => versions.value.find(v => v.status === 'active') || null)
const isViewingActive = computed(() => Boolean(record.value && record.value.status === 'active'))

const statusLabels: Record<string, { text: string; tone: string }> = {
  active: { text: '已激活', tone: 'green' },
  draft: { text: '草稿', tone: 'blue' },
  validating: { text: '校验中', tone: 'blue' },
  failed: { text: '校验失败', tone: 'red' },
  archived: { text: '已归档', tone: '' },
}

const originLabels: Record<string, string> = {
  discovered: '自动抽取捕获',
  workflow_merge: '并行本体融合',
  manual_edit: '人工编辑',
  owl_import: 'OWL 2 导入',
  ossie_import: 'Apache Ossie 导入',
  rollback: '版本回滚',
}

const roleLabels: Record<string, string> = {
  hierarchy: '层级',
  containment: '包含',
  dimension_slice: '切片',
  reference: '引用',
  association: '关联',
  auto: '自动',
}

function statusBadge(status: string) {
  return statusLabels[status] || { text: status, tone: '' }
}

function stripVariant(name: string): string {
  return name.replace(/__def_[0-9a-fA-F]{6,}$/, '')
}

function conceptDisplay(c: OntologyConceptSpec): string {
  return (c.display_name || '').trim() || stripVariant(c.name)
}

function relationDisplay(r: OntologyRelationSpec): string {
  return (r.display_name || '').trim() || stripVariant(r.name)
}

const conceptDisplayMap = computed(() => {
  const map = new Map<string, string>()
  for (const c of record.value?.spec.concepts || []) {
    map.set(c.name, conceptDisplay(c))
  }
  return map
})

const relationDisplayMap = computed(() => {
  const map = new Map<string, string>()
  for (const r of record.value?.spec.relations || []) {
    map.set(r.name, relationDisplay(r))
  }
  return map
})

function targetDisplayLabel(targetKind: string, targetId: string): string {
  if (targetKind === 'relation') return relationDisplayMap.value.get(targetId) || stripVariant(targetId)
  return conceptDisplayMap.value.get(targetId) || stripVariant(targetId)
}

const hasVariantExplosion = computed(() =>
  Boolean(
    variantSummary.value &&
    (variantSummary.value.variant_concepts > 0 || variantSummary.value.variant_relations > 0),
  ),
)

function revisionHeaders(): Record<string, string> {
  return props.configRevision ? { 'If-Match': props.configRevision } : {}
}

/** Deterministic client-side YAML serializer fallback when a mock/legacy response omits spec_yaml. */
function yamlScalar(value: unknown): string {
  if (value === null || value === undefined) return 'null'
  if (typeof value === 'boolean' || typeof value === 'number') return String(value)
  const text = String(value)
  if (text === '' || /[:#\n\r\t{}[\],&*?|>!%@`"']|^\s|\s$/.test(text)) {
    return JSON.stringify(text)
  }
  return text
}

function toSimpleYaml(value: unknown, indent = 0): string {
  const pad = ' '.repeat(indent)
  if (Array.isArray(value)) {
    if (!value.length) return '[]'
    return value
      .map(item => {
        if (item && typeof item === 'object' && !Array.isArray(item)) {
          const entries = Object.entries(item as Record<string, unknown>).filter(([, v]) => v !== undefined && v !== null && v !== '')
          if (!entries.length) return `${pad}- {}`
          const [firstKey, firstVal] = entries[0]!
          const firstRendered = firstVal && typeof firstVal === 'object'
            ? `${pad}- ${firstKey}:\n${toSimpleYaml(firstVal, indent + 4)}`
            : `${pad}- ${firstKey}: ${yamlScalar(firstVal)}`
          const rest = entries.slice(1).map(([k, v]) =>
            v && typeof v === 'object'
              ? `${pad}  ${k}:\n${toSimpleYaml(v, indent + 4)}`
              : `${pad}  ${k}: ${yamlScalar(v)}`,
          )
          return [firstRendered, ...rest].join('\n')
        }
        return `${pad}- ${yamlScalar(item)}`
      })
      .join('\n')
  }
  if (value && typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>).filter(([, v]) => v !== undefined && v !== null && v !== '')
    if (!entries.length) return '{}'
    return entries
      .map(([k, v]) =>
        v && typeof v === 'object'
          ? `${pad}${k}:\n${toSimpleYaml(v, indent + 2)}`
          : `${pad}${k}: ${yamlScalar(v)}`,
      )
      .join('\n')
  }
  return `${pad}${yamlScalar(value)}`
}

function fallbackYamlFromSpec(spec: OntologySpec): string {
  return toSimpleYaml(spec) + '\n'
}

function syncDraftFromResponse(rec: OntologyVersionRecord | null, specYaml?: string) {
  if (!rec) {
    serverSpecYaml.value = ''
    specYamlDraft.value = ''
    return
  }
  const text = (specYaml && specYaml.trim()) ? specYaml : fallbackYamlFromSpec(rec.spec)
  serverSpecYaml.value = text
  specYamlDraft.value = text
}

function resetYamlDraft() {
  specYamlDraft.value = serverSpecYaml.value
}

function computeLocalVariantSummary(rec: OntologyVersionRecord | null): OntologyVariantSummary | null {
  if (!rec) return null
  const cFamilies = new Set(rec.spec.concepts.map(c => c.original_type || stripVariant(c.name)))
  const rFamilies = new Set(rec.spec.relations.map(r => r.original_type || stripVariant(r.name)))
  const variantConcepts = rec.spec.concepts.filter(c => Boolean(c.original_type) || stripVariant(c.name) !== c.name).length
  const variantRelations = rec.spec.relations.filter(r => Boolean(r.original_type) || stripVariant(r.name) !== r.name).length
  return {
    variant_concepts: variantConcepts,
    canonical_concept_families: cFamilies.size,
    variant_relations: variantRelations,
    canonical_relation_families: rFamilies.size,
  }
}

function formatMappingColumns(m: Record<string, unknown>): string {
  if (m.target_kind === 'metadata_column' && m.column) return `列：${String(m.column)}`
  if (m.target_kind === 'relation') {
    const src = Array.isArray(m.source_key_columns) ? m.source_key_columns.join(', ') : ''
    const tgt = Array.isArray(m.target_key_columns) ? m.target_key_columns.join(', ') : ''
    return `${src || '—'} → ${tgt || '—'}`
  }
  const keys = Array.isArray(m.key_columns) ? m.key_columns.join(', ') : ''
  const label = m.label_column ? ` · 标签:${String(m.label_column)}` : ''
  const propMap = m.properties_map && typeof m.properties_map === 'object' ? Object.keys(m.properties_map as Record<string, unknown>).length : 0
  const propText = propMap > 0 ? ` · ${propMap} 个属性列` : ''
  return `键：${keys || '—'}${label}${propText}`
}

function formatDiagnostic(d: { code: string; path?: Array<string | number>; detail?: string; message?: string }): string {
  const parts = [d.code]
  if (d.path?.length) parts.push(d.path.join(' / '))
  if (d.detail) parts.push(d.detail)
  else if (d.message) parts.push(d.message)
  return parts.join(' · ')
}

async function jumpToYamlConcept(conceptName: string) {
  viewMode.value = 'yaml'
  await nextTick()
  const el = yamlTextarea.value
  if (!el) return
  const needle = `name: ${conceptName}`
  const idx = specYamlDraft.value.indexOf(needle)
  el.focus()
  if (idx >= 0) {
    el.setSelectionRange(idx, idx + needle.length)
  }
}

async function loadOntology(versionId?: string) {
  const epoch = ++loadEpoch
  loadController?.abort()
  loadController = new AbortController()
  loading.value = true
  panelError.value = ''
  const query = versionId ? `?${new URLSearchParams({ version: versionId })}` : ''
  try {
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology${query}`, {
      signal: loadController.signal,
    })
    if (epoch !== loadEpoch) return
    record.value = data.ontology
    versions.value = data.versions || []
    selectedVersionId.value = data.ontology?.version_id || ''
    variantSummary.value = data.variant_summary ?? computeLocalVariantSummary(data.ontology)
    derivedStats.value = data.derived_stats ?? null
    pitfallsReport.value = data.pitfalls ?? null
    syncDraftFromResponse(data.ontology, data.spec_yaml)
  } catch (exception) {
    if (epoch !== loadEpoch) return
    if (exception instanceof ApiError && exception.code === 'request_cancelled') return
    panelError.value = exception instanceof Error ? exception.message : '读取本体模型失败，请重试。'
  } finally {
    if (epoch === loadEpoch) loading.value = false
  }
}

function selectVersion(event: Event) {
  const vid = (event.target as HTMLSelectElement).value
  if (vid && vid !== record.value?.version_id) {
    lastMaterialization.value = null
    lastConsolidation.value = null
    exportResult.value = null
    void loadOntology(vid)
  }
}

function applyMutationResponse(data: OntologyResponse, defaultNotice: string) {
  const rev = responseRevision(data)
  if (rev) emit('revision', rev)
  record.value = data.ontology
  versions.value = data.versions || []
  selectedVersionId.value = data.ontology?.version_id || ''
  variantSummary.value = data.variant_summary ?? computeLocalVariantSummary(data.ontology)
  if (data.derived_stats !== undefined) derivedStats.value = data.derived_stats
  if (data.pitfalls !== undefined) pitfallsReport.value = data.pitfalls
  lastConsolidation.value = data.consolidation ?? null
  syncDraftFromResponse(data.ontology, data.spec_yaml)
  if (data.materialization) {
    lastMaterialization.value = data.materialization
    if (data.materialization.passed) {
      notice.value = `本体 ${data.materialization.version_id} 已写入后端本体表并完成零 LLM 重物化（派生节点 ${data.materialization.nodes} · 关系 ${data.materialization.edges}）`
      emit('materialized', rev)
    } else {
      notice.value = ''
    }
  } else {
    lastMaterialization.value = null
    notice.value = defaultNotice
  }
}

async function saveEditedYaml() {
  panelError.value = ''
  notice.value = ''
  if (!specYamlDraft.value.trim()) {
    panelError.value = '本体 YAML 内容不能为空。'
    return
  }
  mutating.value = true
  try {
    await ensureSession(props.projectId)
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology`, {
      method: 'PUT',
      headers: revisionHeaders(),
      body: json({
        spec_yaml: specYamlDraft.value,
        auto_materialize: autoMaterialize.value,
        activate: !autoMaterialize.value && activateWithoutMaterialize.value,
        parent_version_id: record.value?.version_id || null,
      }),
    })
    const savedId = data.ontology?.version_id || ''
    const statusText = data.ontology?.status === 'active'
      ? `已将 YAML 回写至关系型本体表并激活版本 ${savedId}`
      : `已将 YAML 回写至关系型本体表，生成草稿版本 ${savedId}`
    applyMutationResponse(data, statusText)
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '保存本体 YAML 失败，请重试。'
  } finally {
    mutating.value = false
  }
}

async function consolidateVariants() {
  if (!record.value) return
  panelError.value = ''
  notice.value = ''
  mutating.value = true
  try {
    await ensureSession(props.projectId)
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology/consolidate-variants`, {
      method: 'POST',
      headers: revisionHeaders(),
      body: json({
        version_id: record.value.version_id,
        auto_materialize: false,
        activate: false,
      }),
    })
    const c = data.consolidation
    const msg = c
      ? `已生成合并清理草稿 ${data.ontology?.version_id || ''}：概念 ${c.concepts_before} → ${c.concepts_after}，关系 ${c.relations_before} → ${c.relations_after}（请在拓扑图或 YAML 中复核后物化）`
      : `已生成合并清理草稿 ${data.ontology?.version_id || ''}`
    applyMutationResponse(data, msg)
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '合并同名变体失败，请重试。'
  } finally {
    mutating.value = false
  }
}

async function triggerMaterialize() {
  if (!record.value) return
  panelError.value = ''
  notice.value = ''
  mutating.value = true
  try {
    await ensureSession(props.projectId)
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology/materialize`, {
      method: 'POST',
      headers: revisionHeaders(),
      body: json({
        version_id: record.value.version_id,
        activate: true,
      }),
    })
    applyMutationResponse(data, '已触发零 LLM 重新物化')
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '重新物化失败，请重试。'
  } finally {
    mutating.value = false
  }
}

async function activateSelectedVersion(rematerialize: boolean) {
  if (!record.value) return
  panelError.value = ''
  notice.value = ''
  mutating.value = true
  try {
    await ensureSession(props.projectId)
    const vid = encodeURIComponent(record.value.version_id)
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology/versions/${vid}/activate`, {
      method: 'POST',
      headers: revisionHeaders(),
      body: json({ rematerialize }),
    })
    applyMutationResponse(data, `已将本体版本 ${record.value.version_id} 切换为当前激活版本`)
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '切换激活版本失败，请重试。'
  } finally {
    mutating.value = false
  }
}

async function exportOntology(format: 'yaml' | 'ossie' | 'owl_turtle' | 'owl_jsonld') {
  panelError.value = ''
  copiedExport.value = false
  exporting.value = true
  try {
    const params = new URLSearchParams({ format })
    if (record.value?.version_id) params.set('version', record.value.version_id)
    const data = await request<OntologyExportResponse>(`${projectPath(props.projectId)}/ontology/export?${params}`)
    exportResult.value = data
    if (data.files) {
      const keys = Object.keys(data.files)
      activeOssieFile.value = keys.includes('ontology.yaml') ? 'ontology.yaml' : (keys[0] || '')
    }
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '导出本体失败，请重试。'
  } finally {
    exporting.value = false
  }
}

const exportText = computed(() => {
  if (!exportResult.value) return ''
  if (exportResult.value.files) return exportResult.value.files[activeOssieFile.value] || ''
  return exportResult.value.content || ''
})

async function copyExportText() {
  if (!exportText.value) return
  try {
    await navigator.clipboard?.writeText(exportText.value)
    copiedExport.value = true
  } catch { /* clipboard optional in restricted browsers */ }
}

async function importOntologySpec() {
  panelError.value = ''
  notice.value = ''
  const payload: Record<string, unknown> = {
    format: importFormat.value,
    auto_materialize: importAutoMaterialize.value,
  }
  if (importName.value.trim()) payload.name = importName.value.trim()
  if (importFormat.value === 'ossie') {
    if (!importOntologyYaml.value.trim()) {
      panelError.value = '请粘贴 Apache Ossie 的 ontology.yaml 内容。'
      return
    }
    payload.ontology_yaml = importOntologyYaml.value
    if (importMappingYaml.value.trim()) payload.mapping_yaml = importMappingYaml.value
    if (importModelYaml.value.trim()) payload.model_yaml = importModelYaml.value
  } else {
    if (!importOwlContent.value.trim()) {
      panelError.value = '请粘贴 OWL 2（Turtle 或 JSON-LD）文档内容。'
      return
    }
    payload.content = importOwlContent.value
  }
  mutating.value = true
  try {
    await ensureSession(props.projectId)
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology/import`, {
      method: 'POST',
      headers: revisionHeaders(),
      body: json(payload),
    })
    applyMutationResponse(data, `已导入并创建本体版本 ${data.ontology?.version_id || ''}`)
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '导入本体失败，请检查文档格式。'
  } finally {
    mutating.value = false
  }
}

async function runAgentRuntimePreview() {
  const q = previewQuery.value.trim()
  if (!q) {
    previewError.value = '请输入用于验证本体召回与双路扩展的查询语句。'
    return
  }
  previewError.value = ''
  previewLoading.value = true
  ontologyRecall.value = null
  dualContext.value = null
  tableSchemas.value = null
  try {
    const ontRes = await request<OntologyRetrieveResponse>(`${projectPath(props.projectId)}/ontology/retrieve`, {
      method: 'POST',
      body: json({
        query: q,
        version: record.value?.version_id || null,
        top_k_concepts: 8,
        max_hops: 1,
        include_mappings: true,
      }),
    })
    ontologyRecall.value = ontRes

    const [dualRes, schemaRes] = await Promise.all([
      request<DualContextResponse>(`${projectPath(props.projectId)}/retrieval/dual-context`, {
        method: 'POST',
        body: json({
          query: q,
          ontology_version: ontRes.ontology_version,
          meta_paths: ontRes.meta_paths,
          hops: 2,
          limit: 24,
          semantic_top_k: 8,
          cooccurrence_top_k: 8,
          method: 'hybrid',
        }),
      }),
      ontRes.referenced_tables.length
        ? request<TableSchemaResponse>(`${projectPath(props.projectId)}/schema/tables`, {
            method: 'POST',
            body: json({
              tables: ontRes.referenced_tables,
              include_ontology_bindings: true,
              include_documents: true,
              ontology_version: ontRes.ontology_version,
            }),
          })
        : Promise.resolve<TableSchemaResponse>({ tables: [] }),
    ])
    dualContext.value = dualRes
    tableSchemas.value = schemaRes
  } catch (exception) {
    previewError.value = exception instanceof Error ? exception.message : '运行本体与双路召回预览失败。'
  } finally {
    previewLoading.value = false
  }
}

watch(() => props.projectId, () => {
  lastMaterialization.value = null
  lastConsolidation.value = null
  exportResult.value = null
  ontologyRecall.value = null
  dualContext.value = null
  tableSchemas.value = null
  notice.value = ''
  void loadOntology()
}, { immediate: true })

onUnmounted(() => {
  loadEpoch++
  loadController?.abort()
})
</script>

<template>
  <div class="ontology-panel">
    <div class="intro">
      <div>
        <div class="ontology-heading">
          <h2>统一本体模型（Ontology Layer）</h2>
          <span v-if="record" class="badge" :class="statusBadge(record.status).tone">
            {{ record.version_id }} · {{ statusBadge(record.status).text }}
          </span>
          <span v-if="record" class="badge">{{ originLabels[record.origin] || record.origin }}</span>
        </div>
        <p class="field-hint">
          本体层定义业务概念、中文名称、语义关系与物理表列映射，所有实例节点均由本体连接数据源派生；支持交互式拓扑浏览、YAML 直接编辑回写关系型本体表，以及零 LLM 确定性重物化。
        </p>
      </div>
      <div class="actions">
        <button class="btn" :disabled="loading || mutating" @click="loadOntology(selectedVersionId || undefined)">刷新本体</button>
        <button
          v-if="record && !isViewingActive"
          class="btn"
          :disabled="locked"
          @click="activateSelectedVersion(false)"
        >仅激活此版本</button>
        <button
          v-if="record && !isViewingActive"
          class="btn"
          :disabled="locked"
          @click="activateSelectedVersion(true)"
        >激活并重物化</button>
        <button
          v-if="record"
          class="btn primary"
          :disabled="locked"
          @click="triggerMaterialize"
        >{{ mutating ? '执行中…' : '重新物化（零 LLM）' }}</button>
      </div>
    </div>

    <p v-if="panelError" class="note amber" role="alert">{{ panelError }}</p>
    <p v-if="notice" class="note green-note" role="status">{{ notice }}</p>

    <section
      v-if="lastMaterialization"
      class="panel materialization-banner"
      :class="{ failed: !lastMaterialization.passed }"
      :role="lastMaterialization.passed ? 'status' : 'alert'"
    >
      <div class="panel-head">
        <h2>{{ lastMaterialization.passed ? '零 LLM 重物化发布成功' : '重物化校验未通过（Fail-Closed 已保护原图）' }}</h2>
        <span class="badge" :class="lastMaterialization.passed ? 'green' : 'red'">
          {{ lastMaterialization.version_id }} · LLM 调用 {{ lastMaterialization.llm_calls }} 次
        </span>
      </div>
      <div class="panel-body">
        <p v-if="lastMaterialization.passed" class="note">
          已发布图谱版本 <strong class="mono">{{ lastMaterialization.graph_version || '当前发布' }}</strong> ·
          派生节点 <strong>{{ lastMaterialization.nodes }}</strong> 个 · 派生关系 <strong>{{ lastMaterialization.edges }}</strong> 条。
        </p>
        <p v-else class="note amber">
          新本体版本 <strong class="mono">{{ lastMaterialization.version_id }}</strong> 未通过数据与约束校验，系统已执行 Fail-Closed 保护：
          当前激活本体 <strong class="mono">{{ lastMaterialization.active_version_id || activeVersion?.version_id || '保持原状' }}</strong>
          与线上已发布图谱均未被覆盖。
        </p>
        <ul v-if="lastMaterialization.diagnostics?.length" class="diagnostic-list" aria-label="物化校验诊断">
          <li v-for="(diag, index) in lastMaterialization.diagnostics" :key="index" class="mono">
            {{ formatDiagnostic(diag) }}
          </li>
        </ul>
        <div
          v-if="lastMaterialization.identity_contract_diff && Object.keys(lastMaterialization.identity_contract_diff).length"
          class="contract-diff"
        >
          <p class="field-hint">
            身份契约变更检查：
            <strong v-if="lastMaterialization.identity_contract_diff.has_breaking_changes">存在破坏性身份变更</strong>
            <span v-else>无破坏性身份契约变更</span>
            <template v-if="lastMaterialization.identity_contract_diff.added_concepts?.length">
              · 新增概念：{{ lastMaterialization.identity_contract_diff.added_concepts.join('、') }}
            </template>
            <template v-if="lastMaterialization.identity_contract_diff.removed_concepts?.length">
              · 移除概念：{{ lastMaterialization.identity_contract_diff.removed_concepts.join('、') }}
            </template>
          </p>
        </div>
      </div>
    </section>

    <p v-if="loading && !record" class="note" role="status">正在读取项目本体模型…</p>

    <section v-else-if="!record" class="panel">
      <div class="panel-body empty-state">
        <h3>尚未生成或导入本体模型</h3>
        <p>完成一次业务图谱抽取后会自动捕获首个版本（ont_v1），也可以在下方直接导入 Apache Ossie 或 OWL 2 本体文件。</p>
      </div>
    </section>

    <template v-else>
      <section class="panel">
        <div class="panel-head">
          <h2>版本与两层总览</h2>
          <label class="version-picker">
            <span>选择本体版本</span>
            <select aria-label="选择本体版本" :value="selectedVersionId" :disabled="loading || mutating" @change="selectVersion">
              <option v-for="ver in versions" :key="ver.version_id" :value="ver.version_id">
                {{ ver.version_id }} · {{ statusBadge(ver.status).text }} · {{ originLabels[ver.origin] || ver.origin }}
                ({{ ver.concept_count }}概念 / {{ ver.relation_count }}关系 / {{ ver.mapping_count }}映射)
              </option>
            </select>
          </label>
        </div>
        <div class="panel-body">
          <div class="ontology-metrics">
            <div><small>本体名称</small><strong>{{ record.spec.name }}</strong></div>
            <div>
              <small>本体概念</small>
              <strong>{{ record.spec.concepts.length }}</strong>
              <span v-if="variantSummary && variantSummary.variant_concepts > 0" class="metric-sub">
                {{ variantSummary.canonical_concept_families }} 个主家族 · {{ variantSummary.variant_concepts }} 变体
              </span>
            </div>
            <div>
              <small>本体关系</small>
              <strong>{{ record.spec.relations.length }}</strong>
              <span v-if="variantSummary && variantSummary.variant_relations > 0" class="metric-sub">
                {{ variantSummary.canonical_relation_families }} 个主家族 · {{ variantSummary.variant_relations }} 变体
              </span>
            </div>
            <div><small>物理表列映射</small><strong>{{ record.spec.mappings.length }}</strong></div>
            <div><small>约束规则</small><strong>{{ record.spec.rules?.length || 0 }}</strong></div>
            <div>
              <small>派生实例图谱</small>
              <strong v-if="derivedStats && (derivedStats.total_nodes > 0 || derivedStats.total_edges > 0)">
                {{ derivedStats.total_nodes.toLocaleString() }} 节点 / {{ derivedStats.total_edges.toLocaleString() }} 边
              </strong>
              <strong v-else class="mono">{{ record.materialized_graph_version || '未物化' }}</strong>
            </div>
          </div>

          <div v-if="hasVariantExplosion && variantSummary" class="variant-alert" role="status">
            <div>
              <strong>检测到同名定义变体分裂</strong>
              <p class="field-hint">
                当前本体包含 <strong>{{ variantSummary.variant_concepts }}</strong> 个概念变体与
                <strong>{{ variantSummary.variant_relations }}</strong> 个关系变体（可归并为
                {{ variantSummary.canonical_concept_families }} 个概念家族 / {{ variantSummary.canonical_relation_families }} 个关系家族）。
                这通常由工作流中多个并行节点重复抽取同一批物理表或存在定义契约差异导致。
              </p>
            </div>
            <button class="btn small" :disabled="locked" @click="consolidateVariants">
              合并同名变体（生成清理草稿）
            </button>
          </div>

          <div v-if="pitfallsReport" class="pitfalls-bar" :class="pitfallsReport.summary.health" data-testid="ontology-pitfalls-panel">
            <details :open="pitfallsReport.summary.errors > 0">
              <summary class="pitfalls-summary">
                <span>
                  <strong>本体自动体检</strong>
                  <span v-if="pitfallsReport.summary.total === 0" class="badge green">结构健康 · 0 项异常</span>
                  <template v-else>
                    <span v-if="pitfallsReport.summary.errors > 0" class="badge red">{{ pitfallsReport.summary.errors }} 项错误</span>
                    <span v-if="pitfallsReport.summary.warnings > 0" class="badge amber">{{ pitfallsReport.summary.warnings }} 项警告</span>
                    <span v-if="pitfallsReport.summary.infos > 0" class="badge">{{ pitfallsReport.summary.infos }} 项提示</span>
                  </template>
                </span>
                <span class="field-hint">
                  {{ pitfallsReport.summary.total ? '点击展开坏味道明细（P01–P08）' : '已自动通过 8 项本体结构与实证坏味道检查' }}
                </span>
              </summary>
              <ul v-if="pitfallsReport.pitfalls.length" class="pitfalls-list">
                <li v-for="(pf, idx) in pitfallsReport.pitfalls" :key="`${pf.code}-${idx}`" class="pitfall-item">
                  <div class="pitfall-head">
                    <span class="badge" :class="pf.severity === 'error' ? 'red' : pf.severity === 'warning' ? 'amber' : ''">{{ pf.code }}</span>
                    <strong>{{ pf.title }}</strong>
                    <button
                      v-if="pf.targets.length"
                      class="text-button"
                      type="button"
                      @click="jumpToYamlConcept(pf.targets[0]!)"
                    >在 YAML 中定位</button>
                  </div>
                  <p class="field-hint">{{ pf.detail }}</p>
                  <p class="field-hint">建议：{{ pf.recommendation }}</p>
                </li>
              </ul>
            </details>
          </div>

          <p v-if="record.spec.description || record.spec.purpose" class="field-hint">
            {{ record.spec.description || record.spec.purpose }}
          </p>
          <p class="field-hint mono">
            Digest: {{ record.ontology_digest.slice(0, 16) }} · 创建时间：{{ record.created_at }}
            <template v-if="record.parent_version_id"> · 父版本：{{ record.parent_version_id }}</template>
            <template v-if="record.materialized_graph_version"> · 绑定图谱：{{ record.materialized_graph_version }}</template>
          </p>
          <div v-if="record.diagnostics?.length" class="note amber">
            <strong>历史校验诊断（{{ record.diagnostics.length }} 条）</strong>
            <ul class="diagnostic-list">
              <li v-for="(diag, index) in record.diagnostics" :key="index" class="mono">{{ formatDiagnostic(diag) }}</li>
            </ul>
          </div>
        </div>
      </section>

      <!-- 3-Mode Ontology Workspace Switcher -->
      <section class="panel">
        <div class="panel-head workspace-head">
          <div class="mode-tabs" role="tablist" aria-label="本体视图切换">
            <button
              role="tab"
              :aria-selected="viewMode === 'graph'"
              class="mode-tab"
              :class="{ active: viewMode === 'graph' }"
              @click="viewMode = 'graph'"
            >本体拓扑图</button>
            <button
              role="tab"
              :aria-selected="viewMode === 'yaml'"
              class="mode-tab"
              :class="{ active: viewMode === 'yaml' }"
              @click="viewMode = 'yaml'"
            >YAML 编辑</button>
            <button
              role="tab"
              :aria-selected="viewMode === 'catalog'"
              class="mode-tab"
              :class="{ active: viewMode === 'catalog' }"
              @click="viewMode = 'catalog'"
            >结构清单（{{ record.spec.concepts.length }} / {{ record.spec.relations.length }}）</button>
          </div>
          <span v-if="viewMode === 'graph'" class="field-hint">点击任意概念卡片查看属性槽位、关联关系与物理表映射</span>
          <span v-else-if="viewMode === 'yaml'" class="badge">YAML 保存后原子回写至 6 张关系型本体表</span>
          <span v-else class="field-hint">展示中文业务名称、技术标识与派生实例统计</span>
        </div>

        <!-- Mode 1: Interactive Ontology Topology Graph -->
        <div v-if="viewMode === 'graph'" class="panel-body">
          <OntologyGraph
            :spec="record.spec"
            :derived-stats="derivedStats"
            @edit-concept="jumpToYamlConcept"
          />
        </div>

        <!-- Mode 2: Structured Tables (with Chinese display names & derived counts) -->
        <div v-else-if="viewMode === 'catalog'" class="panel-body catalog-stack">
          <div>
            <h3 class="sub-heading">概念与属性定义（{{ record.spec.concepts.length }}）</h3>
            <div v-if="record.spec.concepts.length" class="table-scroll">
              <table aria-label="本体概念列表">
                <thead>
                  <tr>
                    <th>中文名称 / 技术标识</th>
                    <th>身份键</th>
                    <th>派生实例</th>
                    <th>继承 / 别名</th>
                    <th>属性槽位</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="concept in record.spec.concepts" :key="concept.name">
                    <td>
                      <div class="name-cell">
                        <strong>{{ conceptDisplay(concept) }}</strong>
                        <span class="badge">{{ concept.kind || 'entity' }}</span>
                      </div>
                      <div class="field-hint mono">{{ concept.name }}</div>
                      <div v-if="concept.identity_domain" class="field-hint mono">域：{{ concept.identity_domain }}</div>
                    </td>
                    <td class="mono">{{ concept.key_names?.join(', ') || '—' }}</td>
                    <td>
                      <span
                        v-if="derivedStats?.entity_counts?.[concept.name]"
                        class="badge blue"
                      >{{ derivedStats.entity_counts[concept.name] }}</span>
                      <span v-else class="muted">0</span>
                    </td>
                    <td>
                      <div v-if="concept.extends?.length">继承：{{ concept.extends.join('、') }}</div>
                      <div v-if="concept.surface_names?.length" class="field-hint">别名：{{ concept.surface_names.join('、') }}</div>
                      <span v-if="!concept.extends?.length && !concept.surface_names?.length">—</span>
                    </td>
                    <td>
                      <span v-if="!concept.properties?.length">—</span>
                      <ul v-else class="prop-list">
                        <li v-for="prop in concept.properties" :key="prop.name">
                          <strong>{{ prop.display_name || prop.name }}</strong>
                          <span class="mono muted"> {{ prop.name }} ({{ prop.datatype || 'String' }})</span>
                          <span v-if="prop.is_label" class="badge blue">标签</span>
                        </li>
                      </ul>
                    </td>
                    <td>{{ concept.description || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="field-hint">暂无概念定义。</p>
          </div>

          <div>
            <h3 class="sub-heading">关系定义（{{ record.spec.relations.length }}）</h3>
            <div v-if="record.spec.relations.length" class="table-scroll">
              <table aria-label="本体关系列表">
                <thead>
                  <tr>
                    <th>关系名 / 标识</th>
                    <th>方向（源概念 → 目标概念）</th>
                    <th>语义角色 / 基数</th>
                    <th>派生边数</th>
                    <th>逻辑特征</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="rel in record.spec.relations" :key="rel.name">
                    <td>
                      <strong>{{ relationDisplay(rel) }}</strong>
                      <div class="field-hint mono">{{ rel.name }}</div>
                    </td>
                    <td>
                      <strong>{{ conceptDisplayMap.get(rel.source_concept) || rel.source_concept }}</strong>
                      →
                      <strong>{{ conceptDisplayMap.get(rel.target_concept) || rel.target_concept }}</strong>
                    </td>
                    <td>
                      <span class="badge">{{ roleLabels[rel.relation_role || 'auto'] || rel.relation_role }}</span>
                      <span v-if="rel.multiplicity" class="muted"> · {{ rel.multiplicity }}</span>
                    </td>
                    <td>
                      <span
                        v-if="derivedStats?.relation_counts?.[rel.name]"
                        class="badge blue"
                      >{{ derivedStats.relation_counts[rel.name] }}</span>
                      <span v-else class="muted">0</span>
                    </td>
                    <td>
                      <span v-if="rel.acyclic" class="badge">无环</span>
                      <span v-if="rel.is_transitive" class="badge">传递</span>
                      <span v-if="rel.is_symmetric" class="badge">对称</span>
                      <span v-if="rel.inverse_of" class="badge">逆:{{ rel.inverse_of }}</span>
                      <span v-if="!rel.acyclic && !rel.is_transitive && !rel.is_symmetric && !rel.inverse_of">—</span>
                    </td>
                    <td>{{ rel.description || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="field-hint">暂无关系定义。</p>
          </div>

          <div>
            <h3 class="sub-heading">物理表与列映射（{{ record.spec.mappings.length }}）</h3>
            <div v-if="record.spec.mappings.length" class="table-scroll">
              <table aria-label="物理映射列表">
                <thead>
                  <tr>
                    <th>映射目标</th>
                    <th>类型</th>
                    <th>物理数据表</th>
                    <th>列绑定详情</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="(mapping, index) in record.spec.mappings" :key="mapping.mapping_id || index">
                    <td>
                      <strong>{{ targetDisplayLabel(mapping.target_kind, mapping.target_id) }}</strong>
                      <div class="field-hint mono">{{ mapping.target_id }}</div>
                    </td>
                    <td><span class="badge">{{ mapping.target_kind }}</span></td>
                    <td class="mono">{{ mapping.source_id }}:{{ mapping.schema }}.{{ mapping.table }}</td>
                    <td class="mono">{{ formatMappingColumns(mapping) }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
            <p v-else class="field-hint">暂无物理表映射（纯概念本体可导入后补充映射再物化）。</p>
          </div>

          <div v-if="record.spec.rules?.length">
            <h3 class="sub-heading">约束与规则（{{ record.spec.rules.length }}）</h3>
            <div class="table-scroll">
              <table aria-label="本体规则列表">
                <thead>
                  <tr><th>规则名</th><th>种类</th><th>适用目标</th><th>表达式</th><th>说明</th></tr>
                </thead>
                <tbody>
                  <tr v-for="(rule, index) in record.spec.rules" :key="rule.rule_id || index">
                    <td><strong>{{ rule.name }}</strong></td>
                    <td><span class="badge">{{ rule.rule_kind }}</span></td>
                    <td class="mono">{{ rule.target_id || '全局' }}</td>
                    <td class="mono">{{ rule.expression }}</td>
                    <td>{{ rule.description || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>
        </div>

        <!-- Mode 3: YAML-First Editor (writes atomically back to 6 relational SQLite tables) -->
        <div v-else class="panel-body">
          <p class="field-hint">
            支持业界标准的 YAML 格式直接编辑本体概念（含中文 <code>display_name</code>）、关系、属性与物理表列映射。
            保存后后端会解析校验该 YAML 并原子回写到 6 张关系型本体表，生成新的不可变版本（例如 <span class="mono">ont_v2</span>）；开启自动重物化将零 LLM 确定性重建实例图谱，校验失败自动 Fail-Closed 保护原激活版本。
          </p>
          <label class="sr-only" for="ontology-spec-editor">本体 YAML 定义</label>
          <textarea
            id="ontology-spec-editor"
            ref="yamlTextarea"
            v-model="specYamlDraft"
            class="code-editor ontology-editor"
            :disabled="locked"
            spellcheck="false"
          />
          <div class="yaml-footer">
            <div class="yaml-options">
              <label class="checkbox-line">
                <input v-model="autoMaterialize" type="checkbox" :disabled="locked" />
                保存后自动重新物化（零 LLM）
              </label>
              <label v-if="!autoMaterialize" class="checkbox-line">
                <input v-model="activateWithoutMaterialize" type="checkbox" :disabled="locked" />
                保存后立即激活此本体版本（立即生效中文名与拓扑，不重跑数据源）
              </label>
            </div>
            <div class="actions">
              <button class="btn" :disabled="locked" @click="resetYamlDraft">重置为当前版本</button>
              <button class="btn primary" :disabled="locked" @click="saveEditedYaml">
                {{ mutating ? '保存中…' : '保存新版本' }}
              </button>
            </div>
          </div>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <h2>标准协议导出（YAML / Apache Ossie / OWL 2）</h2>
          <div class="actions">
            <button class="btn small" :disabled="exporting" @click="exportOntology('yaml')">导出本体 YAML</button>
            <button class="btn small" :disabled="exporting" @click="exportOntology('ossie')">导出 Apache Ossie (3 YAML)</button>
            <button class="btn small" :disabled="exporting" @click="exportOntology('owl_turtle')">导出 OWL 2 (Turtle)</button>
            <button class="btn small" :disabled="exporting" @click="exportOntology('owl_jsonld')">导出 OWL 2 (JSON-LD)</button>
          </div>
        </div>
        <div v-if="exportResult" class="panel-body">
          <div class="export-toolbar">
            <div v-if="exportResult.files" class="actions">
              <button
                v-for="fname in Object.keys(exportResult.files)"
                :key="fname"
                class="btn small"
                :class="{ primary: activeOssieFile === fname }"
                @click="activeOssieFile = fname; copiedExport = false"
              >{{ fname }}</button>
            </div>
            <span v-else class="badge">{{ exportResult.format }} · {{ exportResult.version_id }}</span>
            <button class="btn small" @click="copyExportText">{{ copiedExport ? '已复制' : '复制内容' }}</button>
          </div>
          <pre class="code export-preview" data-testid="ontology-export-preview">{{ exportText }}</pre>
        </div>
      </section>

      <details class="panel">
        <summary class="panel-head clickable-summary">
          <h2>Agent 运行时双路召回与表 Schema 联调预览</h2>
          <span class="badge">Ossie 切片 + 结构化证据 / 语义线索分离</span>
        </summary>
        <div class="panel-body">
          <p class="field-hint">
            模拟外部 Agent 调用 Runtime MCP 的完整三步链路：① 本体召回（Apache Ossie 切片与元路径）→ ② 双路图谱召回（确认事实与语义线索严格隔离）→ ③ 物理表全量授权 Schema（含未物化度量/时间列与反向本体绑定）。
          </p>
          <div class="preview-search-bar">
            <label class="sr-only" for="ontology-runtime-query">Agent 测试问题</label>
            <input
              id="ontology-runtime-query"
              v-model="previewQuery"
              placeholder="输入业务问题，例如：KPI 指标 营收 分布"
              :disabled="previewLoading"
              @keyup.enter="runAgentRuntimePreview"
            />
            <button class="btn primary" :disabled="previewLoading" @click="runAgentRuntimePreview">
              {{ previewLoading ? '召回中…' : '试跑本体 + 双路召回' }}
            </button>
          </div>
          <p v-if="previewError" class="note amber" role="alert">{{ previewError }}</p>

          <div v-if="ontologyRecall" class="preview-grid">
            <section class="sub-card">
              <h3>① 本体切片与元路径（{{ ontologyRecall.ontology_slice.format }}）</h3>
              <p class="field-hint">
                命中概念 {{ ontologyRecall.ontology_slice.concepts.length }} 个 ·
                元路径 {{ ontologyRecall.meta_paths.length }} 条 ·
                关联物理表 {{ ontologyRecall.referenced_tables.length }} 张
              </p>
              <ul v-if="ontologyRecall.meta_paths.length" class="compact-list">
                <li v-for="(mp, idx) in ontologyRecall.meta_paths" :key="idx" class="mono">
                  {{ mp.source_concept }} —[{{ mp.relation }}]→ {{ mp.target_concept }}
                </li>
              </ul>
              <TechnicalDetails :value="ontologyRecall.ontology_slice" title="查看 Apache Ossie 裁剪切片" />
            </section>

            <section v-if="dualContext" class="sub-card">
              <h3>②-A 结构化图谱证据（Confirmed Graph Facts）</h3>
              <p class="field-hint">
                协议：{{ dualContext.format }} · 确认节点 {{ dualContext.structural_evidence.nodes.length }} 个 ·
                确认关系 {{ dualContext.structural_evidence.edges.length }} 条
              </p>
              <ul v-if="dualContext.structural_evidence.nodes.length" class="compact-list">
                <li v-for="n in dualContext.structural_evidence.nodes" :key="n.id">
                  <strong>{{ n.display_name || n.id }}</strong>
                  <span v-if="n.kind" class="badge">{{ n.kind }}</span>
                </li>
              </ul>
              <p v-else class="field-hint">当前查询未命中已确认实例节点。</p>
            </section>

            <section v-if="dualContext" class="sub-card clue-card">
              <h3>②-B 语义扩展与共现线索（非确认边 · semantic_clue）</h3>
              <p class="field-hint">{{ dualContext.semantic_expansions.notice }}</p>
              <p class="field-hint">
                向量近邻 {{ dualContext.semantic_expansions.counts.vector_neighbor }} 条 ·
                同表/同文档共现 {{ dualContext.semantic_expansions.counts.co_occurrence }} 条
              </p>
              <ul v-if="dualContext.semantic_expansions.clues.length" class="compact-list">
                <li v-for="clue in dualContext.semantic_expansions.clues" :key="clue.node_id">
                  <strong>{{ clue.display_name || clue.node_id }}</strong>
                  <span class="badge amber">{{ clue.evidence_level }}</span>
                  <span class="badge">{{ clue.expansion_channel }}</span>
                </li>
              </ul>
              <p v-else class="field-hint">无额外语义扩展线索。</p>
            </section>

            <section v-if="tableSchemas?.tables.length" class="sub-card">
              <h3>③ SQL 就绪物理表 Schema（{{ tableSchemas.tables.length }} 张表）</h3>
              <div v-for="tbl in tableSchemas.tables" :key="`${tbl.source_id}:${tbl.schema}.${tbl.table}`" class="schema-block">
                <p class="mono">
                  <strong>{{ tbl.source_id }}:{{ tbl.schema }}.{{ tbl.table }}</strong>
                  <span class="badge">{{ tbl.dialect }}</span>
                  <span class="badge" :class="tbl.fact_data_allowed ? 'green' : 'amber'">
                    {{ tbl.fact_data_allowed ? '允许只读 SQL' : '仅元数据' }}
                  </span>
                </p>
                <div class="table-scroll">
                  <table>
                    <thead><tr><th>列名</th><th>类型</th><th>本体反向绑定</th></tr></thead>
                    <tbody>
                      <tr v-for="col in tbl.columns" :key="col.name">
                        <td class="mono">{{ col.name }}</td>
                        <td class="mono">{{ col.data_type || 'unknown' }}</td>
                        <td>
                          <span v-if="!col.ontology_bindings?.length" class="muted">未物化列（可供 SQL 聚合/过滤）</span>
                          <span v-else class="mono">
                            {{ col.ontology_bindings.map(b => `${b.target_id}${b.role ? ':' + b.role : ''}`).join(', ') }}
                          </span>
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
              </div>
            </section>
          </div>
        </div>
      </details>
    </template>

    <details class="panel">
      <summary class="panel-head clickable-summary">
        <h2>导入外部本体（Apache Ossie / OWL 2）</h2>
        <span class="badge">生成新版本草稿</span>
      </summary>
      <div class="panel-body">
        <div class="two-fields">
          <div class="field">
            <label for="ontology-import-format">导入格式</label>
            <select id="ontology-import-format" v-model="importFormat" :disabled="locked">
              <option value="ossie">Apache Ossie (YAML)</option>
              <option value="owl_turtle">OWL 2 Turtle (.ttl)</option>
              <option value="owl_jsonld">OWL 2 JSON-LD (.jsonld)</option>
            </select>
          </div>
          <div class="field">
            <label for="ontology-import-name">本体名称（可选）</label>
            <input id="ontology-import-name" v-model="importName" :disabled="locked" placeholder="留空采用文档内置名称" />
          </div>
        </div>
        <template v-if="importFormat === 'ossie'">
          <div class="field">
            <label for="import-ossie-ontology">ontology.yaml（必填）</label>
            <textarea id="import-ossie-ontology" v-model="importOntologyYaml" class="code-editor short-editor" :disabled="locked" spellcheck="false" />
          </div>
          <div class="field">
            <label for="import-ossie-mapping">mapping.yaml（可选，包含物理表映射时支持直接物化）</label>
            <textarea id="import-ossie-mapping" v-model="importMappingYaml" class="code-editor short-editor" :disabled="locked" spellcheck="false" />
          </div>
          <div class="field">
            <label for="import-ossie-model">semantic_model.yaml（可选）</label>
            <textarea id="import-ossie-model" v-model="importModelYaml" class="code-editor short-editor" :disabled="locked" spellcheck="false" />
          </div>
        </template>
        <div v-else class="field">
          <label for="import-owl-content">OWL 2 文档内容</label>
          <textarea id="import-owl-content" v-model="importOwlContent" class="code-editor short-editor" :disabled="locked" spellcheck="false" />
        </div>
      </div>
      <div class="panel-footer">
        <label class="checkbox-line">
          <input v-model="importAutoMaterialize" type="checkbox" :disabled="locked" />
          包含物理映射时自动重物化
        </label>
        <button class="btn primary" :disabled="locked" @click="importOntologySpec">导入为新版本</button>
      </div>
    </details>
  </div>
</template>

<style scoped>
.ontology-panel { display: grid; gap: 16px; }
.ontology-heading { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.version-picker { display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--muted, #667085); }
.version-picker select { min-width: 260px; max-width: 100%; }
.ontology-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}
.ontology-metrics > div {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--line-subtle, #eef1f5);
  background: var(--surface-subtle, #fafbfc);
}
.ontology-metrics small { display: block; color: var(--muted, #667085); font-size: 11.5px; margin-bottom: 4px; }
.ontology-metrics strong { display: block; font-size: 15.5px; font-weight: 650; color: var(--ink-strong, #101828); font-variant-numeric: tabular-nums; }
.metric-sub { display: block; margin-top: 3px; font-size: 11px; color: #b45309; }
.variant-alert {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding: 12px 14px;
  margin-bottom: 12px;
  border-radius: 10px;
  border: 1px solid #fcd34d;
  background: #fffbeb;
  color: #92400e;
}
.variant-alert strong { font-size: 13px; }
.variant-alert .field-hint { margin: 4px 0 0; color: #78350f; }
.workspace-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.mode-tabs {
  display: inline-flex;
  padding: 3px;
  border-radius: 9px;
  background: #f1f5f9;
  border: 1px solid #e2e8f0;
  gap: 2px;
}
.mode-tab {
  padding: 6px 13px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: #475569;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.14s ease;
}
.mode-tab:hover { color: #0f172a; }
.mode-tab.active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}
.catalog-stack { display: grid; gap: 20px; }
.sub-heading { margin: 0 0 10px; font-size: 13.5px; font-weight: 650; color: var(--ink-strong, #101828); }
.name-cell { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.prop-list, .diagnostic-list, .compact-list { margin: 4px 0 0; padding-left: 18px; }
.prop-list li, .diagnostic-list li, .compact-list li { margin: 3px 0; }
.ontology-editor { min-height: 400px; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 12.5px; line-height: 1.55; }
.short-editor { min-height: 110px; }
.yaml-footer {
  margin-top: 12px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.yaml-options { display: grid; gap: 6px; }
.clickable-summary { cursor: pointer; list-style: none; }
.export-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin-bottom: 10px; }
.export-preview { max-height: 360px; overflow: auto; }
.preview-search-bar { display: flex; gap: 8px; align-items: center; margin: 10px 0 14px; }
.preview-search-bar input { flex: 1; }
.preview-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(360px, 100%), 1fr)); gap: 14px; }
.sub-card {
  border: 1px solid var(--line, #e4e7ec);
  border-radius: 10px;
  padding: 14px;
  background: var(--surface-subtle, #fafbfc);
}
.sub-card h3 { margin: 0 0 8px; font-size: 13.5px; color: var(--ink-strong, #101828); }
.clue-card { border-color: #fde68a; background: #fffdf5; }
.schema-block { margin-top: 10px; }
.materialization-banner.failed { border-color: #f59e0b; }
.green-note { border-color: #a7f3d0; background: #ecfdf5; color: #065f46; }
.pitfalls-bar {
  margin-bottom: 12px;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1px solid #e2e8f0;
  background: #f8fafc;
}
.pitfalls-bar.healthy { border-color: #a7f3d0; background: #f0fdf4; }
.pitfalls-bar.needs_attention { border-color: #fde68a; background: #fffdf5; }
.pitfalls-bar.critical { border-color: #fecaca; background: #fef2f2; }
.pitfalls-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  cursor: pointer;
  list-style: none;
}
.pitfalls-summary > span:first-child { display: inline-flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pitfalls-list {
  margin: 10px 0 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 8px;
}
.pitfall-item {
  padding: 8px 10px;
  border-radius: 8px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
}
.pitfall-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.pitfall-item .field-hint { margin: 4px 0 0; }
</style>
