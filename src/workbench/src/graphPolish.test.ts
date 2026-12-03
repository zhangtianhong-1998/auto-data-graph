// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import type { App } from 'vue'
import GraphCanvas from './GraphCanvas.vue'
import { nodeMonogram } from './graphPalette'
import type { Graph } from './types'

let app: App | undefined
let root: HTMLDivElement

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
})

afterEach(() => {
  app?.unmount()
  app = undefined
  root?.remove()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('GraphCanvas visual & UX polish', () => {
  it('renders shimmer skeleton while loading without crashing or empty flicker', async () => {
    root = document.createElement('div')
    document.body.append(root)
    app = createApp(GraphCanvas, { graph: { nodes: [], edges: [] }, layer: 'business', loading: true })
    app.mount(root)
    await nextTick()
    expect(root.querySelector('.graph-skeleton')).not.toBeNull()
    expect(root.querySelector('.skeleton-svg')).not.toBeNull()
    expect(root.textContent).toContain('正在读取图谱')
  })

  it('curves bidirectional edges, scopes SVG marker IDs across instances, and supports legend & Escape', async () => {
    const graph: Graph = {
      nodes: [
        { id: 'n1', label: '营业收入', kind: 'Metric', status: 'accepted' },
        { id: 'n2', label: '财务中心', kind: 'Department', status: 'accepted' },
      ],
      edges: [
        { id: 'e1', source: 'n1', target: 'n2', relation: 'owned_by', status: 'accepted' },
        { id: 'e2', source: 'n2', target: 'n1', relation: 'monitors', status: 'accepted' },
      ],
    }

    root = document.createElement('div')
    document.body.append(root)
    app = createApp({
      render: () => h('div', [
        h(GraphCanvas, { graph, layer: 'business' }),
        h(GraphCanvas, { graph, layer: 'business', compact: true }),
      ]),
    })
    app.mount(root)
    await nextTick()

    // Unique SVG marker IDs across multiple mounted canvases
    const markerIds = [...root.querySelectorAll('marker')].map(el => el.getAttribute('id'))
    expect(markerIds.length).toBeGreaterThanOrEqual(6)
    expect(new Set(markerIds).size).toBe(markerIds.length)

    // Bidirectional edges separate into quadratic Bezier curves ('Q ')
    const edgePaths = [...root.querySelectorAll('.graph-edge .edge-line')].map(el => el.getAttribute('d') || '')
    expect(edgePaths.slice(0, 2).every(d => d.includes(' Q '))).toBe(true)
    expect(edgePaths[0]).not.toBe(edgePaths[1])

    // Materialized nodes render crisp centered monogram glyphs
    const glyphs = [...root.querySelectorAll('.graph-node .node-glyph')].map(el => el.textContent?.trim())
    expect(glyphs).toContain('营')
    expect(glyphs).toContain('财')

    // Clickable type legend filters nodes cleanly
    const legendButtons = [...root.querySelectorAll<HTMLButtonElement>('.canvas-legend .legend-pill')]
    expect(legendButtons).toHaveLength(2)
    legendButtons[0]!.click()
    await nextTick()
    expect(legendButtons[0]!.classList.contains('active')).toBe(true)
    expect(root.querySelectorAll('.graph-layout:first-child .graph-node.dimmed')).toHaveLength(1)

    // Selecting a node opens inspector, pressing Escape clears selection
    const firstNode = root.querySelector<SVGGElement>('.graph-node')!
    firstNode.dispatchEvent(new MouseEvent('click', { bubbles: true }))
    await nextTick()
    expect(root.querySelector('.graph-detail')).not.toBeNull()
    root.querySelector('.graph-layout')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await nextTick()
    expect(root.querySelector('.graph-detail')).toBeNull()
  })

  it('extracts clean CJK and Latin monograms for materialized nodes', () => {
    expect(nodeMonogram('营业收入', 'Metric')).toBe('营')
    expect(nodeMonogram('Gross Margin', 'Metric')).toBe('GM')
    expect(nodeMonogram('EBITDA', 'Metric')).toBe('EB')
  })
})
