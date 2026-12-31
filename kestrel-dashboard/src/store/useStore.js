// src/store/useStore.js
import { create } from 'zustand'
import { apiFetch, getKey, saveKey, onDenied } from '../auth'

const WS_URL = (window.location.protocol === 'https:' ? 'wss://' : 'ws://')
  + window.location.host + '/ws'
const WS_UNAUTHORIZED = 4401      // same code as the server's websocket.py

const STALE_AFTER_S    = 5        // the server sends the live picture twice a second
const THREAT_EXPIRE_S  = 30       // drop polled scores and estimates older than this
const REQUEST_LIMIT_MS = 10000    // give up on a request the server never answers
const RESEED_MS        = 10000    // retry loading the packet history

// ── Threat helpers ─────────────────────────────────────────────────────────
export const threatColor = (score) => {
  if (score == null) return 'var(--text-muted)'
  if (score >= 70)   return 'var(--threat-high)'
  if (score >= 40)   return 'var(--threat-med)'
  return 'var(--threat-low)'
}
export const threatBg = (score) => {
  if (score == null) return 'transparent'
  if (score >= 70)   return 'var(--threat-high-bg)'
  if (score >= 40)   return 'var(--threat-med-bg)'
  return 'var(--threat-low-bg)'
}
export const threatLabel = (score) => {
  if (score == null) return '—'
  if (score >= 70)   return 'HIGH'
  if (score >= 40)   return 'MED'
  return 'LOW'
}

export const FACTOR_LABELS = {
  no_operator_id:       { label: 'No Operator ID',    weight: 30 },
  position_mismatch:    { label: 'Position Mismatch',  weight: 25 },
  high_altitude_no_rid: { label: 'High Alt / No RID',  weight: 15 },
  unknown_ua_type:      { label: 'Unknown UA Type',    weight:  8 },
  single_node_only:     { label: 'Single Node Only',   weight:  7 },
  high_speed:           { label: 'Speed Anomaly',      weight:  8 },
  stale_gps:            { label: 'Stale GPS',          weight:  4 },
  no_description:       { label: 'No Self-ID',         weight:  3 },
}

// Feeds outside the live connection, as the top bar names them
const FEED_LABELS = { threats: 'Threat scores', health: 'Server health', packets: 'Packet history' }

const limited = () => ({ signal: AbortSignal.timeout(REQUEST_LIMIT_MS) })

// Returns null once the server confirms, else what went wrong ('' for a refused
// key, which brings up the key prompt instead).
async function postAck(url) {
  try {
    const res = await apiFetch(url, { method: 'POST', ...limited() })
    if (res.ok) return null
    return res.status === 401 ? '' : `the server reported an error (${res.status}).`
  } catch { return 'no answer from the server.' }
}

