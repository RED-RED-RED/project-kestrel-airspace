// src/components/MapView.jsx
import { useEffect, useRef, useMemo } from 'react'
import L from 'leaflet'
import 'leaflet/dist/leaflet.css'
import { useStore, selectActiveDrones, selectAllNodes, selectRfContacts, selectAircraft, isStale,
         RF_SIGNAL_LABELS, RF_BAND_LABELS, useUnits, fmtAgl, aglNote, fmtSpeed, fmtDist,
         fmtAltFt, fmtSpeedKt, hasPosition, isPositionOld, posAge, isUnidentified, activeNodes, mlatWarning } from '../store/useStore'
import { useLink } from '../useLink'
import { colors } from '../theme/colors'
import { esc, safe } from '../escape'

// The map keeps showing the last data it got, so it has to say when that is old
function ViewTag() {
  const { status, age } = useLink()
  const old = status !== 'live'
  return (
    <div className={`kx-viewtag ${old ? 'old' : ''}`}>
      <span className="d"/>{old ? `Not live${age && ` · data ${age} old`}` : 'Live Airspace'}
    </div>
  )
}

// Crewed aircraft (ADS-B) read as quiet traffic, not threats — a muted sky tone,
// deliberately distinct from the round drone markers and diamond RF markers.
const AC_COLOR = '#9FB4C4'

// ── RF contact marker (SDR-classified link; no exact position) ──────────────
function rfColor(c) {
  if (c.correlated === true) return colors.threatLow          // a Remote ID drone is nearby
  // Uncorrelated: color by threat score, so an uncorroborated ISM link (lone
  // 900 MHz meter, scored low) is muted, not alarming red. Only escalated
  // dark links (medium/high) read as a threat.
  const s = c.threat_score ?? 0
  return s >= 70 ? colors.threatHigh : s >= 40 ? colors.threatMed : colors.steelBlueLight
}
function rfEscalated(c) {
  return c.correlated === false && (c.threat_score ?? 0) >= 40
}
function rfIcon(c) {
  c = safe(c)
  const color = rfColor(c)
  const label = RF_SIGNAL_LABELS[c.signal_type] || c.signal_type || 'RF'
  // A diamond, distinct from the round drone markers, with the signal label.
  const html = `
    <div style="position:relative;display:flex;align-items:center;justify-content:center;width:14px;height:14px;">
      <div style="
        position:absolute;top:-14px;left:50%;transform:translateX(-50%);
        font-family:var(--mono);font-size:8px;font-weight:bold;
        color:${color};background:rgba(21,24,20,0.95);padding:1px 4px;border-radius:2px;
        border:1px solid ${color};white-space:nowrap;">${label}${rfEscalated(c) ? ' ⚠' : ''}</div>
      <div style="width:10px;height:10px;background:${color};opacity:0.85;
        transform:rotate(45deg);border:1px solid ${color};box-shadow:0 0 6px ${color};"></div>
    </div>`
  return L.divIcon({ html, className:'', iconSize:[14,28], iconAnchor:[7,7], popupAnchor:[0,-16] })
}
function rfPopupHtml(c, imperial) {
  c = safe(c)
  const color = rfColor(c)
  const corr = rfEscalated(c)
    ? `<span style="color:${colors.threatHigh}">NO Remote ID — possible non-compliant drone</span>`
    : c.correlated === false
      ? '<span style="color:var(--text-muted)">No Remote ID — uncorroborated (likely ground/ISM)</span>'
      : c.correlated === true
        ? `<span style="color:${colors.threatLow}">Remote ID drone nearby, possible match: ${c.correlated_drone_id || ''}${c.correlation_count > 1 ? ` or ${c.correlation_count - 1} more` : ''}</span>`
        : '<span style="color:var(--text-muted)">correlation unknown</span>'
  return `
    <div style="font-family:var(--mono);font-size:10px;line-height:1.7;min-width:190px;">
      <div style="font-family:var(--cond);font-weight:700;font-size:13px;
        color:${color};margin-bottom:4px;text-transform:uppercase;">
        ${RF_SIGNAL_LABELS[c.signal_type] || c.signal_type} <span style="color:var(--text-muted)">${RF_BAND_LABELS[c.band]||c.band}</span></div>
      <div><span style="color:${colors.textMuted}">FREQ  </span>${c.center_freq_hz ? (c.center_freq_hz/1e6).toFixed(1)+' MHz' : '—'}</div>
      <div><span style="color:${colors.textMuted}">RSSI  </span>${c.last_rssi != null ? Math.round(c.last_rssi)+' dBm' : '—'}</div>
      <div><span style="color:${colors.textMuted}">CONF  </span>${c.confidence != null ? Math.round(c.confidence*100)+'%' : '—'}</div>
      <div><span style="color:${colors.textMuted}">SCORE </span><span style="color:${color}">${c.threat_score != null ? c.threat_score.toFixed(0) : '—'}</span></div>
      <div style="margin-top:3px;">${corr}</div>
      <div style="margin-top:3px;color:${colors.textMuted}">heard by ${activeNodes(c).join(', ')}</div>
      <div style="color:${colors.textMuted};font-size:8px;margin-top:2px;">signal activity: may be more than one transmitter<br/>ring = RSSI range estimate, not a position fix</div>
    </div>`
}

