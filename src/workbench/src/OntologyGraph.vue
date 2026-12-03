<script setup lang="ts">
import { computed, reactive, ref, useId, watch } from 'vue'
import { GRAPH_NODE_PALETTE } from './graphPalette'
import type {
  OntologyConceptSpec,
  OntologyDerivedStats,
  OntologyMappingSpec,
  OntologyRelationSpec,
  OntologySpec,
} from './types'

const props = defineProps<{
  spec: OntologySpec
  derivedStats?: OntologyDerivedStats | null
}>()

const emit = defineEmits<{
  'edit-concept': [conceptName: string]
}>()

const uid = useId()

const CARD_W = 228
const CARD_H = 104

type RoleKey = 'all' | 'hierarchy' | 'containment' | 'dimension_slice' | 'reference' | 'association'

const ROLE_META: Record<Exclude<RoleKey, 'all'>, { label: string; color: string; soft: string; stroke: string }> = {
  hierarchy: { label: '层级', color: '#0f766e', soft: '#f0fdfa', stroke: '#14b8a6' },
  containment: { label: '包含', color: '#1d4ed8', soft: '#eff6ff', stroke: '#3b82f6' },
  dimension_slice: { label: '切片', color: '#6d28d9', soft: '#f5f3ff', stroke: '#8b5cf6' },
  reference: { label: '引用', color: '#b45309', soft: '#fffbeb', stroke: '#f59e0b' },
  association: { label: '关联', color: '#475569', soft: '#f8fafc', stroke: '#94a3b8' },
}

const searchQuery = ref('')
const roleFilter = ref<RoleKey>('all')
const collapseVariants = ref(true)
const selectedNodeId = ref<string | null>(null)
const hoveredNodeId = ref<string | null>(null)
const hoveredEdgeId = ref<string | null>(null)

// Viewport pan / zoom + per-card drag overrides
const zoom = ref(1)
const pan = reactive({ x: 32, y: 28 })
const manualPos = reactive<Record<string, { x: number; y: number }>>({})

const draggingCanvas = ref(false)
const draggingNodeId = ref<string | null>(null)
let dragStart = { x: 0, y: 0, origX: 0, origY: 0 }
let didDragMove = false

function stripVariant(name: string): string {
  return name.replace(/__def_[0-9a-fA-F]{6,}$/, '')
}

function conceptLabel(c: OntologyConceptSpec): string {
  return (c.display_name || '').trim() || stripVariant(c.name)
}

function relationLabel(r: OntologyRelationSpec): string {
  return (r.display_name || '').trim() || stripVariant(r.name)
}

function normalizedRole(r: OntologyRelationSpec): Exclude<RoleKey, 'all'> {
  if (r.relation_role && r.relation_role !== 'auto' && r.relation_role in ROLE_META) {
    return r.relation_role as Exclude<RoleKey, 'all'>
  }
  if (r.hierarchy_orientation === 'parent_to_child' || r.hierarchy_orientation === 'child_to_parent') {
    return r.source_concept === r.target_concept ? 'hierarchy' : 'containment'
  }
  return 'association'
}

function truncateText(text: string, maxChars: number): string {
  const chars = Array.from(text || '')
  return chars.length > maxChars ? chars.slice(0, maxChars - 1).join('') + '…' : text
}

const hasVariants = computed(() =>
  props.spec.concepts.some(c => Boolean(c.original_type) || stripVariant(c.name) !== c.name) ||
  props.spec.relations.some(r => Boolean(r.original_type) || stripVariant(r.name) !== r.name),
)

interface VisualConcept {
  id: string
  displayName: string
  technicalNames: string[]
  primaryTechnicalName: string
  variantCount: number
  kind: string
  description: string
  keyNames: string[]
  surfaceNames: string[]
  identityScope: string
  identityDomain: string | null
  properties: NonNullable<OntologyConceptSpec['properties']>
  mappings: OntologyMappingSpec[]
  tables: string[]
  derivedCount: number
  toneIndex: number
}

interface VisualRelation {
  id: string
  displayName: string
  technicalNames: string[]
  source: string
  target: string
  role: Exclude<RoleKey, 'all'>
  variantCount: number
  description: string
  acyclic: boolean
  multiplicity: string | null
  mappings: OntologyMappingSpec[]
  derivedCount: number
}

const rawEntityMappingsByTarget = computed(() => {
  const map = new Map<string, OntologyMappingSpec[]>()
  for (const m of props.spec.mappings || []) {
    if (m.target_kind === 'entity' || m.target_kind === 'metadata_column') {
      const list = map.get(m.target_id) || []
      list.push(m)
      map.set(m.target_id, list)
    }
  }
  return map
})

const rawRelationMappingsByTarget = computed(() => {
  const map = new Map<string, OntologyMappingSpec[]>()
  for (const m of props.spec.mappings || []) {
    if (m.target_kind === 'relation') {
      const list = map.get(m.target_id) || []
      list.push(m)
      map.set(m.target_id, list)
    }
  }
  return map
})

