import { expect, it } from 'vitest'
import { parseLatLon } from '../src/coords'

it('reads a position pasted from a map app', () => {
  const at = { lat: 41.2586, lon: -95.9378 }
  for (const t of ['41.2586, -95.9378', '41.2586,-95.9378', ' 41.2586 -95.9378 ', '(41.2586, -95.9378)',
                   '41.2586°, -95.9378°']) expect(parseLatLon(t)).toEqual(at)
})

it('refuses anything it could misread', () => {
  for (const t of ['', '41.2586', '0, 0', '95.9, 41.2', '41, -181', '41.2 N, 95.9 W', '41 15 30, -95 56 16',
                   '41.2, -95.9, 300']) expect(parseLatLon(t)).toBeNull()
})
