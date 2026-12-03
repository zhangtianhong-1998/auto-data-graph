<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { ApiError, ensureSession, json, projectPath, request, responseRevision } from './api'
import TechnicalDetails from './TechnicalDetails.vue'
import type {
  DualContextResponse,
  OntologyExportResponse,
  OntologyMaterializationResult,
  OntologyResponse,
  OntologyRetrieveResponse,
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

const loading = ref(false)
const mutating = ref(false)
const panelError = ref('')
const notice = ref('')
const record = ref<OntologyVersionRecord | null>(null)
const versions = ref<OntologyVersionSummary[]>([])
const selectedVersionId = ref('')

// Spec editing & Fail-Closed materialization state
const editorOpen = ref(false)
const specDraft = ref('')
const autoMaterialize = ref(true)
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
  manual_edit: '人工编辑',
  owl_import: 'OWL 2 导入',
  ossie_import: 'Apache Ossie 导入',
  rollback: '版本回滚',
}

function statusBadge(status: string) {
  return statusLabels[status] || { text: status, tone: '' }
}

function revisionHeaders(): Record<string, string> {
  return props.configRevision ? { 'If-Match': props.configRevision } : {}
}

function syncDraftFromRecord(rec: OntologyVersionRecord | null) {
  specDraft.value = rec ? JSON.stringify(rec.spec, null, 2) : ''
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
    syncDraftFromRecord(data.ontology)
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
  syncDraftFromRecord(data.ontology)
  if (data.materialization) {
    lastMaterialization.value = data.materialization
    if (data.materialization.passed) {
      notice.value = `本体 ${data.materialization.version_id} 已零 LLM 重物化发布（节点 ${data.materialization.nodes} · 关系 ${data.materialization.edges}）`
      emit('materialized', rev)
    } else {
      notice.value = ''
    }
  } else {
    lastMaterialization.value = null
    notice.value = defaultNotice
  }
}