const visualModel = computed(() => {
  const shouldCollapse = collapseVariants.value && hasVariants.value
  const entityCounts = props.derivedStats?.entity_counts || {}
  const relationCounts = props.derivedStats?.relation_counts || {}

  const conceptGroups = new Map<string, OntologyConceptSpec[]>()
  const conceptIdOfRaw = new Map<string, string>()

  for (const c of props.spec.concepts || []) {
    const groupId = shouldCollapse ? (c.original_type || stripVariant(c.name)) : c.name
    conceptIdOfRaw.set(c.name, groupId)
    const list = conceptGroups.get(groupId) || []
    list.push(c)
    conceptGroups.set(groupId, list)
  }

  const concepts: VisualConcept[] = []
  let toneCounter = 0
  for (const [groupId, members] of conceptGroups.entries()) {
    const primary = members[0]!
    const propsMap = new Map<string, NonNullable<OntologyConceptSpec['properties']>[number]>()
    const mappings: OntologyMappingSpec[] = []
    const tables = new Set<string>()
    const surfaceSet = new Set<string>()
    const keySet = new Set<string>()
    let derivedCount = 0

    for (const m of members) {
      derivedCount += entityCounts[m.name] || 0
      for (const k of m.key_names || []) keySet.add(k)
      for (const s of m.surface_names || []) surfaceSet.add(s)
      for (const p of m.properties || []) {
        if (!propsMap.has(p.name)) propsMap.set(p.name, p)
      }
      for (const mapItem of rawEntityMappingsByTarget.value.get(m.name) || []) {
        mappings.push(mapItem)
        tables.add(`${mapItem.source_id}:${mapItem.schema}.${mapItem.table}`)
      }
    }

    const bestDisplay = members.map(conceptLabel).find(Boolean) || groupId
    const bestDesc = members.map(m => m.description || '').find(Boolean) || ''
    concepts.push({
      id: groupId,
      displayName: bestDisplay,
      technicalNames: members.map(m => m.name),
      primaryTechnicalName: primary.name,
      variantCount: members.length,
      kind: primary.kind || 'entity',
      description: bestDesc,
      keyNames: [...keySet],
      surfaceNames: [...surfaceSet],
      identityScope: primary.identity_scope || 'unknown',
      identityDomain: primary.identity_domain || null,
      properties: [...propsMap.values()],
      mappings,
      tables: [...tables],
      derivedCount,
      toneIndex: toneCounter++,
    })
  }

  const conceptIds = new Set(concepts.map(c => c.id))
  const relGroups = new Map<string, { members: OntologyRelationSpec[]; src: string; dst: string; role: Exclude<RoleKey, 'all'> }>()

  for (const r of props.spec.relations || []) {
    const src = conceptIdOfRaw.get(r.source_concept) || (shouldCollapse ? stripVariant(r.source_concept) : r.source_concept)
    const dst = conceptIdOfRaw.get(r.target_concept) || (shouldCollapse ? stripVariant(r.target_concept) : r.target_concept)
    if (!conceptIds.has(src) || !conceptIds.has(dst)) continue
    const role = normalizedRole(r)
    const family = r.original_type || stripVariant(r.name)
    const key = shouldCollapse ? `${family}::${src}::${dst}` : r.name
    const existing = relGroups.get(key)
    if (existing) {
      existing.members.push(r)
    } else {
      relGroups.set(key, { members: [r], src, dst, role })
    }
  }

  const relations: VisualRelation[] = []
  for (const [id, group] of relGroups.entries()) {
    const primary = group.members[0]!
    const mappings: OntologyMappingSpec[] = []
    let derivedCount = 0
    for (const r of group.members) {
      derivedCount += relationCounts[r.name] || 0
      for (const m of rawRelationMappingsByTarget.value.get(r.name) || []) {
        mappings.push(m)
      }
    }
    relations.push({
      id,
      displayName: group.members.map(relationLabel).find(Boolean) || primary.name,
      technicalNames: group.members.map(r => r.name),
      source: group.src,
      target: group.dst,
      role: group.role,
      variantCount: group.members.length,
      description: group.members.map(r => r.description || '').find(Boolean) || '',
      acyclic: group.members.some(r => Boolean(r.acyclic)),
      multiplicity: primary.multiplicity || null,
      mappings,
      derivedCount,
    })
  }

  return { concepts, relations }
})

const filteredModel = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  const role = roleFilter.value

  let relations = visualModel.value.relations.filter(r => role === 'all' || r.role === role)
  let concepts = visualModel.value.concepts

  if (q) {
    const matched = new Set<string>()
    for (const c of concepts) {
      const hay = [
        c.displayName,
        ...c.technicalNames,
        c.description,
        ...c.surfaceNames,
        ...c.tables,
        ...c.keyNames,
      ].join(' ').toLowerCase()
      if (hay.includes(q)) matched.add(c.id)
    }
    for (const r of relations) {
      const hay = [r.displayName, ...r.technicalNames, r.description].join(' ').toLowerCase()
      if (hay.includes(q)) {
        matched.add(r.source)
        matched.add(r.target)
      }
    }
    concepts = concepts.filter(c => matched.has(c.id))
    const keepIds = new Set(concepts.map(c => c.id))
    relations = relations.filter(r => keepIds.has(r.source) && keepIds.has(r.target))
  } else if (role !== 'all') {
    const activeIds = new Set<string>()
    for (const r of relations) {
      activeIds.add(r.source)
      activeIds.add(r.target)
    }
    concepts = concepts.filter(c => activeIds.has(c.id))
  }

  return { concepts, relations }
})