export const useStore = create((set, get) => ({
  imperial: true,
  toggleUnits: () => set(s => ({ imperial: !s.imperial })),
  // ── Connection ──────────────────────────────────────────────────────────
  wsStatus:  'disconnected',
  wsRetries: 0,
  _ws:       null,
  authNeeded: false,      // the server wants an API key we don't have (or refused ours)
  authError:  '',

  // ── Live data ───────────────────────────────────────────────────────────
  drones:        {},      // drone_id → DroneTrack (includes threat + mlat fields)
  nodes:         {},      // node_id  → Node
  alerts:        [],      // AlertOut[], max 200
  recentPackets: [],      // raw detection + rf events, max 150
  rfContacts:    {},      // contact_id → RFContact (SDR-classified links)
  aircraft:      [],      // crewed aircraft (ADS-B), list from server, ~1 Hz, TTL'd
  detectionRate: 0,
  lastStateAt:   null,    // when the last live state arrived, by this browser's clock
  feedFails:     {},      // feed → failed requests in a row (see FEED_LABELS)
  liveActiveS:   120,     // age (s) under which a contact is "live"; older = stale/dimmed
  dismissed:     {},      // id → true: manually hidden from the live map until it drops out

  // ── Alert acknowledgment ────────────────────────────────────────────────
  acking:        {},      // alert id → true: sent, no answer yet
  ackingAll:     false,
  acked:         {},      // alert id → true: confirmed, but a live state on its way may still list it
  ackError:      '',

  // ── Threat / MLAT (polled from REST, merged into drones) ────────────────
  threatData:    {},      // drone_id → { threat_score, threat_level, threat_factors,
                          //              mlat_lat, mlat_lon, mlat_radius_m,
                          //              mlat_mismatch_m, spoof_confidence }
  threatAt:      null,    // when threatData arrived
  _threatPollTimer: null,

  // ── Server health (polled from /health) ─────────────────────────────────
  serverHealth:       null,   // { cpu_pct, mem_pct, disk_pct, db, mqtt }
  _healthPollTimer:   null,

  // ── UI ──────────────────────────────────────────────────────────────────
  selectedDroneId: null,
  selectedNodeId:  null,
  activePanel:     'map',   // 'map' | 'threats' | 'packets'
  showMlatLayer:   true,    // toggle MLAT overlays on map
  showAircraftLayer: true,  // toggle crewed-aircraft (ADS-B) layer on map

  // ── WebSocket ───────────────────────────────────────────────────────────
  connect() {
    if (get().wsStatus !== 'disconnected') return
    set({ wsStatus: 'connecting' })
    const ws = new WebSocket(WS_URL)

    let ready = false
    set({ _ws: ws })

    ws.onopen = () => {
      const key = getKey()
      if (key) ws.send(JSON.stringify({ type: 'auth', key }))    // ignored if the server has no key
    }
    ws.onmessage = (e) => {
      if (!ready) {                                              // first message: we're let in
        ready = true
        set({ wsStatus: 'connected', wsRetries: 0, authNeeded: false, authError: '' })
        get()._startThreatPoll()
        get()._startHealthPoll()
        get()._seedPacketFeed(ws)
      }
      try { get()._handleMessage(JSON.parse(e.data)) }
      catch (err) { console.error('Live message not applied', err) }   // the top bar turns stale
    }
    ws.onclose = (e) => {
      set({ wsStatus: 'disconnected', _ws: null })
      get()._stopThreatPoll()
      get()._stopHealthPoll()
      if (e.code === WS_UNAUTHORIZED) {                          // wait for a key instead of retrying
        set({ authNeeded: true, authError: getKey() ? 'That key was not accepted.' : '' })
        return
      }
      if (get().authNeeded) set({ authError: 'Could not reach the server. Retrying…' })
      const retries = get().wsRetries
      const delay = Math.min(1000 * Math.pow(2, retries), 30000)
      setTimeout(() => { set({ wsRetries: retries + 1 }); get().connect() }, delay)
    }
    ws.onerror = () => ws.close()
  },

  submitKey(key) {
    saveKey(key)
    set({ authError: '', wsRetries: 0 })
    get().connect()
  },

  // Forget the key in this browser. Reconnecting without it brings up the prompt.
  forgetKey() {
    saveKey('')
    get()._ws?.close()
  },

  _handleMessage(msg) {
    switch (msg.type) {
      case 'live_state':    return get()._applyLiveState(msg.payload)
      case 'detection':     return get()._addPacket(msg.payload)
      case 'rf_detection':  return get()._addRfDetection(msg.payload)
      case 'alert':         return get()._addAlert(msg.payload)
      case 'node_update':   return get()._updateNode(msg.payload)
    }
  },

  _applyLiveState(payload) {
    const drones = {}
    // Scores the poll can no longer refresh must not pass for current ones
    const td = Date.now() - get().threatAt < THREAT_EXPIRE_S * 1000 ? get().threatData : {}
    for (const d of payload.drones || []) {
      drones[d.drone_id] = { ...d, ...(td[d.drone_id] || {}) }
    }
    const nodes = {}
    for (const n of payload.nodes || []) nodes[n.node_id] = n
    const rfContacts = {}
    for (const c of payload.rf_contacts || []) rfContacts[c.contact_id] = c

    // Keep a dismissal only while its target is still present. Once a contact
    // drops out of the live set, clear its dismissal so that if it returns
    // later (a genuinely new pass) it shows again.
    const present = new Set([...Object.keys(drones), ...Object.keys(rfContacts)])
    const prevDismissed = get().dismissed
    const dismissed = {}
    for (const id of Object.keys(prevDismissed)) {
      if (present.has(id)) dismissed[id] = true
    }

    // An acknowledged alert can still be in a live state that was already on its way
    const listed = payload.recent_alerts || []
    const acked = {}
    for (const a of listed) if (get().acked[a.id]) acked[a.id] = true

    set({ drones, nodes, rfContacts, dismissed, acked,
          aircraft: payload.aircraft || [],
          alerts: listed.filter(a => !acked[a.id]),
          detectionRate: payload.detection_rate || 0,
          liveActiveS: payload.live_active_s ?? get().liveActiveS,
          lastStateAt: Date.now() })
  },

  // Hide a drone or RF contact from the live map/lists until it drops out of
  // the live set (then a fresh detection brings it back).
  dismissContact(id) {
    if (!id) return
    set(s => ({ dismissed: { ...s.dismissed, [id]: true } }))
  },

  _addPacket(pkt) {
    set(s => ({ recentPackets: [pkt, ...s.recentPackets].slice(0, 150) }))
  },

  _addRfDetection(pkt) {
    // Update the live contact map and push a feed row tagged kind:'rf'.
    set(s => {
      const existing = s.rfContacts[pkt.contact_id] || {}
      return {
        rfContacts: {
          ...s.rfContacts,
          [pkt.contact_id]: {
            ...existing,
            contact_id:   pkt.contact_id,
            signal_type:  pkt.signal_type,
            band:         pkt.band,
            center_freq_hz: pkt.center_freq_hz,
            last_rssi:    pkt.rssi,
            confidence:   pkt.confidence,
            correlated:   pkt.correlated,
            correlated_drone_id: pkt.correlated_drone_id,
            compliant:    pkt.compliant,
            threat_score: pkt.threat_score,
            threat_level: pkt.threat_level,
            est_lat:      pkt.est_lat,
            est_lon:      pkt.est_lon,
            est_radius_m: pkt.est_radius_m,
            last_seen:    pkt.ts,
            detecting_nodes: Array.from(new Set([
              ...(existing.detecting_nodes || []), pkt.node_id])),
            active_nodes: pkt.active_nodes ?? existing.active_nodes,
          }
        },
        recentPackets: [{ kind: 'rf', ...pkt }, ...s.recentPackets].slice(0, 150),
      }
    })
  },
  _addAlert(alert) {
    set(s => ({ alerts: [alert, ...s.alerts].slice(0, 200) }))
  },
  _updateNode(payload) {
    set(s => ({
      nodes: {
        ...s.nodes,
        [payload.node_id]: {
          ...(s.nodes[payload.node_id] || {}),
          node_id: payload.node_id,
          status:  payload.status,
          ...(payload.data?.system || {}),
          ...(payload.data?.gps ? {
            // null until the node's first fix: keep the last known position
            lat: payload.data.gps.lat ?? s.nodes[payload.node_id]?.lat,
            lon: payload.data.gps.lon ?? s.nodes[payload.node_id]?.lon,
            gps: payload.data.gps } : {}),
          // Full per-radio status rides on some heartbeats only; keep the last one
          ...(Array.isArray(payload.data?.radio_status)
            ? { radio_status: payload.data.radio_status, radio_status_at: new Date().toISOString() } : {}),
        }
      }
    }))
  },

  // Count failed requests per feed, so the top bar can name the ones not updating
  _feedResult(feed, ok) {
    const n = get().feedFails[feed] || 0
    if (ok && !n) return
    set(s => ({ feedFails: { ...s.feedFails, [feed]: ok ? 0 : n + 1 } }))
  },

  // ── Threat polling ───────────────────────────────────────────────────────
  _startThreatPoll() {
    get()._stopThreatPoll()
    const tick = async () => {
      try {
        const res = await apiFetch('/api/analysis/threats?limit=100', limited())
        if (!res.ok) return get()._feedResult('threats', false)
        const rows = await res.json()
        const td = {}
        for (const r of rows) {
          td[r.drone_id] = {
            threat_score:     r.threat_score,
            threat_level:     r.threat_level,
            threat_factors:   r.threat_factors,
            mlat_lat:         r.mlat_lat,
            mlat_lon:         r.mlat_lon,
            mlat_radius_m:    r.mlat_radius_m,
            mlat_mismatch_m:  r.mlat_mismatch_m,
            spoof_confidence: r.spoof_confidence,
            mlat_node_count:  r.mlat_node_count,
            mlat_fit_error_m: r.mlat_fit_error_m,
            mlat_quality:     r.mlat_quality,
          }
        }
        set({ threatData: td, threatAt: Date.now() })
        get()._feedResult('threats', true)
        // Merge into existing drones map
        set(s => {
          const drones = { ...s.drones }
          for (const [id, threat] of Object.entries(td)) {
            if (drones[id]) drones[id] = { ...drones[id], ...threat }
          }
          return { drones }
        })
      } catch { get()._feedResult('threats', false) }
    }
    tick()
    const timer = setInterval(tick, 3000)   // poll every 3 s
    set({ _threatPollTimer: timer })
  },

  _stopThreatPoll() {
    const t = get()._threatPollTimer
    if (t) { clearInterval(t); set({ _threatPollTimer: null }) }
  },

  // ── Server health polling ────────────────────────────────────────────────
  _startHealthPoll() {
    get()._stopHealthPoll()
    const tick = async () => {
      try {
        const res = await fetch('/health', limited())
        if (res.ok) set({ serverHealth: await res.json() })
        get()._feedResult('health', res.ok)
      } catch { get()._feedResult('health', false) }
    }
    tick()
    set({ _healthPollTimer: setInterval(tick, 10000) })
  },
  _stopHealthPoll() {
    const t = get()._healthPollTimer
    if (t) { clearInterval(t); set({ _healthPollTimer: null }) }
  },

  // ── Seed packet feed from DB on connect ─────────────────────────────────
  async _seedPacketFeed(ws) {
    get()._seedRfContacts()
    try {
      const res = await apiFetch('/api/detections?limit=150', limited())
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const rows = await res.json()
      const packets = rows.map(r => ({
        ts:        new Date(r.detected_at).getTime() / 1000,
        node_id:   r.node_id,
        transport: r.transport,
        drone_id:  r.drone_id,
        rssi:      r.rssi,
        alt_baro:  r.alt_baro,
        agl_m:     r.agl_m,
        agl_src:   r.agl_src,
        speed_h:   r.speed_h,
        status:    r.status,
      }))
      // Rows that came in live meanwhile are in the history too, except RF ones
      const newest = packets[0]?.ts ?? 0
      set(s => ({
        recentPackets: [...s.recentPackets.filter(p => p.kind === 'rf' || p.ts > newest), ...packets]
          .sort((a, b) => b.ts - a.ts).slice(0, 150)
      }))
      get()._feedResult('packets', true)
    } catch {
      get()._feedResult('packets', false)
      setTimeout(() => { if (get()._ws === ws) get()._seedPacketFeed(ws) }, RESEED_MS)
    }
  },

  // Seed RF contacts so the RF layer isn't empty until the first live_state,
  // which also makes up for a failure here.
  async _seedRfContacts() {
    try {
      const res = await apiFetch('/api/rf/contacts?active_only=true&limit=200')
      if (res.ok) {
        const rows = await res.json()
        const rfContacts = {}
        for (const c of rows) rfContacts[c.contact_id] = c
        set({ rfContacts })
      }
    } catch {}
  },

  // ── Alert actions ────────────────────────────────────────────────────────
  async acknowledgeAlert(id) {
    // The alert stays listed until the server confirms. If it points at an RF
    // contact (ref_id), that contact's map point is then hidden too, so
    // acknowledging clears the clutter.
    if (get().acking[id]) return
    const refId = get().alerts.find(a => a.id === id)?.ref_id
    set(s => ({ acking: { ...s.acking, [id]: true }, ackError: '' }))
    const problem = await postAck(`/api/alerts/${id}/acknowledge`)
    set(s => {
      const { [id]: _, ...acking } = s.acking
      return { acking }
    })
    if (problem == null) {
      get()._confirmAcked([id])
      if (refId) get().dismissContact(refId)
    } else if (problem) set({ ackError: `Alert not dismissed: ${problem}` })
  },
  async acknowledgeAll() {
    if (get().ackingAll) return
    const ids = get().alerts.map(a => a.id)
    set({ ackingAll: true, ackError: '' })
    const problem = await postAck('/api/alerts/acknowledge-all')
    set({ ackingAll: false })
    if (problem == null) get()._confirmAcked(ids)
    else if (problem) set({ ackError: `Alerts not dismissed: ${problem}` })
  },
  clearAckError() { set({ ackError: '' }) },

  _confirmAcked(ids) {
    const done = Object.fromEntries(ids.map(id => [id, true]))
    set(s => ({ acked: { ...s.acked, ...done }, alerts: s.alerts.filter(a => !done[a.id]) }))
  },

  // ── UI actions ───────────────────────────────────────────────────────────
  selectDrone(id)       { set({ selectedDroneId: id, selectedNodeId: null }) },
  selectNode(id)        { set({ selectedNodeId: id, selectedDroneId: null }) },
  clearSelection()      { set({ selectedDroneId: null, selectedNodeId: null }) },
  setPanel(p)           { set({ activePanel: p }) },
  toggleMlatLayer()     { set(s => ({ showMlatLayer: !s.showMlatLayer })) },
  toggleAircraftLayer() { set(s => ({ showAircraftLayer: !s.showAircraftLayer })) },
}))