// ── Crewed-aircraft (ADS-B) marker ──────────────────────────────────────────
// A top-down airliner silhouette, rotated by ground track. Muted sky tone
// normally; a low aircraft (one with an open deconfliction advisory) flips to
// red, pulses, and tags "⚠" — the one place this layer is allowed to be loud.
function aircraftIcon(ac, low = false) {
  ac = safe(ac)
  const color = low ? colors.threatHigh : AC_COLOR
  const rot   = ac.track ?? 0
  const label = ac.callsign || ac.icao || ''
  const animKey = 'ac_' + String(ac.icao || 'x').replace(/\W/g, '_')
  const pulse = low ? `@keyframes ${animKey}{0%,100%{opacity:1}50%{opacity:.4}}` : ''
  const tag = label ? `<div style="
      position:absolute;top:-13px;left:50%;transform:translateX(-50%);
      font-family:var(--mono);font-size:8px;font-weight:bold;white-space:nowrap;
      color:${color};background:rgba(14,19,18,0.92);padding:0 3px;border-radius:2px;
      border:1px solid ${color};">${label}${low ? ' ⚠' : ''}</div>` : ''
  const html = `<style>${pulse}</style>
    <div style="position:relative;width:20px;height:20px;display:flex;align-items:center;justify-content:center;">
      ${tag}
      <div style="transform:rotate(${rot}deg);display:flex;${low ? `animation:${animKey} 1.1s infinite;` : ''}">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="${color}" style="filter:drop-shadow(0 0 3px ${color});">
          <path d="M12 2c.6 0 1 .9 1 2.2V9l8 4.6v1.7L13 13v4.3l2.2 1.4v1.3L12 19l-3.2 1.3v-1.3L11 17.3V13l-8 2.3v-1.7L11 9V4.2C11 2.9 11.4 2 12 2z"/>
        </svg>
      </div>
    </div>`
  return L.divIcon({ html, className:'', iconSize:[20,20], iconAnchor:[10,10], popupAnchor:[0,-12] })
}

function aircraftPopupHtml(ac, imperial = false, low = false) {
  ac = safe(ac)
  const color = low ? colors.threatHigh : AC_COLOR
  const label = ac.callsign || ac.icao || 'aircraft'
  const agl   = ac.agl_ft == null ? '—' : '~' + fmtAltFt(Math.max(ac.agl_ft, 0), imperial)
  const alt   = ac.alt_geom ?? ac.alt_baro
  const aglSrc = ac.agl_src === 'baro' ? ', baro' : ''
  const vs    = ac.vert_rate
  const vstxt = vs == null ? '—'
    : `${vs > 50 ? '▲ ' : vs < -50 ? '▼ ' : ''}${Math.abs(Math.round(vs))} fpm`
  const lowline = low
    ? `<div style="margin-top:4px;color:${colors.threatHigh};">⚠ In the drone operating band — deconflict before flying</div>`
    : ''
  return `
    <div style="font-family:var(--mono);font-size:10px;line-height:1.7;min-width:190px;">
      <div style="font-family:var(--cond);font-weight:700;font-size:13px;color:${color};
        margin-bottom:4px;text-transform:uppercase;">${label}
        <span style="color:var(--text-muted);font-size:8px;font-weight:400;">CREWED · ADS-B</span></div>
      <div><span style="color:${colors.textMuted}">ICAO  </span>${ac.icao || '—'}</div>
      <div><span style="color:${colors.textMuted}">AGL   </span>${agl}<span style="color:${colors.textMuted};font-size:9px;"> ${
        ac.agl_ft == null && alt != null
          ? `unknown, ${ac.node_id || 'node'} has no GPS altitude yet`
          : `rel. to ${ac.node_id || 'node'} ground${aglSrc}`}</span></div>
      ${ac.agl_ft == null && alt != null
        ? `<div><span style="color:${colors.textMuted}">ALT   </span>${fmtAltFt(alt, imperial)}<span style="color:${colors.textMuted};font-size:9px;"> above sea level, approx.</span></div>` : ''}
      <div><span style="color:${colors.textMuted}">SPD   </span>${fmtSpeedKt(ac.gs, imperial)}</div>
      <div><span style="color:${colors.textMuted}">TRK   </span>${ac.track != null ? Math.round(ac.track) + '°' : '—'}</div>
      <div><span style="color:${colors.textMuted}">V/S   </span>${vstxt}</div>
      <div><span style="color:${colors.textMuted}">SQWK  </span>${ac.squawk || '—'}</div>
      <div style="margin-top:3px;color:${colors.textMuted}">heard by ${ac.node_id || '—'}</div>
      ${lowline}
    </div>`
}

// ── Threat-aware drone icon ────────────────────────────────────────────────
function droneIcon(drone, imperial = false) {
  const score = drone.threat_score
  const color = score == null
    ? (drone.has_valid_rid ? colors.threatLow : colors.threatHigh)
    : score >= 70 ? colors.threatHigh : score >= 40 ? colors.threatMed : colors.threatLow

  const animKey = 'dp_' + drone.drone_id.replace(/\W/g,'_')
  const pulseAnim = score >= 70 ? `@keyframes ${animKey} {
      0%,100%{transform:scale(1);box-shadow:0 0 0 0 rgba(224,96,96,0.7),0 0 8px ${colors.threatHigh}}
      50%{transform:scale(1.25);box-shadow:0 0 0 6px transparent,0 0 14px ${colors.threatHigh}}
    }` : ''

  const scoreLabel = score != null ? `<div style="
      position:absolute;top:-15px;left:50%;transform:translateX(-50%);
      font-family:var(--mono);font-size:8px;font-weight:bold;
      color:${color};background:rgba(21,24,20,0.95);
      padding:1px 4px;border-radius:2px;border:1px solid ${color};white-space:nowrap;
    ">${score.toFixed(0)}</div>` : ''

  const html = `<style>${pulseAnim}</style>
    <div style="position:relative;display:flex;align-items:center;justify-content:center;width:12px;height:12px;">
      ${scoreLabel}
      <div style="width:12px;height:12px;background:${color};border-radius:50%;
        border:2px solid ${color};box-shadow:0 0 6px ${color};cursor:pointer;
        ${score >= 70 ? `animation:${animKey} 1s infinite;` : ''}
      "></div>
    </div>`

  return L.divIcon({ html, className:'', iconSize:[12,28], iconAnchor:[6,22], popupAnchor:[0,-26] })
}

// Operator plausibility: flag a pilot position implausibly far from the drone.
// Visual cue only; the server's operator_spoof alert (alert_operator_max_km) is
// authoritative. Kept in sync with the server default.
const OPERATOR_FAR_KM = 5
function haversineKm(a, b) {
  const toRad = d => d * Math.PI / 180
  const dLat = toRad(b[0] - a[0]), dLon = toRad(b[1] - a[1])
  const s = Math.sin(dLat/2) ** 2 + Math.cos(toRad(a[0])) * Math.cos(toRad(b[0])) * Math.sin(dLon/2) ** 2
  return 2 * 6371 * Math.asin(Math.sqrt(s))
}