// Deterministic layered + shelf layout with zero overlap
const baseLayout = computed(() => {
  const concepts = filteredModel.value.concepts
  const relations = filteredModel.value.relations
  const positions = new Map<string, { x: number; y: number }>()
  if (!concepts.length) return { positions, width: 920, height: 520 }

  const adj = new Map<string, Set<string>>()
  const outDeg = new Map<string, number>()
  const inDeg = new Map<string, number>()
  for (const c of concepts) {
    adj.set(c.id, new Set())
    outDeg.set(c.id, 0)
    inDeg.set(c.id, 0)
  }
  for (const r of relations) {
    if (r.source === r.target) continue
    adj.get(r.source)?.add(r.target)
    adj.get(r.target)?.add(r.source)
    outDeg.set(r.source, (outDeg.get(r.source) || 0) + 1)
    inDeg.set(r.target, (inDeg.get(r.target) || 0) + 1)
  }

  const connected = concepts.filter(c => (adj.get(c.id)?.size || 0) > 0)
  const isolated = concepts.filter(c => (adj.get(c.id)?.size || 0) === 0)

  const colGap = 112
  const rowGap = 54
  const startX = 48
  const startY = 48

  let maxRight = 820
  let curY = startY

  if (connected.length) {
    // Rank connected nodes via BFS from highest-outdegree hubs, capped to tidy rows per layer
    const remaining = new Set(connected.map(c => c.id))
    const layers: string[][] = []
    const depthOf = new Map<string, number>()

    const scoreHub = (id: string) => (outDeg.get(id) || 0) * 3 + (inDeg.get(id) || 0)
    while (remaining.size) {
      const seed = [...remaining].sort((a, b) => scoreHub(b) - scoreHub(a) || a.localeCompare(b))[0]!
      const queue: Array<[string, number]> = [[seed, 0]]
      remaining.delete(seed)
      depthOf.set(seed, 0)
      while (queue.length) {
        const [cur, d] = queue.shift()!
        while (layers.length <= d) layers.push([])
        layers[d]!.push(cur)
        const neighbors = [...(adj.get(cur) || [])]
          .filter(n => remaining.has(n))
          .sort((a, b) => scoreHub(b) - scoreHub(a) || a.localeCompare(b))
        for (const nxt of neighbors) {
          remaining.delete(nxt)
          const nextDepth = Math.min(d + 1, 5)
          depthOf.set(nxt, nextDepth)
          queue.push([nxt, nextDepth])
        }
      }
    }

    // Rebalance any overly tall layer into tidy sub-columns (max 6 cards per column)
    const MAX_PER_COL = 6
    const columns: string[][] = []
    for (const layer of layers) {
      for (let i = 0; i < layer.length; i += MAX_PER_COL) {
        columns.push(layer.slice(i, i + MAX_PER_COL))
      }
    }

    let tallest = 0
    columns.forEach((col, colIdx) => {
      const colHeight = col.length * CARD_H + Math.max(0, col.length - 1) * rowGap
      if (colHeight > tallest) tallest = colHeight
      col.forEach((id, rowIdx) => {
        const x = startX + colIdx * (CARD_W + colGap)
        const y = startY + rowIdx * (CARD_H + rowGap)
        positions.set(id, { x, y })
        maxRight = Math.max(maxRight, x + CARD_W + 64)
      })
    })
    curY = startY + tallest + 72
  }

  if (isolated.length) {
    const cols = Math.max(3, Math.min(5, Math.ceil(Math.sqrt(isolated.length))))
    isolated.forEach((c, idx) => {
      const col = idx % cols
      const row = Math.floor(idx / cols)
      const x = startX + col * (CARD_W + 44)
      const y = curY + row * (CARD_H + 36)
      positions.set(c.id, { x, y })
      maxRight = Math.max(maxRight, x + CARD_W + 64)
    })
    const rows = Math.ceil(isolated.length / cols)
    curY += rows * (CARD_H + 36) + 48
  }

  return { positions, width: Math.max(920, maxRight), height: Math.max(520, curY + 40) }
})

function nodePos(id: string): { x: number; y: number } {
  return manualPos[id] || baseLayout.value.positions.get(id) || { x: 48, y: 48 }
}

const activeFocusId = computed(() => selectedNodeId.value || hoveredNodeId.value)

const focusedNeighbors = computed(() => {
  const focus = activeFocusId.value
  if (!focus) return null
  const set = new Set<string>([focus])
  for (const r of filteredModel.value.relations) {
    if (r.source === focus) set.add(r.target)
    if (r.target === focus) set.add(r.source)
  }
  return set
})

interface RenderedEdge {
  rel: VisualRelation
  path: string
  labelX: number
  labelY: number
  color: string
  soft: string
  markerId: string
  highlighted: boolean
  dimmed: boolean
  showLabel: boolean
}

