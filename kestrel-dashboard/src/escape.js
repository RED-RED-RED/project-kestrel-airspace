// src/escape.js
// Leaflet popups, tooltips and icons are built as HTML strings, and much of
// what goes in them (drone and operator IDs, callsigns) is whatever a
// transmitter chose to send. Escape it first.

const MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }
export const esc = v => typeof v === 'string' ? v.replace(/[&<>"']/g, ch => MAP[ch]) : v

// Copy of a record with its strings (and lists of strings) escaped.
export const safe = o => Object.fromEntries(
  Object.entries(o).map(([k, v]) => [k, Array.isArray(v) ? v.map(esc) : esc(v)]))
