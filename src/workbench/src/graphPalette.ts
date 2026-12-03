/** Curated categorical node palette inspired by Neo4j Bloom, Observable Plot, and AntV G6. */
export interface NodeTone {
  fill: string
  stroke: string
  soft: string
  ring: string
  ink: string
}

export const GRAPH_NODE_PALETTE: readonly NodeTone[] = [
  { fill: '#3b6cf6', stroke: '#2450cc', soft: '#eff4ff', ring: 'rgba(59, 108, 246, 0.24)', ink: '#1d4ed8' },
  { fill: '#109872', stroke: '#0a7557', soft: '#ecfdf5', ring: 'rgba(16, 152, 114, 0.24)', ink: '#047857' },
  { fill: '#7c5ce6', stroke: '#5d3ec4', soft: '#f5f3ff', ring: 'rgba(124, 92, 230, 0.24)', ink: '#6d28d9' },
  { fill: '#d9822b', stroke: '#b26316', soft: '#fffbeb', ring: 'rgba(217, 130, 43, 0.24)', ink: '#b45309' },
  { fill: '#0e8fa3', stroke: '#096d7d', soft: '#ecfeff', ring: 'rgba(14, 143, 163, 0.24)', ink: '#0e7490' },
  { fill: '#dc4c64', stroke: '#b53249', soft: '#fff1f2', ring: 'rgba(220, 76, 100, 0.24)', ink: '#be123c' },
  { fill: '#628f2f', stroke: '#496e1f', soft: '#f7fee7', ring: 'rgba(98, 143, 47, 0.24)', ink: '#4d7c0f' },
  { fill: '#526582', stroke: '#3a4a63', soft: '#f1f5f9', ring: 'rgba(82, 101, 130, 0.24)', ink: '#334155' },
] as const

export function toneForKind(kind: string, kinds: readonly string[]): NodeTone {
  const index = Math.max(0, kinds.indexOf(kind))
  return GRAPH_NODE_PALETTE[index % GRAPH_NODE_PALETTE.length]!
}

/** Short 1-2 character monogram rendered cleanly inside materialized nodes. */
export function nodeMonogram(label: string, kind: string): string {
  const source = (label || kind || '?').trim()
  if (!source) return '?'
  const first = Array.from(source)[0] || '?'
  if (/[\u4e00-\u9fff]/.test(first)) return first
  const words = source.split(/[\s_.:/-]+/).filter(Boolean)
  if (words.length >= 2) {
    return (words[0]![0]! + words[1]![0]!).toUpperCase()
  }
  return source.slice(0, 2).toUpperCase()
}