const renderedEdges = computed<RenderedEdge[]>(() => {
  const rels = filteredModel.value.relations
  const pairGroups = new Map<string, VisualRelation[]>()
  for (const r of rels) {
    const key = r.source <= r.target ? `${r.source}::${r.target}` : `${r.target}::${r.source}`
    const list = pairGroups.get(key) || []
    list.push(r)
    pairGroups.set(key, list)
  }

  const focus = activeFocusId.value
  const dense = rels.length > 42
  const out: RenderedEdge[] = []

  for (const group of pairGroups.values()) {
    const count = group.length
    group.forEach((rel, idx) => {
      const src = nodePos(rel.source)
      const dst = nodePos(rel.target)
      const roleStyle = ROLE_META[rel.role]
      const isFocused = Boolean(
        hoveredEdgeId.value === rel.id ||
        (focus && (rel.source === focus || rel.target === focus)),
      )
      const dimmed = Boolean((focus || hoveredEdgeId.value) && !isFocused)

      if (rel.source === rel.target) {
        // Crisp top-right self-loop arc (common for hierarchy parent_of relations)
        const sx = src.x + CARD_W - 36
        const sy = src.y + 2
        const ex = src.x + CARD_W - 4
        const ey = src.y + 34
        const c1x = sx + 8
        const c1y = sy - 54
        const c2x = ex + 58
        const c2y = ey - 10
        const path = `M ${sx} ${sy} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${ex} ${ey}`
        out.push({
          rel,
          path,
          labelX: src.x + CARD_W + 26,
          labelY: src.y - 18,
          color: roleStyle.stroke,
          soft: roleStyle.soft,
          markerId: `ont-arrow-${uid}-${rel.role}`,
          highlighted: isFocused,
          dimmed,
          showLabel: isFocused || !dense,
        })
        return
      }

      const scx = src.x + CARD_W / 2
      const scy = src.y + CARD_H / 2
      const dcx = dst.x + CARD_W / 2
      const dcy = dst.y + CARD_H / 2
      const dx = dcx - scx
      const dy = dcy - scy
      const dist = Math.hypot(dx, dy) || 1
      const ux = dx / dist
      const uy = dy / dist

      // Clip endpoints cleanly to card boundary
      const halfW = CARD_W / 2 + 4
      const halfH = CARD_H / 2 + 4
      const tSrc = Math.min(halfW / (Math.abs(ux) || 1e-4), halfH / (Math.abs(uy) || 1e-4))
      const tDst = Math.min((halfW + 6) / (Math.abs(ux) || 1e-4), (halfH + 6) / (Math.abs(uy) || 1e-4))
      const x1 = scx + ux * tSrc
      const y1 = scy + uy * tSrc
      const x2 = dcx - ux * tDst
      const y2 = dcy - uy * tDst

      const spread = count === 1 ? 18 : (idx - (count - 1) / 2) * 44
      const nx = -uy
      const ny = ux
      const mx = (x1 + x2) / 2 + nx * spread
      const my = (y1 + y2) / 2 + ny * spread
      const path = `M ${x1.toFixed(1)} ${y1.toFixed(1)} Q ${mx.toFixed(1)} ${my.toFixed(1)} ${x2.toFixed(1)} ${y2.toFixed(1)}`
      // Quadratic Bézier midpoint at t = 0.5
      const lx = 0.25 * x1 + 0.5 * mx + 0.25 * x2
      const ly = 0.25 * y1 + 0.5 * my + 0.25 * y2

      out.push({
        rel,
        path,
        labelX: lx,
        labelY: ly,
        color: roleStyle.stroke,
        soft: roleStyle.soft,
        markerId: `ont-arrow-${uid}-${rel.role}`,
        highlighted: isFocused,
        dimmed,
        showLabel: isFocused || !dense,
      })
    })
  }
  // Render highlighted edges last so they sit cleanly on top
  return out.sort((a, b) => Number(a.highlighted) - Number(b.highlighted))
})

const selectedConcept = computed(() =>
  selectedNodeId.value
    ? filteredModel.value.concepts.find(c => c.id === selectedNodeId.value) ||
      visualModel.value.concepts.find(c => c.id === selectedNodeId.value) ||
      null
    : null,
)

const selectedConceptRelations = computed(() => {
  if (!selectedConcept.value) return { outgoing: [] as VisualRelation[], incoming: [] as VisualRelation[] }
  const id = selectedConcept.value.id
  return {
    outgoing: visualModel.value.relations.filter(r => r.source === id),
    incoming: visualModel.value.relations.filter(r => r.target === id && r.source !== id),
  }
})

const conceptLabelMap = computed(() => {
  const map = new Map<string, string>()
  for (const c of visualModel.value.concepts) map.set(c.id, c.displayName)
  return map
})

function toneOf(concept: VisualConcept) {
  return GRAPH_NODE_PALETTE[concept.toneIndex % GRAPH_NODE_PALETTE.length]!
}

function fitToView() {
  Object.keys(manualPos).forEach(k => delete manualPos[k])
  const count = filteredModel.value.concepts.length
  if (count <= 6) {
    zoom.value = 1
  } else if (count <= 18) {
    zoom.value = 0.85
  } else {
    zoom.value = 0.68
  }
  pan.x = 24
  pan.y = 24
}

function zoomBy(delta: number) {
  zoom.value = Math.min(2, Math.max(0.28, Number((zoom.value + delta).toFixed(2))))
}

function onWheel(event: WheelEvent) {
  event.preventDefault()
  const step = event.deltaY < 0 ? 0.1 : -0.1
  zoomBy(step)
}

function onCanvasPointerDown(event: PointerEvent) {
  if (event.button !== 0) return
  draggingCanvas.value = true
  didDragMove = false
  dragStart = { x: event.clientX, y: event.clientY, origX: pan.x, origY: pan.y }
}

function onCardPointerDown(conceptId: string, event: PointerEvent) {
  if (event.button !== 0) return
  event.stopPropagation()
  draggingNodeId.value = conceptId
  didDragMove = false
  const cur = nodePos(conceptId)
  dragStart = { x: event.clientX, y: event.clientY, origX: cur.x, origY: cur.y }
}