// ── Operator (pilot) marker ────────────────────────────────────────────────
// The ground position the drone broadcasts for its operator. Distinct from the
// drone marker: a steel-blue pin with a person glyph (red when implausibly far).
function operatorIcon(far = false) {
  const c = far ? colors.threatHigh : colors.steelBlueLight
  const html = `<div style="display:flex;flex-direction:column;align-items:center;">
    <div style="width:18px;height:18px;border-radius:50%;background:${colors.bgElevated};
      border:2px solid ${c};display:flex;align-items:center;justify-content:center;
      box-shadow:0 0 6px ${c}80;font-size:11px;line-height:1;">${far ? '⚠' : '👤'}</div>
    <div style="width:2px;height:6px;background:${c};"></div>
  </div>`
  return L.divIcon({ html, className:'', iconSize:[18,24], iconAnchor:[9,24], popupAnchor:[0,-24] })
}

function operatorPopupHtml(drone, imperial = false, distKm = null) {
  drone = safe(drone)
  const far = distKm != null && distKm > OPERATOR_FAR_KM
  const dist = distKm == null ? '' :
    `<div><span style="color:${colors.textMuted}">DIST  </span>` +
    `<span style="color:${far ? colors.threatHigh : colors.textPrimary}">${fmtDist(distKm * 1000, imperial)}</span></div>`
  const warn = far ? `<div style="color:${colors.threatHigh};margin-top:3px;">⚠ Implausibly far — possible spoof</div>` : ''
  return `<div style="font-family:var(--mono,monospace);font-size:11px;min-width:150px;">
    <div style="font-weight:bold;letter-spacing:1px;color:${far ? colors.threatHigh : colors.steelBlueLight};text-transform:uppercase;">Operator</div>
    <div style="color:${colors.textMuted};margin-bottom:3px;">pilot / ground station</div>
    <div><span style="color:${colors.textMuted}">DRONE </span>${drone.drone_id}</div>
    <div><span style="color:${colors.textMuted}">OP ID </span>${drone.operator_id || '—'}</div>
    <div><span style="color:${colors.textMuted}">POS   </span>${drone.operator_lat.toFixed(5)}, ${drone.operator_lon.toFixed(5)}</div>
    ${dist}${warn}
  </div>`
}

// ── MLAT marker ────────────────────────────────────────────────────────────
function mlatIcon(spoof) {
  const color = spoof > 0.7 ? colors.threatHigh : spoof > 0.4 ? colors.threatMed : colors.steelBlueLight
  const html = `<div style="width:10px;height:10px;border:2px dashed ${color};
    border-radius:50%;background:rgba(0,0,0,0.4);box-shadow:0 0 8px ${color};"></div>`
  return L.divIcon({ html, className:'', iconSize:[10,10], iconAnchor:[5,5] })
}

// ── Node icon ──────────────────────────────────────────────────────────────
function nodeIcon(node) {
  const on = node.status === 'online'
  const color = on ? colors.nodeOnline : colors.nodeOffline
  const rings = on ? `
    <div style="position:absolute;inset:-16px;border-radius:50%;
      border:1px solid rgba(74,111,165,0.2);animation:nodeRing 3s ease-out infinite;"></div>
    <div style="position:absolute;inset:-16px;border-radius:50%;
      border:1px solid rgba(74,111,165,0.1);animation:nodeRing 3s ease-out 1.5s infinite;"></div>` : ''
  const html = `<div style="position:relative;width:20px;height:20px;display:flex;align-items:center;justify-content:center;">
    ${rings}
    <svg width="20" height="20" viewBox="0 0 20 20">
      <polygon points="10,1 19,5.5 19,14.5 10,19 1,14.5 1,5.5"
        fill="rgba(74,111,165,0.1)" stroke="${color}" stroke-width="1.5"/>
      <circle cx="10" cy="10" r="2.5" fill="${color}"/>
    </svg></div>`
  return L.divIcon({ html, className:'', iconSize:[20,20], iconAnchor:[10,10], popupAnchor:[0,-14] })
}

// ── Selection reticle ───────────────────────────────────────────────────────
// A target lock drawn over the selected contact: static crosshair + corner
// brackets, with a slowly rotating dashed ring. Color tracks threat, so a
// hostile / high-threat lock reads red. Non-interactive — clicks pass through.
function reticleIcon(color) {
  const html = `<div class="kx-reticle" style="--rc:${color}">
    <div class="kx-ring"></div>
    <svg width="58" height="58" viewBox="0 0 58 58" fill="none" stroke="${color}">
      <path d="M29 3v8M29 47v8M3 29h8M47 29h8" stroke-width="1.3" stroke-linecap="round"/>
      <path d="M11 6H6v5M47 6h5v5M11 52H6v-5M47 52h5v-5" stroke-width="1.3" stroke-linecap="round"/>
      <circle cx="29" cy="29" r="2" fill="${color}" stroke="none"/>
    </svg>
  </div>`
  return L.divIcon({ html, className:'', iconSize:[58,58], iconAnchor:[29,29] })
}
function reticleColor(d) {
  const s = d.threat_score
  if (s == null) return d.has_valid_rid ? colors.threatLow : colors.threatHigh
  return s >= 70 ? colors.threatHigh : s >= 40 ? colors.threatMed : colors.steelBlueLight
}

