// src/coords.js

// "41.2586, -95.9378" as copied from a map app -> { lat, lon }, or null if it
// isn't a usable position. 0,0 is how "no position" is written everywhere else.
export function parseLatLon(text) {
  const m = /^\s*\(?\s*([+-]?\d+(?:\.\d+)?)°?\s*[,\s]\s*([+-]?\d+(?:\.\d+)?)°?\s*\)?\s*$/.exec(text || '')
  if (!m) return null
  const lat = Number(m[1]), lon = Number(m[2])
  if (Math.abs(lat) > 90 || Math.abs(lon) > 180 || (lat === 0 && lon === 0)) return null
  return { lat, lon }
}