function onPointerMove(event: PointerEvent) {
  if (draggingNodeId.value) {
    const dx = (event.clientX - dragStart.x) / zoom.value
    const dy = (event.clientY - dragStart.y) / zoom.value
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) didDragMove = true
    manualPos[draggingNodeId.value] = { x: dragStart.origX + dx, y: dragStart.origY + dy }
  } else if (draggingCanvas.value) {
    const dx = event.clientX - dragStart.x
    const dy = event.clientY - dragStart.y
    if (Math.abs(dx) > 3 || Math.abs(dy) > 3) didDragMove = true
    pan.x = dragStart.origX + dx
    pan.y = dragStart.origY + dy
  }
}

function onPointerUp() {
  draggingCanvas.value = false
  draggingNodeId.value = null
}

function selectCard(conceptId: string) {
  if (didDragMove) return
  selectedNodeId.value = selectedNodeId.value === conceptId ? null : conceptId
}

function clearSelection() {
  if (didDragMove) return
  selectedNodeId.value = null
}

function jumpToConcept(conceptId: string) {
  selectedNodeId.value = conceptId
  const pos = nodePos(conceptId)
  pan.x = Math.round(180 - pos.x * zoom.value)
  pan.y = Math.round(160 - pos.y * zoom.value)
}

function formatMappingSummary(m: OntologyMappingSpec): string {
  if (m.target_kind === 'metadata_column' && m.column) return `列：${m.column}`
  const keys = m.key_columns?.join(', ') || '—'
  const label = m.label_column ? ` · 标签：${m.label_column}` : ''
  const propCount = m.properties_map ? Object.keys(m.properties_map).length : 0
  return `键：${keys}${label}${propCount ? ` · ${propCount} 属性列` : ''}`
}

watch(() => props.spec, () => {
  Object.keys(manualPos).forEach(k => delete manualPos[k])
  if (selectedNodeId.value && !visualModel.value.concepts.some(c => c.id === selectedNodeId.value)) {
    selectedNodeId.value = null
  }
  fitToView()
}, { immediate: true })
</script>

