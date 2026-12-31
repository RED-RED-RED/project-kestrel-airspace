// src/components/NodeLocations.jsx
// Settings group: for each node, use its own GPS or a location set by hand
// (indoors, or anywhere the GPS gets no usable fix).
import { useState } from 'react'
import { apiFetch } from '../auth'
import { parseLatLon } from '../coords'
import { useStore, selectAllNodes, useUnits } from '../store/useStore'

const FT_PER_M = 3.28084
const pair = p => (p?.lat != null && p?.lon != null ? `${p.lat.toFixed(6)}, ${p.lon.toFixed(6)}` : '')

export default function NodeLocations() {
  const nodes = useStore(selectAllNodes)
  return (
    <div className="st-group">
      <style>{css}</style>
      <div className="st-group-head">Node location</div>
      <div className="st-testmsg">
        For a node indoors or without a GPS fix, set its location by hand. It is used for
        everything the node reports, until you switch back to node GPS.
      </div>
      {nodes.length === 0 && <div className="st-testmsg">No nodes have reported yet.</div>}
      {nodes.map(n => <NodeRow key={n.node_id} node={n} />)}
    </div>
  )
}

function NodeRow({ node }) {
  const imperial = useUnits()
  const unit = imperial ? 'ft' : 'm'
  const altText = m => (m == null ? '' : String(Math.round(imperial ? m * FT_PER_M : m)))
  const gps = node.gps_position
  const inUse = node.location_source || 'gps'

  // null = not edited: show what the server has
  const [edit, setEdit] = useState(null)
  const [busy, setBusy] = useState(false)
  const [msg, setMsg] = useState(null)

  const saved = {
    source: inUse,
    coords: pair(node.manual_position),
    alt: altText(node.manual_position?.alt),
    unit,
  }
  const form = edit || saved
  const change = patch => { setEdit({ ...form, ...patch }); setMsg(null) }

  async function save() {
    const body = { source: form.source }
    if (form.source === 'manual') {
      const at = parseLatLon(form.coords)
      if (!at) return setMsg({ bad: true, text: 'Enter latitude, longitude, for example 41.258610, -95.937790' })
      const alt = form.alt.trim() === '' ? null : Number(form.alt)
      if (Number.isNaN(alt)) return setMsg({ bad: true, text: 'Elevation must be a number, or blank' })
      Object.assign(body, at, { alt: alt == null ? null : form.unit === 'ft' ? alt / FT_PER_M : alt })
    }
    setBusy(true)
    try {
      const r = await apiFetch(`/api/nodes/${encodeURIComponent(node.node_id)}/location`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      })
      if (!r.ok) throw new Error(r.status === 422 ? 'coordinates or elevation out of range' : `HTTP ${r.status}`)
      const { location_source, manual_position } = await r.json()
      // Show it now; the next live update carries the same
      useStore.setState(s => ({ nodes: { ...s.nodes, [node.node_id]: {
        ...s.nodes[node.node_id], location_source,
        manual_position: manual_position || s.nodes[node.node_id]?.manual_position,
      } } }))
      setEdit(null)
      setMsg({ text: body.source === 'manual' ? 'Saved. Using this location.' : 'Saved. Using node GPS.' })
    } catch (e) { setMsg({ bad: true, text: `Not saved: ${e.message}` }) }
    setBusy(false)
  }

  return (
    <div className="nl-row">
      <div className="nl-line">
        <span className="nl-name">{node.node_id}</span>
        <select aria-label={`${node.node_id} location source`} value={form.source}
                onChange={e => change({ source: e.target.value })}>
          <option value="gps">Node GPS</option>
          <option value="manual">Set by hand</option>
        </select>
        {form.source === 'manual' && (<>
          <input className="nl-coords" type="text" placeholder="latitude, longitude"
                 aria-label={`${node.node_id} coordinates`}
                 value={form.coords} onChange={e => change({ coords: e.target.value })} />
          <input className="nl-alt" type="text" inputMode="decimal" placeholder="elevation"
                 aria-label={`${node.node_id} elevation in ${form.unit}`}
                 value={form.alt} onChange={e => change({ alt: e.target.value })} />
          <span>{form.unit}</span>
        </>)}
        <button className="st-test" onClick={save} disabled={busy || !edit}>{busy ? 'Saving…' : 'Save'}</button>
      </div>
      <div className="nl-note">
        {pair(gps)
          ? <>Last GPS position: {pair(gps)}{gps.alt != null && `, ${altText(gps.alt)} ${unit}`}</>
          : 'No GPS position reported yet'}
        {form.source === 'manual' && pair(gps) && (
          <button className="nl-link" onClick={() => change({ coords: pair(gps), alt: altText(gps.alt), unit })}>
            Copy it here
          </button>
        )}
      </div>
      {form.source === 'manual' && (
        <div className="nl-note">
          Elevation is the ground height above sea level. Left blank, heights estimated from this
          node and its low-aircraft alerts are off.
        </div>
      )}
      {msg && <div className={`nl-note ${msg.bad ? 'nl-bad' : 'nl-ok'}`} role="status">{msg.text}</div>}
    </div>
  )
}

const css = `
.nl-row { padding:6px 0; border-bottom:1px dotted var(--bg-border); font-family:var(--mono);
  font-size:11px; color:var(--text-secondary); }
.nl-line { display:flex; align-items:center; flex-wrap:wrap; gap:6px 8px; }
.nl-name { min-width:60px; color:var(--text); }
.nl-line select, .nl-line input { background:var(--bg1); border:1px solid var(--bg-border);
  color:var(--text); font-family:var(--mono); font-size:11px; padding:3px 6px; border-radius:3px; }
.nl-coords { flex:1; min-width:180px; max-width:240px; }
.nl-alt { width:76px; }
.nl-line .st-test:disabled { opacity:0.5; cursor:default; }
.nl-note { font-size:10px; color:var(--muted); margin-top:4px; }
.nl-link { background:none; border:none; padding:0 0 0 8px; color:var(--steel-blue-light);
  font-family:var(--mono); font-size:10px; text-decoration:underline; cursor:pointer; }
.nl-bad { color:var(--threat-high); }
.nl-ok { color:var(--threat-low); }
`
