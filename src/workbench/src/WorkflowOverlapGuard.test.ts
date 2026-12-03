// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import type { App as VueApp } from 'vue'
import WorkflowEditor from './WorkflowEditor.vue'
import type { SourceConfig, WorkflowConfig } from './types'

let app: VueApp | undefined
let root: HTMLDivElement

afterEach(() => {
  app?.unmount()
  app = undefined
  root?.remove()
})

describe('WorkflowEditor 物理表重叠校验与互斥重分配', () => {
  it('多个抽取节点重复绑定相同物理表时给出明确告警，并支持一键按表互斥重分配', async () => {
    const sources: SourceConfig[] = [
      { id: 'gauss_1', kind: 'gauss_database', allowed_tables: ['public.t1', 'public.t2', 'public.t3', 'public.t4'] },
    ]
    const workflow = ref<WorkflowConfig | null>({
      enabled: true,
      max_parallel_workers: 2,
      enable_co_projection: false,
      units: [
        { unit_id: 'extract_1', label: '抽取节点 1', source_ids: ['gauss_1'], source_table_overrides: {}, document_ids: null, position: { x: 40, y: 40 } },
        { unit_id: 'extract_2', label: '抽取节点 2', source_ids: ['gauss_1'], source_table_overrides: {}, document_ids: null, position: { x: 40, y: 180 } },
      ],
      merge_nodes: [
        { node_id: 'merge_1', label: '合并节点 1', merge_mode: 'overlap_review', source_ids: [], source_table_overrides: {}, document_ids: null, position: { x: 340, y: 110 } },
      ],
      edges: [
        { edge_id: 'e1', source: 'extract_1', target: 'merge_1' },
        { edge_id: 'e2', source: 'extract_2', target: 'merge_1' },
        { edge_id: 'e3', source: 'merge_1', target: 'output' },
      ],
    })

    root = document.createElement('div')
    document.body.append(root)
    app = createApp({
      render: () => h(WorkflowEditor, {
        projectId: 'p1',
        projects: [],
        sources,
        tables: [],
        documents: [],
        scopes: ['public'],
        workflow: workflow.value,
        inheritedGraphs: [],
        locked: false,
        dirty: false,
        'onUpdate:workflow': (val: WorkflowConfig | null) => { workflow.value = val },
      }),
    })
    app.mount(root)
    await nextTick()

    const banner = root.querySelector('[data-testid="workflow-overlap-warning"]')
    expect(banner).not.toBeNull()
    expect(banner?.textContent).toContain('检测到 4 张物理表被多个并行抽取节点重复分配')

    const fixBtn = [...root.querySelectorAll('button')].find(b => b.textContent?.trim() === '按表互斥重分配')!
    fixBtn.click()
    await nextTick()

    // Overlap warning disappears and every physical table is uniquely assigned to exactly one unit
    expect(root.querySelector('[data-testid="workflow-overlap-warning"]')).toBeNull()
    const assigned1 = workflow.value?.units[0]?.source_table_overrides?.gauss_1 || []
    const assigned2 = workflow.value?.units[1]?.source_table_overrides?.gauss_1 || []
    expect(assigned1.length).toBe(2)
    expect(assigned2.length).toBe(2)
    expect(new Set([...assigned1, ...assigned2]).size).toBe(4)
  })
})