<template>
  <div class="ont-graph-shell" data-testid="ontology-topology-graph">
    <div class="ont-toolbar">
      <div class="ont-toolbar-left">
        <div class="ont-search-box">
          <label class="sr-only" for="ont-graph-search">筛选本体概念或物理表</label>
          <input
            id="ont-graph-search"
            v-model="searchQuery"
            type="search"
            placeholder="搜索中文概念名、标识、别名或物理表…"
          />
        </div>
        <div class="ont-role-pills" role="group" aria-label="按关系语义角色筛选">
          <button
            class="role-pill"
            :class="{ active: roleFilter === 'all' }"
            @click="roleFilter = 'all'"
          >全部 ({{ visualModel.relations.length }})</button>
          <button
            v-for="(meta, key) in ROLE_META"
            :key="key"
            class="role-pill"
            :class="{ active: roleFilter === key }"
            @click="roleFilter = key"
          >
            <span class="role-dot" :style="{ background: meta.stroke }" />
            {{ meta.label }}
          </button>
        </div>
      </div>

      <div class="ont-toolbar-right">
        <label v-if="hasVariants" class="ont-toggle">
          <input v-model="collapseVariants" type="checkbox" />
          <span>按概念家族折叠变体</span>
        </label>
        <div class="zoom-group">
          <button class="btn small" title="缩小" aria-label="缩小" @click="zoomBy(-0.15)">−</button>
          <span class="zoom-readout mono">{{ Math.round(zoom * 100) }}%</span>
          <button class="btn small" title="放大" aria-label="放大" @click="zoomBy(0.15)">+</button>
          <button class="btn small" @click="fitToView">适应画布</button>
        </div>
      </div>
    </div>

    <div class="ont-stage-grid" :class="{ 'has-drawer': Boolean(selectedConcept) }">
      <div
        class="ont-canvas-wrap"
        @wheel="onWheel"
        @pointerdown="onCanvasPointerDown"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointerleave="onPointerUp"
        @click.self="clearSelection"
      >
        <div v-if="!filteredModel.concepts.length" class="ont-empty-canvas">
          <p>当前筛选条件下暂无匹配的本体概念。</p>
          <button v-if="searchQuery || roleFilter !== 'all'" class="btn small" @click="searchQuery = ''; roleFilter = 'all'">
            重置筛选
          </button>
        </div>

        <svg
          v-else
          class="ont-svg"
          :width="Math.max(920, baseLayout.width)"
          :height="Math.max(520, baseLayout.height)"
          role="img"
          aria-label="本体拓扑结构图"
        >
          <defs>
            <pattern :id="`ont-grid-${uid}`" width="24" height="24" patternUnits="userSpaceOnUse">
              <circle cx="1.5" cy="1.5" r="1" fill="#dbe2ec" />
            </pattern>
            <marker
              v-for="(meta, roleKey) in ROLE_META"
              :key="roleKey"
              :id="`ont-arrow-${uid}-${roleKey}`"
              viewBox="0 0 10 10"
              refX="8.5"
              refY="5"
              markerWidth="6.5"
              markerHeight="6.5"
              orient="auto-start-reverse"
            >
              <path d="M 1 1.5 L 9 5 L 1 8.5 z" :fill="meta.stroke" />
            </marker>
            <filter :id="`ont-shadow-${uid}`" x="-10%" y="-10%" width="120%" height="130%">
              <feDropShadow dx="0" dy="2" stdDeviation="3.5" flood-color="#0f172a" flood-opacity="0.07" />
            </filter>
          </defs>

          <rect x="0" y="0" width="100%" height="100%" :fill="`url(#ont-grid-${uid})`" @click="clearSelection" />

          <g :transform="`translate(${pan.x}, ${pan.y}) scale(${zoom})`">
            <!-- Relations layer -->
            <g class="ont-edges-layer">
              <g
                v-for="edge in renderedEdges"
                :key="edge.rel.id"
                class="ont-edge-group"
                :class="{ highlighted: edge.highlighted, dimmed: edge.dimmed }"
                @mouseenter="hoveredEdgeId = edge.rel.id"
                @mouseleave="hoveredEdgeId = null"
              >
                <path
                  :d="edge.path"
                  fill="none"
                  stroke="transparent"
                  stroke-width="14"
                />
                <path
                  :d="edge.path"
                  fill="none"
                  :stroke="edge.color"
                  :stroke-width="edge.highlighted ? 2.4 : 1.5"
                  :stroke-dasharray="edge.rel.role === 'reference' ? '5 3.5' : undefined"
                  :marker-end="`url(#${edge.markerId})`"
                />
                <g v-if="edge.showLabel" :transform="`translate(${edge.labelX}, ${edge.labelY})`">
                  <rect
                    :x="-(Math.min(130, Math.max(54, Array.from(edge.rel.displayName).length * 10 + 18))) / 2"
                    y="-11"
                    :width="Math.min(130, Math.max(54, Array.from(edge.rel.displayName).length * 10 + 18))"
                    height="22"
                    rx="11"
                    :fill="edge.highlighted ? edge.soft : '#ffffff'"
                    :stroke="edge.highlighted ? edge.color : '#e2e8f0'"
                    stroke-width="1"
                  />
                  <text
                    text-anchor="middle"
                    dominant-baseline="central"
                    class="ont-edge-label"
                    :fill="edge.highlighted ? ROLE_META[edge.rel.role].color : '#334155'"
                  >
                    {{ truncateText(edge.rel.displayName, 10) }}
                    <title>{{ edge.rel.displayName }} ({{ edge.rel.technicalNames.join(', ') }})</title>
                  </text>
                </g>
              </g>
            </g>

            <!-- Concept schema cards layer -->
            <g class="ont-nodes-layer">
              <g
                v-for="concept in filteredModel.concepts"
                :key="concept.id"
                class="ont-card"
                :class="{
                  selected: selectedNodeId === concept.id,
                  dimmed: Boolean(focusedNeighbors && !focusedNeighbors.has(concept.id)),
                }"
                :transform="`translate(${nodePos(concept.id).x}, ${nodePos(concept.id).y})`"
                @pointerdown="onCardPointerDown(concept.id, $event)"
                @mouseenter="hoveredNodeId = concept.id"
                @mouseleave="hoveredNodeId = null"
                @click.stop="selectCard(concept.id)"
              >
                <title>{{ concept.displayName }} ({{ concept.technicalNames.join(', ') }}){{ concept.description ? `\n${concept.description}` : '' }}</title>
                <!-- Selection halo -->
                <rect
                  v-if="selectedNodeId === concept.id"
                  x="-4"
                  y="-4"
                  :width="CARD_W + 8"
                  :height="CARD_H + 8"
                  rx="14"
                  fill="none"
                  :stroke="toneOf(concept).fill"
                  stroke-width="2.5"
                  opacity="0.4"
                />
                <!-- Card body -->
                <rect
                  x="0"
                  y="0"
                  :width="CARD_W"
                  :height="CARD_H"
                  rx="11"
                  fill="#ffffff"
                  :stroke="selectedNodeId === concept.id ? toneOf(concept).fill : '#e2e8f0'"
                  :stroke-width="selectedNodeId === concept.id ? 1.8 : 1"
                  :filter="`url(#ont-shadow-${uid})`"
                />
                <!-- Top accent bar -->
                <path
                  :d="`M 11 0 H ${CARD_W - 11} Q ${CARD_W} 0 ${CARD_W} 4 V 5 H 0 V 4 Q 0 0 11 0 Z`"
                  :fill="toneOf(concept).fill"
                />
                <!-- Header: Chinese display name + variant pill -->
                <text x="14" y="27" class="ont-card-title">
                  {{ truncateText(concept.displayName, 12) }}
                </text>
                <g v-if="concept.variantCount > 1" :transform="`translate(${CARD_W - 58}, 13)`">
                  <rect width="46" height="18" rx="9" fill="#fef3c7" stroke="#f59e0b" stroke-width="0.8" />
                  <text x="23" y="12.5" text-anchor="middle" class="ont-card-pill-amber">×{{ concept.variantCount }}变体</text>
                </g>
                <!-- Subheader: Technical identifier -->
                <text x="14" y="45" class="ont-card-tech">
                  {{ truncateText(concept.primaryTechnicalName, 26) }}
                </text>
                <!-- Divider -->
                <line x1="12" y1="55" :x2="CARD_W - 12" y2="55" stroke="#f1f5f9" stroke-width="1" />
                <!-- Key / Property summary -->
                <text x="14" y="72" class="ont-card-meta">
                  键: {{ truncateText(concept.keyNames.join(', ') || '—', 22) }}
                </text>
                <!-- Bottom chips: mappings + derived instance count -->
                <g transform="translate(12, 80)">
                  <rect
                    width="64"
                    height="17"
                    rx="5"
                    :fill="concept.tables.length ? '#ecfdf5' : '#f1f5f9'"
                  />
                  <text
                    x="32"
                    y="12"
                    text-anchor="middle"
                    class="ont-card-chip"
                    :fill="concept.tables.length ? '#047857' : '#64748b'"
                  >
                    {{ concept.tables.length ? `${concept.tables.length} 张表` : '无映射' }}
                  </text>
                </g>
                <g transform="translate(82, 80)">
                  <rect width="52" height="17" rx="5" fill="#f8fafc" stroke="#e2e8f0" stroke-width="0.7" />
                  <text x="26" y="12" text-anchor="middle" class="ont-card-chip" fill="#475569">
                    {{ concept.properties.length }} 属性
                  </text>
                </g>
                <g v-if="concept.derivedCount > 0" transform="translate(140, 80)">
                  <rect width="76" height="17" rx="5" :fill="toneOf(concept).soft" />
                  <text x="38" y="12" text-anchor="middle" class="ont-card-chip" :fill="toneOf(concept).ink">
                    派生 {{ concept.derivedCount }}
                  </text>
                </g>
              </g>
            </g>
          </g>
        </svg>

        <div class="ont-canvas-hud">
          <span>概念 {{ filteredModel.concepts.length }} / {{ visualModel.concepts.length }}</span>
          <span>关系 {{ filteredModel.relations.length }} / {{ visualModel.relations.length }}</span>
          <span>拖拽卡片可调整位置 · 滚轮缩放</span>
        </div>
      </div>

      <!-- Right-hand Concept Schema Inspector Drawer -->
      <aside v-if="selectedConcept" class="ont-drawer" aria-label="本体概念详情">
        <div class="ont-drawer-head">
          <div>
            <h3>{{ selectedConcept.displayName }}</h3>
            <p class="mono muted">{{ selectedConcept.primaryTechnicalName }}</p>
          </div>
          <button class="btn small" aria-label="关闭概念详情" @click="selectedNodeId = null">关闭</button>
        </div>

        <div class="ont-drawer-body">
          <div class="ont-drawer-badges">
            <span class="badge">{{ selectedConcept.kind }}</span>
            <span class="badge">{{ selectedConcept.identityScope }}</span>
            <span v-if="selectedConcept.derivedCount > 0" class="badge blue">
              已派生 {{ selectedConcept.derivedCount }} 个实例
            </span>
            <span v-if="selectedConcept.variantCount > 1" class="badge amber">
              折叠了 {{ selectedConcept.variantCount }} 个同名变体
            </span>
          </div>

          <p v-if="selectedConcept.description" class="ont-drawer-desc">{{ selectedConcept.description }}</p>

          <div v-if="selectedConcept.surfaceNames.length" class="ont-drawer-section">
            <h4>检索别名</h4>
            <div class="chip-wrap">
              <span v-for="s in selectedConcept.surfaceNames" :key="s" class="badge">{{ s }}</span>
            </div>
          </div>

          <div class="ont-drawer-section">
            <h4>身份键与属性槽位（{{ selectedConcept.properties.length }}）</h4>
            <p class="field-hint mono">主键：{{ selectedConcept.keyNames.join(', ') || '—' }}</p>
            <ul v-if="selectedConcept.properties.length" class="ont-drawer-list">
              <li v-for="p in selectedConcept.properties" :key="p.name">
                <strong>{{ p.display_name || p.name }}</strong>
                <span class="mono muted"> {{ p.name }} ({{ p.datatype || 'String' }})</span>
                <span v-if="p.is_label" class="badge blue">标签</span>
              </li>
            </ul>
            <p v-else class="field-hint">尚未定义显式属性槽位。</p>
          </div>

          <div class="ont-drawer-section">
            <h4>物理表映射（{{ selectedConcept.mappings.length }}）</h4>
            <ul v-if="selectedConcept.mappings.length" class="ont-drawer-list">
              <li v-for="(m, idx) in selectedConcept.mappings" :key="m.mapping_id || idx">
                <div class="mono"><strong>{{ m.source_id }}:{{ m.schema }}.{{ m.table }}</strong></div>
                <div class="field-hint mono">{{ formatMappingSummary(m) }}</div>
              </li>
            </ul>
            <p v-else class="field-hint">当前概念未绑定物理表映射。</p>
          </div>

          <div class="ont-drawer-section">
            <h4>关联关系（出边 {{ selectedConceptRelations.outgoing.length }} · 入边 {{ selectedConceptRelations.incoming.length }}）</h4>
            <ul v-if="selectedConceptRelations.outgoing.length || selectedConceptRelations.incoming.length" class="ont-drawer-list">
              <li v-for="r in selectedConceptRelations.outgoing" :key="`out-${r.id}`">
                <button class="rel-jump" @click="jumpToConcept(r.target)">
                  <span class="badge" :style="{ background: ROLE_META[r.role].soft, color: ROLE_META[r.role].color }">
                    {{ ROLE_META[r.role].label }}
                  </span>
                  <span>{{ r.displayName }} → <strong>{{ conceptLabelMap.get(r.target) || r.target }}</strong></span>
                </button>
              </li>
              <li v-for="r in selectedConceptRelations.incoming" :key="`in-${r.id}`">
                <button class="rel-jump" @click="jumpToConcept(r.source)">
                  <span class="badge" :style="{ background: ROLE_META[r.role].soft, color: ROLE_META[r.role].color }">
                    {{ ROLE_META[r.role].label }}
                  </span>
                  <span><strong>{{ conceptLabelMap.get(r.source) || r.source }}</strong> → {{ r.displayName }}</span>
                </button>
              </li>
            </ul>
            <p v-else class="field-hint">当前概念暂无相连关系。</p>
          </div>

          <div class="ont-drawer-actions">
            <button class="btn primary small" @click="emit('edit-concept', selectedConcept.primaryTechnicalName)">
              在 YAML 中定位编辑
            </button>
          </div>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.ont-graph-shell {
  display: grid;
  gap: 10px;
}
.ont-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.ont-toolbar-left, .ont-toolbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ont-search-box input {
  width: 240px;
  max-width: 100%;
  font-size: 12.5px;
  padding: 6px 10px;
}
.ont-role-pills {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.role-pill {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--line, #e2e8f0);
  background: #ffffff;
  color: var(--ink, #334155);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.14s ease;
}
.role-pill:hover {
  border-color: #cbd5e1;
  background: #f8fafc;
}
.role-pill.active {
  border-color: #1e293b;
  background: #0f172a;
  color: #ffffff;
}
.role-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
}
.ont-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: var(--ink, #334155);
  cursor: pointer;
}
.zoom-group {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.zoom-readout {
  min-width: 42px;
  text-align: center;
  font-size: 12px;
  color: var(--muted, #64748b);
}
.ont-stage-grid {
  display: grid;
  grid-template-columns: 1fr;
  gap: 12px;
  align-items: start;
}
.ont-stage-grid.has-drawer {
  grid-template-columns: minmax(0, 1fr) 330px;
}
@media (max-width: 980px) {
  .ont-stage-grid.has-drawer {
    grid-template-columns: 1fr;
  }
}
.ont-canvas-wrap {
  position: relative;
  height: 560px;
  border: 1px solid var(--line, #e2e8f0);
  border-radius: 12px;
  background: #fafbfd;
  overflow: hidden;
  cursor: grab;
  user-select: none;
}
.ont-canvas-wrap:active {
  cursor: grabbing;
}
.ont-svg {
  display: block;
  width: 100%;
  height: 100%;
}
.ont-empty-canvas {
  display: grid;
  place-items: center;
  align-content: center;
  gap: 10px;
  height: 100%;
  color: var(--muted, #64748b);
}
.ont-edge-group {
  transition: opacity 0.16s ease;
}
.ont-edge-group.dimmed {
  opacity: 0.16;
}
.ont-edge-label {
  font-size: 10.5px;
  font-weight: 500;
  pointer-events: none;
}
.ont-card {
  cursor: pointer;
  transition: opacity 0.16s ease;
}
.ont-card.dimmed {
  opacity: 0.25;
}
.ont-card-title {
  font-size: 13.5px;
  font-weight: 650;
  fill: #0f172a;
}
.ont-card-tech {
  font-size: 10.5px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  fill: #64748b;
}
.ont-card-meta {
  font-size: 11px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  fill: #475569;
}
.ont-card-chip {
  font-size: 10px;
  font-weight: 600;
}
.ont-card-pill-amber {
  font-size: 9.5px;
  font-weight: 600;
  fill: #b45309;
}
.ont-canvas-hud {
  position: absolute;
  left: 12px;
  bottom: 10px;
  display: flex;
  gap: 12px;
  padding: 5px 10px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.92);
  border: 1px solid #e2e8f0;
  font-size: 11.5px;
  color: #64748b;
  backdrop-filter: blur(6px);
  pointer-events: none;
}
.ont-drawer {
  border: 1px solid var(--line, #e2e8f0);
  border-radius: 12px;
  background: #ffffff;
  max-height: 560px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.ont-drawer-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  padding: 14px 16px;
  border-bottom: 1px solid var(--line-subtle, #f1f5f9);
}
.ont-drawer-head h3 {
  margin: 0;
  font-size: 15px;
  color: #0f172a;
}
.ont-drawer-head p {
  margin: 2px 0 0;
  font-size: 11.5px;
}
.ont-drawer-body {
  padding: 14px 16px;
  overflow-y: auto;
  display: grid;
  gap: 14px;
}
.ont-drawer-badges, .chip-wrap {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.ont-drawer-desc {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.55;
  color: #334155;
}
.ont-drawer-section h4 {
  margin: 0 0 6px;
  font-size: 12px;
  font-weight: 650;
  color: #475569;
  text-transform: uppercase;
  letter-spacing: 0.02em;
}
.ont-drawer-list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: grid;
  gap: 6px;
  font-size: 12.5px;
}
.ont-drawer-list li {
  padding: 6px 8px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid #f1f5f9;
}
.rel-jump {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  text-align: left;
  background: transparent;
  border: none;
  padding: 0;
  font-size: 12px;
  color: #1e293b;
  cursor: pointer;
}
.rel-jump:hover {
  color: #2563eb;
}
.ont-drawer-actions {
  padding-top: 4px;
  display: flex;
  justify-content: flex-end;
}
</style>
