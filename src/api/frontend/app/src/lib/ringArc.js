export const RING_ARCS = [
  { start: -141.7, x1: 29.12, y1: 36.87, x2: 102.83, y2: 36.81 },
  { start: -21.7, x1: 109.67, y1: 48.62, x2: 72.87, y2: 112.5 },
  { start: 98.3, x1: 59.22, y1: 112.51, x2: 22.3, y2: 48.7 },
]

const RING_SPAN = 103.3
const RING_STEPS = 44
const RING_START_HALF = 1.95
const RING_END_HALF = 3.95

export function taperedArcPath(startDeg) {
  const R = 47
  const CX = 66
  const CY = 66
  const pt = (ang, rad) => [
    CX + rad * Math.cos((ang * Math.PI) / 180),
    CY + rad * Math.sin((ang * Math.PI) / 180),
  ]
  const fmt = (p) => p[0].toFixed(2) + ' ' + p[1].toFixed(2)
  const outer = []
  const inner = []
  for (let k = 0; k <= RING_STEPS; k++) {
    const t = k / RING_STEPS
    const ang = startDeg + RING_SPAN * t
    const half = RING_START_HALF + (RING_END_HALF - RING_START_HALF) * t
    outer.push(pt(ang, R + half))
    inner.push(pt(ang, R - half))
  }
  let d = 'M' + fmt(outer[0])
  for (let k = 1; k <= RING_STEPS; k++) d += 'L' + fmt(outer[k])
  d +=
    'A' +
    RING_END_HALF +
    ' ' +
    RING_END_HALF +
    ' 0 0 1 ' +
    fmt(inner[RING_STEPS])
  for (let k = RING_STEPS - 1; k >= 0; k--) d += 'L' + fmt(inner[k])
  d +=
    'A' +
    RING_START_HALF +
    ' ' +
    RING_START_HALF +
    ' 0 0 1 ' +
    fmt(outer[0]) +
    'Z'
  return d
}