async function saveEditedSpec() {
  panelError.value = ''
  notice.value = ''
  let parsed: unknown
  try {
    parsed = JSON.parse(specDraft.value)
  } catch {
    panelError.value = '本体 JSON 语法无效，请检查括号与逗号后再保存。'
    return
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    panelError.value = '本体定义顶层必须为 JSON 对象。'
    return
  }
  mutating.value = true
  try {
    await ensureSession(props.projectId)
    const data = await request<OntologyResponse>(`${projectPath(props.projectId)}/ontology`, {
      method: 'PUT',
      headers: revisionHeaders(),
      body: json({
        spec: parsed,
        auto_materialize: autoMaterialize.value,
        parent_version_id: record.value?.version_id || null,
      }),
    })
    applyMutationResponse(data, `已保存本体草稿版本 ${data.ontology?.version_id || ''}`)
  } catch (exception) {
    panelError.value = exception instanceof Error ? exception.message : '保存本体版本失败，请重试。'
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

async function exportOntology(format: 'ossie' | 'owl_turtle' | 'owl_jsonld') {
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
          内部采用关系型本体存储，支持单宽表拆多概念与多宽表统一归并；对外按 Apache Ossie / OWL 2 交付，修改后可零 LLM 确定性重物化业务图谱。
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
          节点 <strong>{{ lastMaterialization.nodes }}</strong> 个 · 关系 <strong>{{ lastMaterialization.edges }}</strong> 条。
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
          <h2>版本与总览</h2>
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
            <div><small>概念数</small><strong>{{ record.spec.concepts.length }}</strong></div>
            <div><small>关系数</small><strong>{{ record.spec.relations.length }}</strong></div>
            <div><small>物理映射数</small><strong>{{ record.spec.mappings.length }}</strong></div>
            <div><small>约束规则数</small><strong>{{ record.spec.rules?.length || 0 }}</strong></div>
            <div><small>绑定图谱版本</small><strong class="mono">{{ record.materialized_graph_version || '未物化' }}</strong></div>
          </div>
          <p v-if="record.spec.description || record.spec.purpose" class="field-hint">
            {{ record.spec.description || record.spec.purpose }}
          </p>
          <p class="field-hint mono">
            Digest: {{ record.ontology_digest.slice(0, 16) }} · 创建时间：{{ record.created_at }}
            <template v-if="record.parent_version_id"> · 父版本：{{ record.parent_version_id }}</template>
          </p>
          <div v-if="record.diagnostics?.length" class="note amber">
            <strong>历史校验诊断（{{ record.diagnostics.length }} 条）</strong>
            <ul class="diagnostic-list">
              <li v-for="(diag, index) in record.diagnostics" :key="index" class="mono">{{ formatDiagnostic(diag) }}</li>
            </ul>
          </div>
        </div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <h2>概念与属性定义（{{ record.spec.concepts.length }}）</h2>
        </div>
        <div class="panel-body">
          <div v-if="record.spec.concepts.length" class="table-scroll">
            <table aria-label="本体概念列表">
              <thead>
                <tr>
                  <th>概念名称</th>
                  <th>类型</th>
                  <th>身份键</th>
                  <th>继承 / 别名</th>
                  <th>属性槽位</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="concept in record.spec.concepts" :key="concept.name">
                  <td>
                    <strong>{{ concept.name }}</strong>
                    <div v-if="concept.identity_domain" class="field-hint mono">域：{{ concept.identity_domain }}</div>
                  </td>
                  <td><span class="badge">{{ concept.kind || 'entity' }}</span></td>
                  <td class="mono">{{ concept.key_names?.join(', ') || '—' }}</td>
                  <td>
                    <div v-if="concept.extends?.length">继承：{{ concept.extends.join('、') }}</div>
                    <div v-if="concept.surface_names?.length" class="field-hint">别名：{{ concept.surface_names.join('、') }}</div>
                    <span v-if="!concept.extends?.length && !concept.surface_names?.length">—</span>
                  </td>
                  <td>
                    <span v-if="!concept.properties?.length">—</span>
                    <ul v-else class="prop-list">
                      <li v-for="prop in concept.properties" :key="prop.name">
                        <span class="mono">{{ prop.name }}</span>
                        <span class="muted"> ({{ prop.datatype || 'String' }})</span>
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
      </section>

      <section class="panel">
        <div class="panel-head">
          <h2>关系定义（{{ record.spec.relations.length }}）</h2>
        </div>
        <div class="panel-body">
          <div v-if="record.spec.relations.length" class="table-scroll">
            <table aria-label="本体关系列表">
              <thead>
                <tr>
                  <th>关系名</th>
                  <th>方向（源概念 → 目标概念）</th>
                  <th>语义角色 / 基数</th>
                  <th>逻辑特征</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="rel in record.spec.relations" :key="rel.name">
                  <td><strong>{{ rel.name }}</strong></td>
                  <td>{{ rel.source_concept }} → {{ rel.target_concept }}</td>
                  <td>{{ rel.relation_role || 'auto' }}<span v-if="rel.multiplicity"> · {{ rel.multiplicity }}</span></td>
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
      </section>

      <section class="panel">
        <div class="panel-head">
          <h2>物理表与列映射（{{ record.spec.mappings.length }}）</h2>
        </div>
        <div class="panel-body">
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
                  <td><strong>{{ mapping.target_id }}</strong></td>
                  <td><span class="badge">{{ mapping.target_kind }}</span></td>
                  <td class="mono">{{ mapping.source_id }}:{{ mapping.schema }}.{{ mapping.table }}</td>
                  <td class="mono">{{ formatMappingColumns(mapping) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
          <p v-else class="field-hint">暂无物理表映射（纯概念本体可导入后补充映射再物化）。</p>
        </div>
      </section>

      <section v-if="record.spec.rules?.length" class="panel">
        <div class="panel-head">
          <h2>约束与规则（{{ record.spec.rules.length }}）</h2>
        </div>
        <div class="panel-body">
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
      </section>

      <details class="panel" :open="editorOpen" @toggle="editorOpen = ($event.currentTarget as HTMLDetailsElement).open">
        <summary class="panel-head clickable-summary">
          <h2>编辑本体定义与触发重物化</h2>
          <span class="badge">不可变版本 · Fail-Closed 保护</span>
        </summary>
        <div class="panel-body">
          <p class="field-hint">
            每次保存都会生成新的不可变版本（例如 ont_v2）。开启“保存后自动重新物化”时，将跳过 LLM 直接基于当前授权数据源确定性校验并重建物化图谱；若校验失败则自动回退保护原激活版本。
          </p>
          <label class="sr-only" for="ontology-spec-editor">本体 JSON 定义</label>
          <textarea
            id="ontology-spec-editor"
            v-model="specDraft"
            class="code-editor ontology-editor"
            :disabled="locked"
            spellcheck="false"
          />
        </div>
        <div class="panel-footer">
          <label class="checkbox-line">
            <input v-model="autoMaterialize" type="checkbox" :disabled="locked" />
            保存后自动重新物化（零 LLM）
          </label>
          <div class="actions">
            <button class="btn" :disabled="locked" @click="syncDraftFromRecord(record)">重置为当前版本</button>
            <button class="btn primary" :disabled="locked" @click="saveEditedSpec">
              {{ mutating ? '保存中…' : '保存新版本' }}
            </button>
          </div>
        </div>
      </details>

      <section class="panel">
        <div class="panel-head">
          <h2>标准协议导出（Apache Ossie / OWL 2）</h2>
          <div class="actions">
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
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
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
.ontology-metrics strong { font-size: 16px; font-weight: 650; color: var(--ink-strong, #101828); font-variant-numeric: tabular-nums; }
.prop-list, .diagnostic-list, .compact-list { margin: 4px 0 0; padding-left: 18px; }
.prop-list li, .diagnostic-list li, .compact-list li { margin: 3px 0; }
.ontology-editor { min-height: 280px; }
.short-editor { min-height: 110px; }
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
</style>