// A refused key on any /api call: drop the live connection, which then asks for the key
onDenied(() => useStore.getState()._ws?.close())

// ── Selectors ──────────────────────────────────────────────────────────────

const fmtAge = s => s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min` : `${Math.floor(s / 3600)} h`

// What the top bar says about the live picture. An open connection isn't enough:
// the server can be reachable while its database is not.
export function linkState({ wsStatus, lastStateAt }, now) {
  const age = lastStateAt == null ? null : Math.max(0, Math.floor((now - lastStateAt) / 1000))
  const status = wsStatus !== 'connected' ? wsStatus
    : age == null || age >= STALE_AFTER_S ? 'stale' : 'live'
  return { status, age: age == null ? '' : fmtAge(age) }
}

// Two failures in a row: a single missed request isn't worth a warning.
// The packet history is loaded once, so there the first one counts.
export const failingFeeds = feedFails =>
  Object.keys(FEED_LABELS).filter(f => (feedFails[f] || 0) >= (f === 'packets' ? 1 : 2))
    .map(f => FEED_LABELS[f])

export const selectActiveDrones = s =>
  Object.values(s.drones)
    .filter(d => !s.dismissed[d.drone_id])
    .sort((a, b) => (b.threat_score ?? -1) - (a.threat_score ?? -1))

// A contact is "stale" once its age exceeds the live-active window; the UI dims
// it rather than removing it (the server removes it past live_window_s).
export const isStale = (c, liveActiveS) => (c?.age_s ?? 0) > (liveActiveS ?? 120)

export const selectAllNodes = s =>
  Object.values(s.nodes).sort((a, b) => a.node_id.localeCompare(b.node_id))

export const selectOpenAlerts = s =>
  s.alerts.filter(a => !a.acknowledged)

export const selectHighAlerts = s =>
  s.alerts.filter(a => !a.acknowledged && a.level === 'high')

export const selectHighThreatDrones = s =>
  Object.values(s.drones)
    .filter(d => (d.threat_score ?? 0) >= 70)
    .sort((a,b) => b.threat_score - a.threat_score)

export const selectMlatDrones = s =>
  Object.values(s.drones)
    .filter(d => d.mlat_lat != null && d.mlat_lon != null)

export const selectRfContacts = s =>
  Object.values(s.rfContacts)
    .filter(c => !s.dismissed[c.contact_id])
    .sort((a, b) => (b.threat_score ?? -1) - (a.threat_score ?? -1))

// "Dark" links: a classified drone link with no Remote ID broadcast correlating.
export const selectDarkContacts = s =>
  Object.values(s.rfContacts).filter(c => c.correlated === false && !s.dismissed[c.contact_id])

// Crewed aircraft (ADS-B). On-ground and position-less targets are dropped so
// the layer stays an airspace picture. Sorted by callsign for a stable list.
export const selectAircraft = s =>
  (s.aircraft || [])
    .filter(a => !a.on_ground && a.lat != null && a.lon != null)
    .sort((a, b) => (a.callsign || a.icao || '').localeCompare(b.callsign || b.icao || ''))

// ICAO hexes that currently have an open low-aircraft deconfliction advisory.
// Derived from the server's alerts (ref_id "aircraft:<icao>"), so the map cue
// tracks the authoritative server decision rather than re-deriving AGL client-side.
export const selectLowAircraftIcaos = s =>
  new Set(
    s.alerts
      .filter(a => !a.acknowledged && a.category === 'low_aircraft' && a.ref_id)
      .map(a => a.ref_id.replace(/^aircraft:/, ''))
  )

// ADS-B altitude is in feet, ground speed in knots — convert for metric, and
// keep knots for speed (aviation convention) with km/h only when metric.
export function fmtAltFt(ft, imperial) {
  if (ft == null) return '—'
  return imperial ? `${Math.round(ft)} ft` : `${Math.round(ft * 0.3048)} m`
}
export function fmtSpeedKt(kt, imperial) {
  if (kt == null) return '—'
  return imperial ? `${Math.round(kt)} kt` : `${Math.round(kt * 1.852)} km/h`
}

export const RF_SIGNAL_LABELS = {
  dji_ocusync:      'DJI OcuSync',
  elrs_2g:          'ELRS 2.4',
  elrs_900:         'ELRS 900',
  crossfire_900:    'Crossfire',
  fpv_video_5g:     'FPV Video 5.8',
  fpv_video_analog: 'FPV Analog',
  video_1g2:        'Video 1.2',
  lora_900:         'LoRa 900',
  wideband_rf:      'Wideband RF',
  unknown:          'Unknown RF',
}

export const RF_BAND_LABELS = {
  '2g4': '2.4G', '5g8': '5.8G', '900': '900M', '1g2': '1.2G', '433': '433M',
}


export const useUnits = () => useStore(s => s.imperial)
export const useToggleUnits = () => useStore(s => s.toggleUnits)

export function fmtAlt(metres, imperial) {
  if (metres == null) return '—'
  if (imperial) return `${Math.round(metres * 3.28084)} ft`
  return `${Math.round(metres)} m`
}

// Height above ground for a drone, in metres. The server resolves agl_m at
// ingest (RID height field, else geodetic altitude minus the node's ground).
// Rows from before that existed fall back to the drone's own height field.
export const droneAgl = d => d?.agl_m ?? (d?.height_agl || null)

// Contacts that send Remote ID without a drone ID. The server names them after
// their radio address (analysis/unidentified.py).
export const isUnidentified = d => (d?.drone_id || '').startsWith('UNID-')
export const ridBadge = d => isUnidentified(d) ? 'NO ID' : d?.has_valid_rid ? 'OK' : 'NO RID'

// Nodes hearing a contact now, not every node that ever did
export const activeNodes = d => d?.active_nodes ?? d?.detecting_nodes ?? []

// Why a position estimate shouldn't be trusted, or null if nothing speaks against it
export const mlatWarning = d => ({
  poor_geometry: 'Weak: nodes badly placed for this position',
  poor_fit:      'Weak: signal strengths disagree',
})[d?.mlat_quality] || null

// 0,0 is what older rows hold for a position that was never reported.
export const hasPosition = d => d?.lat != null && d?.lon != null && !(d.lat === 0 && d.lon === 0)

// A drone can still be heard without saying where it is. Past this age (s) its
// last reported position is dimmed on the map.
export const isPositionOld = d => (d?.pos_age_s ?? 0) > 30

// "45 s ago" once the position lags behind, '' while it's current.
export function posAge(d) {
  const s = d?.pos_age_s
  if (!hasPosition(d) || s == null || s < 10) return ''
  return s < 120 ? `${s} s ago` : `${Math.round(s / 60)} min ago`
}

// AGL with units; "~" marks an estimate from the node's ground elevation.
export function fmtAgl(d, imperial) {
  const m = droneAgl(d)
  if (m == null) return '—'
  return (d?.agl_src === 'est' ? '~' : '') + fmtAlt(m, imperial)
}

// Vertical speed with a direction arrow (ft/min imperial, m/s metric).
export function fmtClimb(ms, imperial) {
  if (ms == null) return '—'
  const arrow = ms > 0.2 ? '▲ ' : ms < -0.2 ? '▼ ' : ''
  return arrow + (imperial ? `${Math.abs(Math.round(ms * 196.85))} fpm`
                           : `${Math.abs(ms).toFixed(1)} m/s`)
}

// Where an AGL figure came from, for tooltips and popups ('' = drone's own
// ground-referenced height, nothing to qualify).
export function aglNote(d) {
  if (d?.agl_src === 'takeoff') return 'height above takeoff point'
  if (d?.agl_src === 'est')     return "estimated from the node's ground elevation"
  return ''
}

export function fmtSpeed(ms, imperial) {
  if (ms == null) return '—'
  if (imperial) return `${(ms * 2.23694).toFixed(1)} mph`
  return `${ms.toFixed(1)} m/s`
}

export function fmtDist(metres, imperial) {
  if (metres == null) return '—'
  if (imperial) return `${Math.round(metres * 3.28084)} ft`
  return `${Math.round(metres)} m`
}

export function unitLabel(imperial) {
  return imperial ? 'imperial' : 'metric'
}
