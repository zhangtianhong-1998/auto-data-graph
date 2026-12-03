// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import type { App as VueApp } from 'vue'
import OntologyPanel from './OntologyPanel.vue'
import { clearSessions } from './api'
import type { OntologyVersionRecord, OntologyVersionSummary } from './types'

let app: VueApp | undefined
let root: HTMLDivElement
const requests: Array<{ url: string; method: string; body?: string; headers: Headers }> = []

const response = (value: unknown, status = 200, etag?: string) =>
  new Response(JSON.stringify(value), { status, headers: etag ? { ETag: etag } : {} })

function makeOntologyRecord(overrides: Partial<OntologyVersionRecord> = {}): OntologyVersionRecord {
  return {
    version_id: 'ont_v1',
    project_id: 'demo',
    parent_version_id: null,
    status: 'active',
    origin: 'discovered',
    ontology_digest: 'abcdef0123456789abcdef0123456789',
    materialized_graph_version: 'v1',
    diagnostics: [],
    created_at: '2026-12-02T09:00:00Z',
    spec: {
      name: 'FinanceOntology',
      description: '财务经营指标统一本体',
      concepts: [
        {
          concept_id: 'Metric',
          name: 'Metric',
          display_name: '经营指标',
          kind: 'entity',
          description: '经营指标概念',
          key_names: ['item_code'],
          surface_names: ['KPI 指标'],
          properties: [
            { name: 'item_name', display_name: '指标名称', datatype: 'String', is_label: true },
            { name: 'unit', display_name: '计量单位', datatype: 'String' },
          ],
        },
        {
          concept_id: 'Department',
          name: 'Department',
          display_name: '归属部门',
          kind: 'entity',
          description: '归属部门',
          key_names: ['dept_code'],
          properties: [{ name: 'dept_name', display_name: '部门名称', datatype: 'String', is_label: true }],
        },
      ],
      relations: [
        {
          relation_id: 'owned_by',
          name: 'owned_by',
          display_name: '归属部门',
          source_concept: 'Metric',
          target_concept: 'Department',
          relation_role: 'reference',
          multiplicity: 'ManyToOne',
          description: '指标归属部门',
        },
      ],
      mappings: [
        {
          mapping_id: 'map_metric_1',
          target_kind: 'entity',
          target_id: 'Metric',
          source_id: 'csv_a',
          schema: 'public',
          table: 'ops_wide',
          key_columns: ['item_code'],
          label_column: 'item_name',
          properties_map: { unit: 'unit' },
        },
      ],
      rules: [
        {
          rule_id: 'rule_1',
          rule_kind: 'constraint',
          target_id: 'Metric',
          name: 'metric_non_negative',
          expression: 'amount >= 0',
          description: '指标金额不可为负',
        },
      ],
    },
    ...overrides,
  }
}

const versionsFixture: OntologyVersionSummary[] = [
  {
    version_id: 'ont_v1',
    status: 'active',
    origin: 'discovered',
    name: 'FinanceOntology',
    ontology_digest: 'abcdef0123456789abcdef0123456789',
    materialized_graph_version: 'v1',
    created_at: '2026-12-02T09:00:00Z',
    concept_count: 2,
    relation_count: 1,
    mapping_count: 1,
    rule_count: 1,
  },
  {
    version_id: 'ont_v0',
    status: 'archived',
    origin: 'owl_import',
    name: 'LegacyOntology',
    ontology_digest: '9999999999999999',
    materialized_graph_version: null,
    created_at: '2026-12-01T09:00:00Z',
    concept_count: 1,
    relation_count: 0,
    mapping_count: 0,
    rule_count: 0,
  },
]

function button(label: string) {
  const el = [...root.querySelectorAll('button')].find(b => b.textContent?.trim() === label)
  if (!el) throw new Error(`Missing button: ${label}`)
  return el
}

function mountPanel(onMaterialized = vi.fn(), onRevision = vi.fn()) {
  root = document.createElement('div')
  document.body.append(root)
  app = createApp({
    render: () => h(OntologyPanel, {
      projectId: 'demo',
      configRevision: '"rev-1"',
      onMaterialized,
      onRevision,
    }),
  })
  app.mount(root)
  return { onMaterialized, onRevision }
}

beforeEach(() => {
  clearSessions()
  requests.length = 0
})

afterEach(() => {
  app?.unmount()
  app = undefined
  root?.remove()
  vi.unstubAllGlobals()
})