// ── Drone popup ────────────────────────────────────────────────────────────
function dronePopupHtml(drone, imperial = false) {
  drone = safe(drone)
  const s = drone.threat_score
  const sc = s >= 70 ? colors.threatHigh : s >= 40 ? colors.threatMed : colors.threatLow
  const rid = drone.has_valid_rid
    ? `<span style="color:${colors.threatLow}">✓ COMPLIANT</span>`
    : `<span style="color:${colors.threatHigh}">⚠ ${isUnidentified(drone) ? 'NO DRONE ID, tracked by radio address' : 'NO RID'}</span>`
  const mlat = drone.mlat_lat != null ? `
    <hr style="border-color:${colors.bgBorder};margin:5px 0"/>
    <div style="color:${colors.textMuted};font-size:9px;letter-spacing:1px;margin-bottom:3px">MLAT ESTIMATE</div>
    <div><span style="color:${colors.textMuted}">EST   </span>${drone.mlat_lat.toFixed(5)}, ${drone.mlat_lon.toFixed(5)}</div>
    <div><span style="color:${colors.textMuted}">ΔDIST </span>
      <span style="color:${drone.mlat_mismatch_m > 250 ? colors.threatHigh : colors.threatLow}">
        ${fmtDist(drone.mlat_mismatch_m, imperial)}
      </span></div>
    <div><span style="color:${colors.textMuted}">SPOOF </span>
      <span style="color:${(drone.spoof_confidence??0) > 0.6 ? colors.threatHigh : colors.threatLow}">
        ${((drone.spoof_confidence??0)*100).toFixed(0)}%
      </span></div>
    <div><span style="color:${colors.textMuted}">FIT   </span>${fmtDist(drone.mlat_fit_error_m, imperial)} error</div>
    ${mlatWarning(drone) ? `<div style="color:${colors.threatMed}">${mlatWarning(drone)}</div>` : ''}` : ''

  return `<div style="font-family:var(--mono);font-size:11px;line-height:1.8;min-width:220px;">
    <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
      <div style="font-family:var(--cond);font-weight:700;font-size:14px;
        letter-spacing:1px;color:${colors.steelBlueLight};text-transform:uppercase;">${drone.drone_id}</div>
      ${s != null ? `<div style="font-family:var(--mono);font-size:12px;font-weight:bold;
        color:${sc};background:rgba(0,0,0,0.5);padding:2px 8px;
        border:1px solid ${sc};border-radius:2px;">${s.toFixed(0)}/100</div>` : ''}
    </div>
    <div>${rid}</div>
    <div style="color:${colors.textMuted}">${drone.ua_type || 'Unknown type'}</div>
    <hr style="border-color:${colors.bgBorder};margin:5px 0"/>
    <div><span style="color:${colors.textMuted}">AGL  </span>${fmtAgl(drone, imperial)}${aglNote(drone)
      ? `<span style="color:${colors.textMuted};font-size:9px;"> ${drone.agl_src === 'takeoff' ? 'above takeoff' : 'est. from node ground'}</span>` : ''}</div>
    <div><span style="color:${colors.textMuted}">SPD  </span>${fmtSpeed(drone.speed_h, imperial)}</div>
    <div><span style="color:${colors.textMuted}">HDG  </span>${drone.heading != null ? drone.heading.toFixed(0) + '°' : '—'}</div>
    ${posAge(drone) ? `<div><span style="color:${colors.textMuted}">POS  </span><span style="color:${colors.threatMed}">last reported ${posAge(drone)}</span></div>` : ''}
    <div><span style="color:${colors.textMuted}">OP   </span><span style="color:${colors.textPrimary}">${drone.operator_id||'—'}</span></div>
    <div style="margin-top:3px;color:${colors.textMuted}">via ${activeNodes(drone).join(', ')}</div>
    ${mlat}
  </div>`
}

// ── CSS ────────────────────────────────────────────────────────────────────
const css = `
@keyframes nodeRing { 0%{transform:scale(0.3);opacity:0.8} 100%{transform:scale(1);opacity:0} }
.map-wrap { position:relative; width:100%; height:100%; }
.map-wrap .leaflet-container { width:100%; height:100%; }
.map-legend {
  position:absolute; bottom:24px; left:14px; z-index:800;
  background:rgba(21,24,20,0.92); border:1px solid var(--border);
  border-radius:4px; padding:10px 12px; backdrop-filter:blur(8px);
  font-family:var(--mono); font-size:9px;
}
.map-legend-title {
  font-family:var(--cond); font-weight:700; font-size:9px; letter-spacing:2px;
  text-transform:uppercase; color:var(--muted); margin-bottom:7px;
}
.map-legend-item { display:flex; align-items:center; gap:7px; color:var(--text-dim); margin-bottom:4px; }
.legend-dot { width:9px; height:9px; border-radius:50%; flex-shrink:0; }
.map-mlat-toggle {
  position:absolute; top:56px; right:10px; z-index:800;
  background:rgba(21,24,20,0.92); border:1px solid var(--border);
  border-radius:4px; padding:5px 10px; font-family:var(--mono); font-size:9px;
  color:var(--muted); cursor:pointer; display:flex; align-items:center; gap:6px;
  backdrop-filter:blur(8px); transition:all 0.15s;
}
.map-mlat-toggle:hover { border-color:var(--border-hi); color:var(--text); }
.map-mlat-toggle.on { border-color:var(--ice-dim); color:var(--ice); }
.mlat-dot { width:7px; height:7px; border-radius:50%; border:2px dashed var(--ice); flex-shrink:0; }

.map-adsb-toggle {
  position:absolute; top:88px; right:10px; z-index:800;
  background:rgba(21,24,20,0.92); border:1px solid var(--border);
  border-radius:4px; padding:5px 10px; font-family:var(--mono); font-size:9px;
  color:var(--muted); cursor:pointer; display:flex; align-items:center; gap:6px;
  backdrop-filter:blur(8px); transition:all 0.15s;
}
.map-adsb-toggle:hover { border-color:var(--border-hi); color:var(--text); }
.map-adsb-toggle.on { border-color:#9FB4C4; color:#CFE0EA; }
.adsb-dot {
  width:0; height:0; flex-shrink:0;
  border-left:4px solid transparent; border-right:4px solid transparent;
  border-bottom:8px solid #9FB4C4;
}

/* ── Tactical map chrome ─────────────────────────────────────────── */
.kx-chrome { position:absolute; inset:0; z-index:650; pointer-events:none; }
.kx-corner { position:absolute; width:16px; height:16px; border:1px solid var(--border-hi); opacity:0.7; }
.kx-corner.tl { top:7px;    left:7px;  border-right:0; border-bottom:0; }
.kx-corner.tr { top:7px;    right:7px; border-left:0;  border-bottom:0; }
.kx-corner.bl { bottom:7px; left:7px;  border-right:0; border-top:0; }
.kx-corner.br { bottom:7px; right:7px; border-left:0;  border-top:0; }

.kx-viewtag {
  position:absolute; top:10px; left:50%; transform:translateX(-50%); z-index:700;
  display:flex; align-items:center; gap:7px; padding:4px 11px;
  background:rgba(14,19,18,0.82); border:1px solid var(--bg-border); border-radius:2px;
  font-family:var(--cond); font-weight:600; font-size:10px; letter-spacing:0.2em;
  text-transform:uppercase; color:var(--text-secondary);
  backdrop-filter:blur(8px); pointer-events:none; white-space:nowrap;
}
.kx-viewtag .d { width:6px; height:6px; border-radius:50%; background:var(--signal);
  box-shadow:0 0 6px var(--signal); animation:kx-beat 1.6s infinite; }
.kx-viewtag.old { color:var(--threat-high); border-color:var(--threat-high-border); }
.kx-viewtag.old .d { background:var(--threat-high); box-shadow:none; animation:none; }

.kx-north {
  position:absolute; top:10px; right:12px; z-index:700;
  width:38px; height:38px; display:flex; align-items:center; justify-content:center;
  background:rgba(14,19,18,0.7); border:1px solid var(--bg-border); border-radius:50%;
  backdrop-filter:blur(6px); pointer-events:none;
}
.kx-north .lbl {
  position:absolute; top:3px; left:50%; transform:translateX(-50%);
  font-family:var(--cond); font-weight:700; font-size:8px; letter-spacing:0.08em;
  color:var(--text-secondary);
}

.kx-coord {
  position:absolute; bottom:12px; left:50%; transform:translateX(-50%); z-index:700;
  display:flex; gap:16px; padding:5px 13px;
  background:rgba(14,19,18,0.82); border:1px solid var(--bg-border); border-radius:2px;
  font-family:var(--mono); font-size:10.5px; backdrop-filter:blur(8px);
  pointer-events:none; white-space:nowrap;
}
.kx-coord b { color:var(--text-muted); font-weight:600; letter-spacing:0.1em; margin-right:6px; }
.kx-coord .val { color:var(--text-primary); }

.kx-reticle { position:relative; width:58px; height:58px; pointer-events:none;
  filter:drop-shadow(0 0 3px var(--rc)); }
.kx-ring { position:absolute; inset:9px; border-radius:50%;
  border:1px dashed var(--rc); opacity:0.85; animation:kx-ret-spin 16s linear infinite; }
@keyframes kx-ret-spin { from { transform:rotate(0) } to { transform:rotate(360deg) } }
@keyframes kx-beat { 0%,100% { opacity:0.4 } 50% { opacity:1 } }
@media (prefers-reduced-motion: reduce) { .kx-ring, .kx-viewtag .d { animation:none } }

/* Restyled, accurate scale bar (Leaflet control) */
.map-wrap .leaflet-control-scale { margin:0 12px 10px 0; }
.map-wrap .leaflet-control-scale-line {
  background:rgba(14,19,18,0.82); border:1px solid var(--border-hi); border-top:none;
  color:var(--text-secondary); font-family:var(--mono); font-size:9px; letter-spacing:0.06em;
  line-height:1.3; padding:1px 6px 2px; box-shadow:none; backdrop-filter:blur(8px);
  text-shadow:none;
}
.map-wrap .leaflet-control-scale-line:not(:first-child) { border-top:none; margin-top:-1px;
  border-bottom:none; border-top:1px solid var(--border-hi); }
`

// ── Component ──────────────────────────────────────────────────────────────
export default function MapView() {
  const mapRef      = useRef(null)
  const leafletRef  = useRef(null)
  const markersRef  = useRef({})
  const mlatMarkRef = useRef({})
  const mlatCircRef = useRef({})
  const mlatLineRef = useRef({})
  const nodeMarkRef = useRef({})
  const tracksRef   = useRef({})
  const trackPtsRef = useRef({})
  const rfMarkRef   = useRef({})
  const rfCircRef   = useRef({})
  const acMarkRef   = useRef({})
  const opMarkRef   = useRef({})
  const opLineRef   = useRef({})
  const reticleRef  = useRef(null)
  const latRef      = useRef(null)
  const lonRef      = useRef(null)
  const dronesRef   = useRef([])

  const drones      = useStore(selectActiveDrones)
  const nodes       = useStore(selectAllNodes)
  const rfContacts  = useStore(selectRfContacts)
  const aircraft    = useStore(selectAircraft)
  const showMlat    = useStore(s => s.showMlatLayer)
  const showAircraft = useStore(s => s.showAircraftLayer)
  const alerts      = useStore(s => s.alerts)
  const selectDrone = useStore(s => s.selectDrone)
  const selectedId  = useStore(s => s.selectedDroneId)
  const toggleMlat  = useStore(s => s.toggleMlatLayer)
  const toggleAircraft = useStore(s => s.toggleAircraftLayer)
  const liveActiveS = useStore(s => s.liveActiveS)
  const imperial    = useUnits()

  // ICAO hexes with an open low-aircraft advisory — the map highlight tracks the
  // server's alert (ref_id "aircraft:<icao>"), not a client-side AGL guess.
  const lowIcaos = useMemo(() => new Set(
    alerts
      .filter(a => !a.acknowledged && a.category === 'low_aircraft' && a.ref_id)
      .map(a => a.ref_id.replace(/^aircraft:/, ''))
  ), [alerts])
  dronesRef.current = drones   // latest positions, read on selection without re-firing fly-to

  useEffect(() => {
    if (leafletRef.current) return

    const saved   = JSON.parse(localStorage.getItem('kestrel_map_view') || 'null')
    const center  = saved?.center  ?? [39.5, -98.35]
    const zoom    = saved?.zoom    ?? 5

    const map = L.map(mapRef.current, { center, zoom })
    // CARTO raster basemaps require an API key since Sept 2026.  The key is
    // read at build time from VITE_CARTO_API_KEY (kestrel-dashboard/.env.local,
    // written by deploy-kestrel-server.sh; never commit it).
    const cartoKey = import.meta.env.VITE_CARTO_API_KEY
    if (!cartoKey) {
      console.warn('VITE_CARTO_API_KEY is not set; the CARTO basemap will show "API KEY REQUIRED". See kestrel-dashboard/.env.example.')
    }
    const keyParam = cartoKey ? `?key=${encodeURIComponent(cartoKey)}` : ''
    L.tileLayer(`https://basemaps.cartocdn.com/rastertiles/dark_all/{z}/{x}/{y}{r}.png${keyParam}`, {
      attribution:'&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>',
      maxZoom: 19,
    }).addTo(map)

    L.control.scale({ position:'bottomright', maxWidth:110, imperial:true, metric:true }).addTo(map)

    // Live cursor coordinate readout. Write straight to the DOM nodes so the
    // readout tracks the pointer without re-rendering the component. Falls back
    // to the view center when the pointer leaves the map.
    const writeCoord = (lat, lon) => {
      if (latRef.current) latRef.current.textContent = lat.toFixed(5)
      if (lonRef.current) lonRef.current.textContent = lon.toFixed(5)
    }
    const showCenter = () => { const c = map.getCenter(); writeCoord(c.lat, c.lng) }
    showCenter()
    map.on('mousemove', e => writeCoord(e.latlng.lat, e.latlng.lng))
    map.on('mouseout', showCenter)

    map.on('moveend', () => {
      const c = map.getCenter()
      showCenter()   // keep the readout in sync after pan / zoom / fly-to
      localStorage.setItem('kestrel_map_view', JSON.stringify({
        center: [c.lat, c.lng],
        zoom:   map.getZoom(),
      }))
    })

    leafletRef.current = map
    return () => { map.remove(); leafletRef.current = null }
  }, [])

  useEffect(() => {
    const map = leafletRef.current
    if (!map) return
    const placed = drones.filter(hasPosition)
    const live = new Set(placed.map(d => d.drone_id))

    for (const id of Object.keys(markersRef.current)) {
      if (!live.has(id)) {
        for (const r of [markersRef, mlatMarkRef, mlatCircRef, mlatLineRef, tracksRef, opMarkRef, opLineRef]) {
          if (r.current[id]) { map.removeLayer(r.current[id]); delete r.current[id] }
        }
        delete trackPtsRef.current[id]
      }
    }

    for (const drone of placed) {
      const ll = [drone.lat, drone.lon]
      const id = drone.drone_id
      const stale = isStale(drone, liveActiveS) || isPositionOld(drone)
      const op = stale ? 0.4 : 1.0

      // Track
      if (!trackPtsRef.current[id]) trackPtsRef.current[id] = []
      const pts = trackPtsRef.current[id]
      const last = pts[pts.length-1]
      if (!last || last[0] !== drone.lat || last[1] !== drone.lon) {
        pts.push(ll); if (pts.length > 60) pts.shift()
      }
      const tc = drone.threat_score >= 70 ? 'rgba(224,96,96,0.4)'
               : drone.threat_score >= 40 ? 'rgba(200,146,74,0.35)'
               : 'rgba(74,124,89,0.3)'
      if (tracksRef.current[id]) {
        tracksRef.current[id].setLatLngs(pts).setStyle({ color: tc })
      } else if (pts.length > 1) {
        tracksRef.current[id] = L.polyline(pts, { color:tc, weight:1.5, dashArray:'4 3' }).addTo(map)
      }

      // Broadcast marker
      if (markersRef.current[id]) {
        markersRef.current[id].setLatLng(ll).setIcon(droneIcon(drone, imperial))
      } else {
        const m = L.marker(ll, { icon:droneIcon(drone, imperial), zIndexOffset:10 })
          .bindPopup(dronePopupHtml(drone, imperial), { maxWidth:280 })
          .on('click', () => selectDrone(id))
          .addTo(map)
        markersRef.current[id] = m
      }
      markersRef.current[id].setOpacity(op)
      if (tracksRef.current[id]) tracksRef.current[id].setStyle({ opacity: stale ? 0.25 : 1 })
      if (markersRef.current[id].isPopupOpen()) {
        markersRef.current[id].setPopupContent(dronePopupHtml(drone, imperial))
      }

      // Operator (pilot) position, when the drone broadcasts it
      const hasOp = drone.operator_lat != null && drone.operator_lon != null &&
                    !(drone.operator_lat === 0 && drone.operator_lon === 0)
      if (hasOp) {
        const oll = [drone.operator_lat, drone.operator_lon]
        const opKm = haversineKm(ll, oll)
        const opFar = opKm > OPERATOR_FAR_KM
        const tether = opFar ? colors.threatHigh : colors.steelBlueLight
        if (opMarkRef.current[id]) {
          opMarkRef.current[id].setLatLng(oll).setIcon(operatorIcon(opFar))
        } else {
          opMarkRef.current[id] = L.marker(oll, { icon:operatorIcon(opFar), zIndexOffset:8 })
            .bindPopup(operatorPopupHtml(drone, imperial, opKm), { maxWidth:240 })
            .on('click', () => selectDrone(id))
            .addTo(map)
        }
        opMarkRef.current[id].setOpacity(op)
        if (opMarkRef.current[id].isPopupOpen()) {
          opMarkRef.current[id].setPopupContent(operatorPopupHtml(drone, imperial, opKm))
        }
        // Tether line drone -> operator (red when implausibly far)
        if (opLineRef.current[id]) {
          opLineRef.current[id].setLatLngs([ll, oll]).setStyle({ color:tether })
        } else {
          opLineRef.current[id] = L.polyline([ll, oll], {
            color:tether, weight:1, dashArray:'3 4', opacity:0.6
          }).addTo(map)
        }
        opLineRef.current[id].setStyle({ opacity: stale ? 0.2 : (opFar ? 0.8 : 0.6) })
      } else {
        for (const r of [opMarkRef, opLineRef]) {
          if (r.current[id]) { map.removeLayer(r.current[id]); delete r.current[id] }
        }
      }

      // MLAT overlays
      const hasMlat = drone.mlat_lat != null && drone.mlat_lon != null
      if (hasMlat && showMlat) {
        const mll   = [drone.mlat_lat, drone.mlat_lon]
        const spoof = drone.spoof_confidence ?? 0
        const r     = Math.max(drone.mlat_radius_m ?? 150, 50)
        const cc    = spoof > 0.7 ? colors.threatHigh : spoof > 0.4 ? colors.threatMed : colors.steelBlueLight

        if (mlatMarkRef.current[id]) {
          mlatMarkRef.current[id].setLatLng(mll).setIcon(mlatIcon(spoof))
          mlatMarkRef.current[id].setTooltipContent(`MLAT — ${esc(id)}<br/>Δ${fmtDist(drone.mlat_mismatch_m, imperial)} mismatch${mlatWarning(drone) ? `<br/>${mlatWarning(drone)}` : ''}`)
        } else {
          mlatMarkRef.current[id] = L.marker(mll, { icon:mlatIcon(spoof), zIndexOffset:5 })
            .bindTooltip(`MLAT — ${esc(id)}<br/>Δ${fmtDist(drone.mlat_mismatch_m, imperial)} mismatch${mlatWarning(drone) ? `<br/>${mlatWarning(drone)}` : ''}`, {
              direction:'top', opacity:0.9
            }).addTo(map)
        }

        if (mlatCircRef.current[id]) {
          mlatCircRef.current[id].setLatLng(mll).setRadius(r).setStyle({ color:cc })
        } else {
          mlatCircRef.current[id] = L.circle(mll, {
            radius:r, color:cc, weight:1, dashArray:'4 4',
            fillColor:cc, fillOpacity:0.04,
          }).addTo(map)
        }

        const mm = drone.mlat_mismatch_m ?? 0
        if (mm > 100) {
          const lc = mm > 500 ? colors.threatHigh : colors.threatMed
          if (mlatLineRef.current[id]) {
            mlatLineRef.current[id].setLatLngs([ll, mll]).setStyle({ color:lc })
          } else {
            mlatLineRef.current[id] = L.polyline([ll, mll], {
              color:lc, weight:1, dashArray:'2 5', opacity:0.7
            }).addTo(map)
          }
        } else if (mlatLineRef.current[id]) {
          map.removeLayer(mlatLineRef.current[id]); delete mlatLineRef.current[id]
        }
      } else {
        for (const r of [mlatMarkRef, mlatCircRef, mlatLineRef]) {
          if (r.current[id]) { map.removeLayer(r.current[id]); delete r.current[id] }
        }
      }
    }
  }, [drones, showMlat, selectDrone, imperial, liveActiveS])

  // ── RF contacts (SDR links) ───────────────────────────────────────────────
  useEffect(() => {
    const map = leafletRef.current
    if (!map) return
    const live = new Set(rfContacts.map(c => c.contact_id))

    for (const id of Object.keys(rfMarkRef.current)) {
      if (!live.has(id)) {
        for (const r of [rfMarkRef, rfCircRef]) {
          if (r.current[id]) { map.removeLayer(r.current[id]); delete r.current[id] }
        }
      }
    }

    for (const c of rfContacts) {
      if (c.est_lat == null || c.est_lon == null) continue
      const id = c.contact_id
      const ll = [c.est_lat, c.est_lon]
      const color = rfColor(c)
      const radius = Math.max(c.est_radius_m ?? 500, 50)
      const stale = isStale(c, liveActiveS)

      if (rfCircRef.current[id]) {
        rfCircRef.current[id].setLatLng(ll).setRadius(radius)
          .setStyle({ color, fillColor: color, opacity: stale ? 0.3 : 1, fillOpacity: stale ? 0.02 : 0.05 })
      } else {
        rfCircRef.current[id] = L.circle(ll, {
          radius, color, weight: 1, dashArray: '2 6',
          fillColor: color, fillOpacity: 0.05,
        }).addTo(map)
      }

      if (rfMarkRef.current[id]) {
        rfMarkRef.current[id].setLatLng(ll).setIcon(rfIcon(c))
        if (rfMarkRef.current[id].isPopupOpen())
          rfMarkRef.current[id].setPopupContent(rfPopupHtml(c, imperial))
      } else {
        rfMarkRef.current[id] = L.marker(ll, { icon: rfIcon(c), zIndexOffset: 8 })
          .bindPopup(rfPopupHtml(c, imperial), { maxWidth: 260 })
          .addTo(map)
      }
      rfMarkRef.current[id].setOpacity(stale ? 0.4 : 1)
    }
  }, [rfContacts, imperial, liveActiveS])

  // ── Crewed aircraft (ADS-B) ───────────────────────────────────────────────
  useEffect(() => {
    const map = leafletRef.current
    if (!map) return

    // Layer toggled off: drop every plane marker and stop.
    if (!showAircraft) {
      for (const id of Object.keys(acMarkRef.current)) {
        map.removeLayer(acMarkRef.current[id]); delete acMarkRef.current[id]
      }
      return
    }

    const live = new Set(aircraft.map(a => a.icao))
    for (const id of Object.keys(acMarkRef.current)) {
      if (!live.has(id)) { map.removeLayer(acMarkRef.current[id]); delete acMarkRef.current[id] }
    }

    for (const ac of aircraft) {
      const id = ac.icao
      if (!id) continue
      const ll  = [ac.lat, ac.lon]
      const low = lowIcaos.has(id)
      if (acMarkRef.current[id]) {
        acMarkRef.current[id].setLatLng(ll).setIcon(aircraftIcon(ac, low))
        if (acMarkRef.current[id].isPopupOpen())
          acMarkRef.current[id].setPopupContent(aircraftPopupHtml(ac, imperial, low))
      } else {
        acMarkRef.current[id] = L.marker(ll, { icon: aircraftIcon(ac, low), zIndexOffset: 6 })
          .bindPopup(aircraftPopupHtml(ac, imperial, low), { maxWidth: 240 })
          .addTo(map)
      }
    }
  }, [aircraft, showAircraft, lowIcaos, imperial])

  useEffect(() => {
    const map = leafletRef.current
    if (!map) return
    for (const node of nodes) {
      if (!node.lat || !node.lon) {
        // Back on GPS with no fix yet: the hand-set spot no longer applies
        nodeMarkRef.current[node.node_id]?.remove()
        delete nodeMarkRef.current[node.node_id]
        continue
      }
      const popupHtml = `
        <div style="font-family:var(--mono);font-size:10px;line-height:1.7;">
          <div style="font-family:var(--cond);font-weight:700;font-size:13px;
            color:${colors.steelBlueLight};margin-bottom:4px;text-transform:uppercase;">${esc(node.node_id)}</div>
          <div style="color:${node.status==='online'?colors.nodeOnline:colors.threatHigh}">${esc(node.status?.toUpperCase())}</div>
          <div style="color:${colors.textMuted}">CPU ${node.cpu_pct?.toFixed(0)||'—'}% MEM ${node.mem_pct?.toFixed(0)||'—'}%</div>
          <div style="color:${colors.textMuted}">${node.lat?.toFixed(5)}, ${node.lon?.toFixed(5)}${node.location_source === 'manual' ? ' (set by hand)' : ''}</div>
        </div>`
      if (nodeMarkRef.current[node.node_id]) {
        nodeMarkRef.current[node.node_id].setLatLng([node.lat,node.lon]).setIcon(nodeIcon(node))
          .setPopupContent(popupHtml)
      } else {
        nodeMarkRef.current[node.node_id] = L.marker([node.lat,node.lon], {
          icon:nodeIcon(node), zIndexOffset:-10
        }).bindPopup(popupHtml).addTo(map)
      }
    }
  }, [nodes])

  // ── Selection reticle: lock onto the selected contact ─────────────────────
  useEffect(() => {
    const map = leafletRef.current
    if (!map) return
    const d = drones.find(x => x.drone_id === selectedId)
    if (!hasPosition(d)) {
      if (reticleRef.current) { map.removeLayer(reticleRef.current); reticleRef.current = null }
      return
    }
    const ll = [d.lat, d.lon]
    const icon = reticleIcon(reticleColor(d))
    if (reticleRef.current) {
      reticleRef.current.setLatLng(ll).setIcon(icon)
    } else {
      reticleRef.current = L.marker(ll, { icon, zIndexOffset:20, interactive:false,
        keyboard:false }).addTo(map)
    }
  }, [selectedId, drones])

  // ── Fly-to on select ──────────────────────────────────────────────────────
  // Recenter the map on a newly selected contact, but only when it sits
  // off-screen, and gently (pan, keeping zoom) unless we're zoomed far out.
  // Keyed on selectedId alone so telemetry ticks never yank the view, and a
  // contact you clicked on the map (already visible) doesn't move it.
  useEffect(() => {
    const map = leafletRef.current
    if (!map || !selectedId) return
    const d = dronesRef.current.find(x => x.drone_id === selectedId)
    if (!hasPosition(d)) return
    const ll = L.latLng(d.lat, d.lon)
    if (map.getBounds().pad(-0.15).contains(ll)) return   // comfortably in view already
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    if (map.getZoom() < 12) {
      reduce ? map.setView(ll, 14) : map.flyTo(ll, 14, { duration: 0.6 })
    } else {
      reduce ? map.setView(ll, map.getZoom()) : map.panTo(ll, { animate: true, duration: 0.6 })
    }
  }, [selectedId])

  return (
    <>
      <style>{css}</style>
      <div className="map-wrap">
        <div ref={mapRef} style={{width:'100%',height:'100%'}}/>

        {/* Tactical chrome overlay */}
        <div className="kx-chrome">
          <div className="kx-corner tl"/><div className="kx-corner tr"/>
          <div className="kx-corner bl"/><div className="kx-corner br"/>
        </div>
        <ViewTag />
        <div className="kx-north" title="North">
          <span className="lbl">N</span>
          <svg width="22" height="22" viewBox="0 0 22 22">
            <polygon points="11,2 14,11 11,9 8,11" fill="var(--threat-high)"/>
            <polygon points="11,20 14,11 11,13 8,11" fill="var(--text-muted)"/>
          </svg>
        </div>
        <div className="kx-coord">
          <span><b>LAT</b><span className="val" ref={latRef}>—</span></span>
          <span><b>LON</b><span className="val" ref={lonRef}>—</span></span>
        </div>
        <div className={`map-mlat-toggle ${showMlat ? 'on' : ''}`} onClick={toggleMlat}>
          <div className="mlat-dot"/>
          MLAT {showMlat ? 'ON' : 'OFF'}
        </div>
        <div className={`map-adsb-toggle ${showAircraft ? 'on' : ''}`} onClick={toggleAircraft}>
          <div className="adsb-dot"/>
          ADS-B {showAircraft ? `ON · ${aircraft.length}` : 'OFF'}
        </div>
        <div className="map-legend">
          <div className="map-legend-title">Legend</div>
          {[
            { bg:colors.threatLow,  glow:colors.threatLow,  label:'Low threat' },
            { bg:colors.threatMed,  glow:colors.threatMed,  label:'Medium threat' },
            { bg:colors.threatHigh, glow:colors.threatHigh, label:'High threat / No RID' },
          ].map(i => (
            <div key={i.label} className="map-legend-item">
              <div className="legend-dot" style={{background:i.bg, boxShadow:`0 0 4px ${i.glow}`}}/>
              {i.label}
            </div>
          ))}
          <div className="map-legend-item">
            <div style={{width:9,height:9,background:'var(--amber)',transform:'rotate(45deg)',
              boxShadow:'0 0 4px var(--amber)',flexShrink:0}}/>
            RF link (SDR)
          </div>
          <div className="map-legend-item">
            <div style={{width:0,height:0,borderLeft:'4px solid transparent',
              borderRight:'4px solid transparent',borderBottom:`9px solid ${AC_COLOR}`,flexShrink:0}}/>
            Crewed aircraft (ADS-B)
          </div>
          <div className="map-legend-item">
            <div style={{width:9,height:9,borderRadius:'50%',border:`2px dashed ${colors.steelBlueLight}`,flexShrink:0}}/>
            MLAT estimate
          </div>
          <div className="map-legend-item">
            <div style={{width:18,height:1,borderTop:`1px dashed ${colors.threatMed}`,flexShrink:0}}/>
            Position mismatch
          </div>
        </div>
      </div>
    </>
  )
}
