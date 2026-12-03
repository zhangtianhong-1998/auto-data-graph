// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, nextTick } from 'vue'
import type { App } from 'vue'
import { ApiError } from './api'
import { invalidatesGraph } from './graphTransfer'
import GraphCanvas from './GraphCanvas.vue'
import WorkflowEditor from './WorkflowEditor.vue'
import { placeNodes, sceneBounds } from './graphScene'
import { fitCamera } from './graphViewport'
import type { Graph, SourceConfig, Table, WorkflowConfig } from './types'

let app: App | undefined
let root: HTMLDivElement | undefined

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
})

afterEach(() => {
  app?.unmount()
  root?.remove()
  app = undefined
  root = undefined
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('audit regression fixes', () => {
  it('maps newly covered backend error codes to Chinese messages without raw fallback', () => {
    const codes = [
      'project_already_exists',
      'project_file_not_found',
      'unsupported_upload_type',
      'origin_forbidden',
      'retrieval_job_cancelled',
      'analytics_job_active',
      'saved_connection_changed',
      'workflow_units_required',
      'input_dependency_changed',
      'run_time_budget_exhausted',
    ]
    for (const code of codes) {
      const err = new ApiError(code)
      expect(err.message).not.toContain('操作未完成')
      expect(err.message).not.toContain(code)
    }
  })

  it('invalidates cached graph on credential_session_invalid and inherited_graph_scope_not_authorized', () => {
    expect(invalidatesGraph(new ApiError('credential_session_invalid'))).toBe(true)
    expect(invalidatesGraph(new ApiError('inherited_graph_scope_not_authorized'))).toBe(true)
    expect(invalidatesGraph(new ApiError('network_unavailable'))).toBe(false)
  })

  it('supports clicking an edge in largeScene canvas bitmap mode to open edge inspector', async () => {
    const drawing = {
      fillStyle: '', strokeStyle: '', font: '', lineWidth: 1, globalAlpha: 1, textAlign: 'center',
      setTransform: vi.fn(), translate: vi.fn(), scale: vi.fn(), clearRect: vi.fn(),
      setLineDash: vi.fn(), beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(),
      bezierCurveTo: vi.fn(), stroke: vi.fn(), fill: vi.fn(), fillText: vi.fn(),
      measureText: (text: string) => ({ width: text.length * 13 }),
      arc: vi.fn(),
    }
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(drawing as unknown as CanvasRenderingContext2D)

    const nodes = Array.from({ length: 320 }, (_, i) => ({
      id: `n${i}`,
      label: `对象${i}`,
      kind: 'Device',
      status: 'accepted',
    }))
    const targetEdge = {
      id: 'e_click_me',
      source: 'n0',
      target: 'n319',
      relation: 'connects_to',
      status: 'accepted',
    }
    const graph: Graph = {
      nodes,
      edges: [targetEdge],
      display_schema: {
        relations: [{ name: 'connects_to', description: '连接到' }],
      },
    }

    root = document.createElement('div')
    document.body.appendChild(root)
    app = createApp(GraphCanvas, { graph, layer: 'business' })
    app.mount(root)
    await nextTick()
    await nextTick()

    const bitmap = root.querySelector('canvas')!
    expect(bitmap).not.toBeNull()
    vi.spyOn(bitmap, 'getBoundingClientRect').mockReturnValue({
      x: 0, y: 0, left: 0, top: 0, right: 820, bottom: 480, width: 820, height: 480, toJSON() {},
    })

    const positions = placeNodes(graph)
    const a = positions.get('n0')!
    const b = positions.get('n319')!
    const camera = fitCamera(sceneBounds(positions), { width: 820, height: 480 })
    const nodeHitRadius = Math.max(22, 6 / camera.zoom) + 2
    // Pick a point along segment a -> b that does not overlap any node circle
    let pickX = (a.x + b.x) / 2
    let pickY = (a.y + b.y) / 2
    for (let step = 1; step < 40; step++) {
      const t = step / 40
      const wx = a.x + (b.x - a.x) * t
      const wy = a.y + (b.y - a.y) * t
      const clear = [...positions.values()].every(p => Math.hypot(wx - p.x, wy - p.y) > nodeHitRadius)
      if (clear) { pickX = wx; pickY = wy; break }
    }
    const midX = pickX * camera.zoom + camera.offset.x
    const midY = pickY * camera.zoom + camera.offset.y

    bitmap.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 0, clientX: midX, clientY: midY }))
    bitmap.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, button: 0, clientX: midX, clientY: midY }))
    bitmap.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: midX, clientY: midY }))
    await nextTick()

    const detail = root.querySelector('.graph-detail')
    expect(detail).not.toBeNull()
    expect(detail?.textContent).toContain('关系详情')
    expect(detail?.textContent).toContain('连接到')
    expect(detail?.textContent).toContain('对象0 → 对象319')
  })

  it('guards 64-unit cap on preset split and avoids snapping max_parallel_workers to 1 on empty input', async () => {
    const sources: SourceConfig[] = [{ id: 'db1', kind: 'postgres' }]
    const tables: Table[] = Array.from({ length: 65 }, (_, i) => ({
      source_id: 'db1',
      schema: 'public',
      name: `t_${i}`,
      columns: [{ name: 'id' }],
    }))
    const emitted: WorkflowConfig[] = []
    const workflow: WorkflowConfig = {
      enabled: true,
      max_parallel_workers: 4,
      enable_co_projection: false,
      units: [{ unit_id: 'u1', source_ids: ['db1'], source_table_overrides: {}, document_ids: null }],
      merge_nodes: [],
      edges: [{ edge_id: 'e_u1_out', source: 'u1', target: 'output' }],
    }

    root = document.createElement('div')
    document.body.appendChild(root)
    app = createApp(WorkflowEditor, {
      projectId: 'p1',
      projects: [],
      sources,
      tables,
      documents: [],
      scopes: ['public'],
      workflow,
      inheritedGraphs: [],
      locked: false,
      dirty: false,
      runDisabled: false,
      'onUpdate:workflow': (val: WorkflowConfig) => emitted.push(val),
    })
    app.mount(root)
    await nextTick()

    // 1) Clearing workers input must NOT emit max_parallel_workers = 1
    const workersInput = root.querySelector<HTMLInputElement>('input[type="number"][max="24"]')!
    expect(workersInput).not.toBeNull()
    workersInput.value = ''
    workersInput.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()
    expect(emitted).toHaveLength(0)

    workersInput.value = '8'
    workersInput.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()
    expect(emitted.at(-1)?.max_parallel_workers).toBe(8)

    // 2) Preset split with 65 tables must NOT emit > 64 units and must surface error notice
    const prevCount = emitted.length
    const splitBtn = [...root.querySelectorAll('button')].find(b => b.textContent?.includes('按表拆分直出'))!
    expect(splitBtn).not.toBeUndefined()
    splitBtn.click()
    await nextTick()
    expect(emitted).toHaveLength(prevCount)
    expect(root.textContent).toContain('64')
  })
})