describe('OntologyPanel', () => {
  it('展示本体概念、关系、物理映射与规则，并支持保存编辑触发零 LLM 重物化', async () => {
    const v1 = makeOntologyRecord()
    const v2 = makeOntologyRecord({
      version_id: 'ont_v2',
      parent_version_id: 'ont_v1',
      origin: 'manual_edit',
      materialized_graph_version: 'v2',
    })

    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) => {
      const method = options.method || 'GET'
      const headers = new Headers(options.headers)
      const body = typeof options.body === 'string' ? options.body : undefined
      requests.push({ url, method, body, headers })

      if (url === '/api/projects/demo/session') return response({ session_id: 'sess-ont' })
      if (url === '/api/projects/demo/ontology' && method === 'GET') {
        return response({ ontology: v1, versions: versionsFixture })
      }
      if (url === '/api/projects/demo/ontology' && method === 'PUT') {
        return response({
          ontology: v2,
          versions: [
            { ...versionsFixture[0]!, version_id: 'ont_v2', status: 'active', origin: 'manual_edit', materialized_graph_version: 'v2' },
            { ...versionsFixture[0]!, status: 'archived' },
          ],
          materialization: {
            status: 'materialized',
            passed: true,
            version_id: 'ont_v2',
            active_version_id: 'ont_v2',
            graph_version: 'v2',
            nodes: 12,
            edges: 8,
            llm_calls: 0,
            diagnostics: [],
            identity_contract_diff: { has_breaking_changes: false, added_concepts: ['Region'] },
          },
        }, 200, '"rev-2"')
      }
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    const { onMaterialized, onRevision } = mountPanel()
    await vi.waitFor(() => expect(root.textContent).toContain('FinanceOntology'))
    // Default mode is interactive Ontology Topology Graph with Chinese display names
    expect(root.querySelector('[data-testid="ontology-topology-graph"]')).not.toBeNull()
    expect(root.textContent).toContain('经营指标')
    expect(root.textContent).toContain('Metric')
    expect(root.textContent).toContain('归属部门')

    // Switch to Structured Catalog mode to inspect tables, physical mappings & rules
    button('结构清单（2 / 1）').click()
    await nextTick()
    expect(root.textContent).toContain('owned_by')
    expect(root.textContent).toContain('csv_a:public.ops_wide')
    expect(root.textContent).toContain('metric_non_negative')

    // Switch to YAML editor mode and save spec_yaml with auto_materialize enabled
    button('YAML 编辑').click()
    await nextTick()
    const editor = root.querySelector<HTMLTextAreaElement>('#ontology-spec-editor')!
    expect(editor.value).toContain('name: FinanceOntology')
    expect(editor.value).toContain('display_name: 经营指标')

    button('保存新版本').click()
    await vi.waitFor(() => expect(root.textContent).toContain('零 LLM 重物化发布成功'))
    expect(root.textContent).toContain('LLM 调用 0 次')
    expect(root.textContent).toContain('新增概念：Region')
    expect(onRevision).toHaveBeenCalledWith('"rev-2"')
    expect(onMaterialized).toHaveBeenCalledWith('"rev-2"')

    const putReq = requests.find(r => r.method === 'PUT' && r.url === '/api/projects/demo/ontology')
    expect(putReq).toBeDefined()
    expect(putReq?.headers.get('If-Match')).toBe('"rev-1"')
    expect(putReq?.headers.get('X-Workbench-Session')).toBe('sess-ont')
    const putBody = JSON.parse(putReq!.body!)
    expect(putBody.auto_materialize).toBe(true)
    expect(putBody.spec_yaml).toContain('name: FinanceOntology')
  })

  it('校验失败时展示 Fail-Closed 保护提示与诊断明细，不触发发布刷新', async () => {
    const v1 = makeOntologyRecord()
    const failedV2 = makeOntologyRecord({
      version_id: 'ont_v2',
      status: 'failed',
      origin: 'manual_edit',
      materialized_graph_version: null,
      diagnostics: [{ code: 'unauthorized_column', path: ['entities', 0, 'mappings', 0, 'key_columns'], detail: 'missing_col' }],
    })

    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) => {
      const method = options.method || 'GET'
      if (url === '/api/projects/demo/session') return response({ session_id: 'sess-ont' })
      if (url === '/api/projects/demo/ontology' && method === 'GET') {
        return response({ ontology: v1, versions: versionsFixture })
      }
      if (url === '/api/projects/demo/ontology' && method === 'PUT') {
        return response({
          ontology: failedV2,
          versions: [
            { ...versionsFixture[0]!, version_id: 'ont_v2', status: 'failed' },
            versionsFixture[0]!,
          ],
          materialization: {
            status: 'validation_failed',
            passed: false,
            version_id: 'ont_v2',
            active_version_id: 'ont_v1',
            graph_version: 'v1',
            nodes: 0,
            edges: 0,
            llm_calls: 0,
            diagnostics: [{ code: 'unauthorized_column', path: ['entities', 0], detail: 'missing_col' }],
          },
        })
      }
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    const { onMaterialized } = mountPanel()
    await vi.waitFor(() => expect(root.textContent).toContain('FinanceOntology'))
    button('YAML 编辑').click()
    await nextTick()
    button('保存新版本').click()

    await vi.waitFor(() => expect(root.textContent).toContain('重物化校验未通过（Fail-Closed 已保护原图）'))
    expect(root.textContent).toContain('unauthorized_column')
    expect(root.textContent).toContain('ont_v1')
    expect(onMaterialized).not.toHaveBeenCalled()
  })

  it('检测到同名变体分裂时展示提示并支持一键合并清理草稿', async () => {
    const withVariants = makeOntologyRecord({
      spec: {
        name: 'VariantOntology',
        concepts: [
          { name: 'report_item', display_name: '报表项', key_names: ['code'], properties: [] },
          { name: 'report_item__def_12345678', original_type: 'report_item', display_name: '报表项', key_names: ['code'], properties: [] },
        ],
        relations: [],
        mappings: [],
        rules: [],
      },
    })
    const cleaned = makeOntologyRecord({
      version_id: 'ont_v2',
      status: 'draft',
      origin: 'manual_edit',
      spec: {
        name: 'VariantOntology',
        concepts: [{ name: 'report_item', display_name: '报表项', key_names: ['code'], properties: [] }],
        relations: [],
        mappings: [],
        rules: [],
      },
    })

    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) => {
      const method = options.method || 'GET'
      requests.push({ url, method, body: typeof options.body === 'string' ? options.body : undefined, headers: new Headers(options.headers) })
      if (url === '/api/projects/demo/session') return response({ session_id: 'sess-ont' })
      if (url === '/api/projects/demo/ontology' && method === 'GET') {
        return response({
          ontology: withVariants,
          spec_yaml: 'name: VariantOntology\nconcepts: []\n',
          variant_summary: { variant_concepts: 1, canonical_concept_families: 1, variant_relations: 0, canonical_relation_families: 0 },
          derived_stats: { total_nodes: 42, total_edges: 18, entity_counts: { report_item: 42 }, relation_counts: {}, definition_conflicts_count: 1 },
          versions: versionsFixture,
        })
      }
      if (url === '/api/projects/demo/ontology/consolidate-variants' && method === 'POST') {
        return response({
          ontology: cleaned,
          spec_yaml: 'name: VariantOntology\nconcepts:\n  - name: report_item\n    display_name: 报表项\n',
          variant_summary: { variant_concepts: 0, canonical_concept_families: 1, variant_relations: 0, canonical_relation_families: 0 },
          consolidation: {
            concepts_before: 2, concepts_after: 1,
            relations_before: 0, relations_after: 0,
            mappings_before: 0, mappings_after: 0,
            collapsed_concept_families: 1, collapsed_relation_families: 0,
          },
          versions: versionsFixture,
        })
      }
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    mountPanel()
    await vi.waitFor(() => expect(root.textContent).toContain('检测到同名定义变体分裂'))
    expect(root.textContent).toContain('42 节点 / 18 边')
    button('合并同名变体（生成清理草稿）').click()
    await vi.waitFor(() => expect(root.textContent).toContain('概念 2 → 1'))
    const postReq = requests.find(r => r.url === '/api/projects/demo/ontology/consolidate-variants' && r.method === 'POST')
    expect(postReq).toBeDefined()
  })

  it('支持切换历史版本回滚激活、导出 Apache Ossie / OWL 2 以及导入 OWL', async () => {
    const v1 = makeOntologyRecord()
    const v0 = makeOntologyRecord({
      version_id: 'ont_v0',
      status: 'archived',
      origin: 'owl_import',
      spec: { name: 'LegacyOntology', concepts: [], relations: [], mappings: [], rules: [] },
    })
    const v3 = makeOntologyRecord({
      version_id: 'ont_v3',
      status: 'draft',
      origin: 'owl_import',
      spec: { name: 'ImportedOWL', concepts: [], relations: [], mappings: [], rules: [] },
    })

    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) => {
      const method = options.method || 'GET'
      const body = typeof options.body === 'string' ? options.body : undefined
      requests.push({ url, method, body, headers: new Headers(options.headers) })

      if (url === '/api/projects/demo/session') return response({ session_id: 'sess-ont' })
      if (url === '/api/projects/demo/ontology' && method === 'GET') return response({ ontology: v1, versions: versionsFixture })
      if (url === '/api/projects/demo/ontology?version=ont_v0') return response({ ontology: v0, versions: versionsFixture })
      if (url === '/api/projects/demo/ontology/versions/ont_v0/activate' && method === 'POST') {
        return response({ ontology: { ...v0, status: 'active' }, versions: versionsFixture })
      }
      if (url.startsWith('/api/projects/demo/ontology/export?format=ossie')) {
        return response({
          format: 'apache_ossie',
          version_id: 'ont_v1',
          files: {
            'semantic_model.yaml': 'version: 0.3.0.dev0\nname: FinanceOntology',
            'ontology.yaml': 'entities:\n  - name: Metric',
            'mapping.yaml': 'mappings:\n  - table: ops_wide',
          },
        })
      }
      if (url.startsWith('/api/projects/demo/ontology/export?format=owl_turtle')) {
        return response({
          format: 'owl_turtle',
          version_id: 'ont_v1',
          content_type: 'text/turtle',
          content: '@prefix owl: <http://www.w3.org/2002/07/owl#> .\n:Metric a owl:Class .',
        })
      }
      if (url === '/api/projects/demo/ontology/import' && method === 'POST') {
        return response({ ontology: v3, versions: versionsFixture })
      }
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    mountPanel()
    await vi.waitFor(() => expect(root.textContent).toContain('FinanceOntology'))

    // Export Apache Ossie and switch YAML files
    button('导出 Apache Ossie (3 YAML)').click()
    await vi.waitFor(() => expect(root.querySelector('[data-testid="ontology-export-preview"]')?.textContent).toContain('entities:'))
    button('mapping.yaml').click()
    await nextTick()
    expect(root.querySelector('[data-testid="ontology-export-preview"]')?.textContent).toContain('table: ops_wide')

    // Export OWL 2 Turtle
    button('导出 OWL 2 (Turtle)').click()
    await vi.waitFor(() => expect(root.querySelector('[data-testid="ontology-export-preview"]')?.textContent).toContain('owl:Class'))

    // Switch version to ont_v0 and activate it
    const select = root.querySelector<HTMLSelectElement>('select[aria-label="选择本体版本"]')!
    select.value = 'ont_v0'
    select.dispatchEvent(new Event('change'))
    await vi.waitFor(() => expect(root.textContent).toContain('LegacyOntology'))
    button('仅激活此版本').click()
    await vi.waitFor(() => expect(root.textContent).toContain('已将本体版本 ont_v0 切换为当前激活版本'))

    // Import OWL Turtle
    const fmtSelect = root.querySelector<HTMLSelectElement>('#ontology-import-format')!
    fmtSelect.value = 'owl_turtle'
    fmtSelect.dispatchEvent(new Event('change'))
    await nextTick()
    const owlArea = root.querySelector<HTMLTextAreaElement>('#import-owl-content')!
    owlArea.value = ':Customer a owl:Class .'
    owlArea.dispatchEvent(new Event('input'))
    await nextTick()
    button('导入为新版本').click()
    await vi.waitFor(() => expect(root.textContent).toContain('ImportedOWL'))
  })

  it('联调预览严格区分结构化确认证据与语义扩展线索，并展示未物化物理表列', async () => {
    const v1 = makeOntologyRecord()
    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) => {
      const method = options.method || 'GET'
      if (url === '/api/projects/demo/ontology' && method === 'GET') {
        return response({ ontology: v1, versions: versionsFixture })
      }
      if (url === '/api/projects/demo/ontology/retrieve' && method === 'POST') {
        return response({
          ontology_version: 'ont_v1',
          query: 'KPI 指标',
          ontology_slice: { format: 'apache-ossie-slice.v1', concepts: [{ name: 'Metric' }], relations: [] },
          meta_paths: [{ source_concept: 'Metric', relation: 'owned_by', target_concept: 'Department' }],
          constraints: [],
          referenced_tables: [{ source_id: 'csv_a', schema: 'public', table: 'ops_wide' }],
        })
      }
      if (url === '/api/projects/demo/retrieval/dual-context' && method === 'POST') {
        return response({
          format: 'auto-data-graph.agent-context.v2',
          ontology_version: 'ont_v1',
          graph_version: 'v1',
          question: 'KPI 指标',
          structural_evidence: {
            nodes: [{ id: 'n1', kind: 'Metric', display_name: 'Revenue' }],
            edges: [{ id: 'e1', source: 'n1', target: 'n2', relation: 'owned_by' }],
          },
          semantic_expansions: {
            notice: 'Supplementary clues only; NOT verified structural graph edges.',
            counts: { vector_neighbor: 0, co_occurrence: 1, total: 1 },
            clues: [{
              node_id: 'n3',
              display_name: 'FinanceDept',
              kind: 'Department',
              evidence_level: 'semantic_clue',
              expansion_channel: 'co_table',
            }],
          },
        })
      }
      if (url === '/api/projects/demo/schema/tables' && method === 'POST') {
        return response({
          tables: [{
            source_id: 'csv_a',
            schema: 'public',
            table: 'ops_wide',
            dialect: 'sqlite',
            fact_data_allowed: true,
            columns: [
              { name: 'item_code', data_type: 'text', ontology_bindings: [{ target_id: 'Metric', role: 'key' }] },
              { name: 'amount', data_type: 'numeric', ontology_bindings: [] },
            ],
          }],
        })
      }
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    mountPanel()
    await vi.waitFor(() => expect(root.textContent).toContain('FinanceOntology'))

    const input = root.querySelector<HTMLInputElement>('#ontology-runtime-query')!
    input.value = 'KPI 指标'
    input.dispatchEvent(new Event('input'))
    await nextTick()

    button('试跑本体 + 双路召回').click()
    await vi.waitFor(() => expect(root.textContent).toContain('apache-ossie-slice.v1'))
    expect(root.textContent).toContain('Metric —[owned_by]→ Department')
    expect(root.textContent).toContain('Revenue')
    expect(root.textContent).toContain('FinanceDept')
    expect(root.textContent).toContain('semantic_clue')
    expect(root.textContent).toContain('amount')
    expect(root.textContent).toContain('未物化列（可供 SQL 聚合/过滤）')
  })

  it('将本体拓扑图与 YAML 编辑并排展示，并自动呈现本体体检结果支持一键跳转 YAML 定位', async () => {
    const v1 = makeOntologyRecord({ origin: 'workflow_merge' })
    const pitfallsFixture = {
      format: 'auto-data-graph.ontology-pitfalls.v1',
      summary: { total: 2, errors: 1, warnings: 1, infos: 0, health: 'error', by_code: { P01: 1, P05: 1 } },
      pitfalls: [
        {
          code: 'P01',
          severity: 'error',
          title: '同表同主键映射到多个概念',
          targets: ['Metric', 'Department'],
          detail: '表 csv_a:public.ops_wide 的主键同时绑定了多个概念',
          recommendation: '在合并节点或 YAML 中合并为统一概念',
          auto_fixable: true,
        },
        {
          code: 'P05',
          severity: 'warning',
          title: '超高基数明细表低复用实体',
          targets: ['Metric'],
          detail: '当前派生实例数 3200 超过阈值 2000',
          recommendation: '将 materialization_mode 调整为 virtual',
          auto_fixable: true,
        },
      ],
    }

    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) => {
      const method = options.method || 'GET'
      if (url === '/api/projects/demo/ontology' && method === 'GET') {
        return response({ ontology: v1, versions: versionsFixture, pitfalls: pitfallsFixture })
      }
      throw new Error(`Unexpected request: ${method} ${url}`)
    }))

    mountPanel()
    await vi.waitFor(() => expect(root.textContent).toContain('FinanceOntology'))

    // Origin badge shows 并行本体融合
    expect(root.textContent).toContain('并行本体融合')

    // 本体拓扑图 and YAML 编辑 are adjacent tabs
    const viewButtons = [...root.querySelectorAll('.mode-tabs button[role="tab"]')].map(b => b.textContent?.trim())
    expect(viewButtons[0]).toBe('本体拓扑图')
    expect(viewButtons[1]).toBe('YAML 编辑')

    // Automated Pitfalls panel renders summary & findings
    const pitfallsPanel = root.querySelector('[data-testid="ontology-pitfalls-panel"]')
    expect(pitfallsPanel).not.toBeNull()
    expect(pitfallsPanel?.textContent).toContain('本体自动体检')
    expect(pitfallsPanel?.textContent).toContain('P01')
    expect(pitfallsPanel?.textContent).toContain('同表同主键映射到多个概念')
    expect(pitfallsPanel?.textContent).toContain('P05')

    // Clicking "在 YAML 中定位" switches directly to YAML editor tab
    const locateBtn = [...pitfallsPanel!.querySelectorAll('button')].find(b => b.textContent?.trim() === '在 YAML 中定位')!
    locateBtn.click()
    await nextTick()
    expect(root.querySelector('#ontology-spec-editor')).not.toBeNull()
  })
})
