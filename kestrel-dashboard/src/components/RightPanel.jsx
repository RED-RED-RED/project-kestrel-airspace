// src/components/RightPanel.jsx
import { useStore, selectActiveDrones, selectOpenAlerts, threatColor, threatLabel, useUnits, fmtAgl, aglNote, fmtClimb, fmtSpeed, fmtDist, hasPosition, posAge, isUnidentified, ridBadge, activeNodes, selectHighAlerts } from '../store/useStore'
import { formatDistanceToNow } from 'date-fns'

const css = `
.rpanel {
  grid-area: rpanel;
  background: var(--bg1);
  border-left: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  overflow: hidden;
  width: 280px;
  flex-shrink: 0;
}
.rp-section {
  border-bottom: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.rp-section.flex1 { flex: 1; overflow: hidden; }
.rp-title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px 6px;
  font-family: var(--cond);
  font-weight: 700;
  font-size: 9px;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: var(--muted);
  flex-shrink: 0;
}
.rp-count {
  font-size: 9px;
  padding: 1px 6px;
  border-radius: 8px;
  font-family: var(--mono);
  font-weight: bold;
}
.rc-amber  { background: var(--amber-glow); color: var(--amber); border: 1px solid var(--amber-dim); }
.rc-danger { background: var(--danger-glow); color: var(--danger); border: 1px solid var(--danger-dim); }
.rc-green  { background: rgba(74,124,89,0.1); color: var(--olive); border: 1px solid var(--olive-dim); }
.rp-scroll {
  overflow-y: auto;
  flex: 1;
}

/* Drone rows */
.drone-row {
  padding: 8px 12px;
  border-bottom: 1px solid rgba(42,48,40,0.5);
  cursor: pointer;
  transition: background 0.1s;
}
.drone-row:hover    { background: var(--bg3); }
.drone-row.selected { background: rgba(74,111,165,0.06); border-left: 2px solid var(--steel-blue); }
.dr-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 3px;
}
.dr-id {
  font-family: var(--mono);
  font-size: 11px;
  color: var(--text);
}
.dr-badge {
  font-family: var(--cond);
  font-weight: 700;
  font-size: 8px;
  letter-spacing: 1px;
  padding: 2px 6px;
  border-radius: 2px;
  text-transform: uppercase;
}
.db-ok      { background: rgba(74,124,89,0.1); color: var(--olive); border: 1px solid var(--olive-dim); }
.db-alert   { background: var(--danger-glow);   color: var(--danger);   border: 1px solid var(--danger-dim); }
.db-unknown { background: var(--amber-glow);    color: var(--amber);    border: 1px solid var(--amber-dim); }
.dr-meta {
  display: flex;
  gap: 8px;
  font-family: var(--mono);
  font-size: 9px;
  color: var(--text-dim);
}
.dr-meta-t {
  font-size: 8px;
  color: var(--ice);
}

/* Detail grid */
.detail-section {
  padding: 10px 12px;
}
.detail-title {
  font-family: var(--cond);
  font-weight: 700;
  font-size: 9px;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: var(--olive);
  margin-bottom: 8px;
}
.detail-id {
  font-family: var(--mono);
  font-size: 13px;
  color: var(--text);
  margin-bottom: 2px;
}
.detail-type {
  font-size: 10px;
  color: var(--text-dim);
  margin-bottom: 8px;
}
.detail-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 5px;
  margin-bottom: 6px;
}
.detail-cell {
  background: #0f1516;
  border: 1px solid var(--bg-border);
  border-radius: 2px;
  padding: 6px 9px;
}
.dc-label { font-family: var(--cond); font-weight: 600; font-size: 8px; letter-spacing: .13em; color: var(--text-secondary); text-transform: uppercase; margin-bottom: 3px; }
.dc-val   { font-family: var(--mono); font-weight: 600; font-size: 13px; color: var(--text-primary); }
.dc-val.amber  { color: var(--amber); }
.dc-val.green  { color: var(--olive); }
.dc-val.danger { color: var(--danger); }
.dc-val.ice    { color: var(--ice); }

/* Selected-contact header + threat meter */
.contact-head { display: flex; align-items: center; gap: 7px; margin-bottom: 8px; }
.contact-head .cid { font-family: var(--mono); font-size: 13px; font-weight: 600; color: var(--text-bright); }
.contact-head .cscore {
  margin-left: auto; font-family: var(--mono); font-weight: 700; font-size: 11px;
  padding: 1px 7px; border-radius: 2px; background: rgba(0,0,0,0.4);
}
.contact-threat { margin: 0 0 11px; }
.ct-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 5px; }
.ct-label { font-family: var(--cond); font-weight: 700; font-size: 9px; letter-spacing: .15em; text-transform: uppercase; color: var(--text-secondary); }
.ct-tier { font-family: var(--cond); font-weight: 700; font-size: 9px; letter-spacing: .14em; text-transform: uppercase; }
.ct-track { height: 5px; border-radius: 3px; background: #0f1516; border: 1px solid var(--bg-border); overflow: hidden; }
.ct-fill  { height: 100%; border-radius: 3px; transition: width .4s ease, background .4s ease; }
.detail-row {
  display: flex;
  gap: 6px;
  font-family: var(--mono);
  font-size: 10px;
  padding: 3px 0;
  border-bottom: 1px solid rgba(42,48,40,0.4);
}
.detail-row-label { color: var(--muted); width: 72px; flex-shrink: 0; }
.detail-row-val   { color: var(--text); }

/* Alerts */
.alert-row {
  padding: 7px 12px;
  border-bottom: 1px solid rgba(42,48,40,0.4);
  border-left: 3px solid transparent;
  cursor: pointer;
  transition: background 0.1s;
}
.alert-row:hover { background: var(--bg3); }
.ar-high   { border-left-color: var(--danger); }
.ar-medium { border-left-color: var(--amber); }
.ar-low    { border-left-color: var(--ice); }
.alert-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 4px;
  margin-bottom: 2px;
}
.alert-title {
  font-size: 10px;
  font-weight: 600;
  color: var(--text);
  line-height: 1.3;
  flex: 1;
}
.alert-time {
  font-family: var(--mono);
  font-size: 8px;
  color: var(--muted);
  flex-shrink: 0;
}
.alert-desc {
  font-family: var(--mono);
  font-size: 9px;
  color: var(--text-dim);
  line-height: 1.4;
}
.alert-dismiss {
  background: none;
  border: none;
  color: var(--muted);
  font-size: 12px;
  line-height: 1;
  padding: 0 2px;
  cursor: pointer;
  flex-shrink: 0;
  opacity: 0;
  transition: opacity 0.1s, color 0.1s;
}
.alert-row:hover .alert-dismiss { opacity: 1; }
.alert-dismiss:hover { color: var(--danger); }
.alert-row.pending { opacity: 0.5; }
.alert-row.pending .alert-dismiss { opacity: 1; cursor: default; }
.alert-error {
  display: flex; align-items: center; gap: 6px; padding: 6px 12px; flex-shrink: 0;
  font-family: var(--mono); font-size: 10px; color: var(--danger);
  border-bottom: 1px solid var(--border);
}
.alert-error button {
  margin-left: auto; padding: 0 2px; background: none; border: none;
  color: inherit; font-size: 12px; cursor: pointer;
}
.dismiss-all-btn {
  background: none;
  border: 1px solid var(--border);
  color: var(--muted);
  font-family: var(--cond);
  font-size: 8px;
  font-weight: 700;
  letter-spacing: 1px;
  text-transform: uppercase;
  padding: 2px 7px;
  border-radius: 2px;
  cursor: pointer;
  transition: color 0.1s, border-color 0.1s;
}
.dismiss-all-btn:disabled { opacity: 0.5; cursor: default; }
.dismiss-all-btn:hover:enabled { color: var(--text); border-color: var(--text-dim); }
.empty-msg {
  padding: 16px 12px;
  font-family: var(--mono);
  font-size: 9px;
  color: var(--muted);
  text-align: center;
}
`

export default function RightPanel() {
  const drones          = useStore(selectActiveDrones)
  const alerts          = useStore(selectOpenAlerts)
  const selected        = useStore(s => s.selectedDroneId)
  const selectDrone     = useStore(s => s.selectDrone)
  const acknowledgeAlert = useStore(s => s.acknowledgeAlert)
  const acknowledgeAll  = useStore(s => s.acknowledgeAll)
  const acking          = useStore(s => s.acking)
  const ackingAll       = useStore(s => s.ackingAll)
  const ackError        = useStore(s => s.ackError)
  const clearAckError   = useStore(s => s.clearAckError)
  const highCount       = useStore(s => selectHighAlerts(s).length)

  const selectedDrone = drones.find(d => d.drone_id === selected)
  const noRidCount = drones.filter(d => !d.has_valid_rid).length

  return (
    <>
      <style>{css}</style>
      <div className="rpanel">

        {/* Drone list */}
        <div className="rp-section" style={{maxHeight: selectedDrone ? '180px' : '45%'}}>
          <div className="rp-title">
            Active Drones
            <span className={`rp-count ${noRidCount > 0 ? 'rc-danger' : 'rc-amber'}`}>
              {drones.length}
            </span>
          </div>
          <div className="rp-scroll">
            {drones.length === 0 && <div className="empty-msg">No active drones</div>}
            {drones.map(drone => (
              <DroneRow
                key={drone.drone_id}
                drone={drone}
                selected={selected === drone.drone_id}
                onClick={() => selectDrone(drone.drone_id)}
              />
            ))}
          </div>
        </div>

        {/* Selected drone detail */}
        {selectedDrone && (
          <div className="rp-section">
            <DroneDetail drone={selectedDrone} />
          </div>
        )}

        {/* Alerts */}
        <div className="rp-section flex1">
          <div className="rp-title">
            Active Alerts
            <div style={{display:'flex',alignItems:'center',gap:6}}>
              {alerts.length > 0 && (
                <button className="dismiss-all-btn" onClick={acknowledgeAll} disabled={ackingAll}>
                  {ackingAll ? 'Dismissing…' : 'Dismiss All'}
                </button>
              )}
              <span className={`rp-count ${highCount > 0 ? 'rc-danger' : 'rc-green'}`}>
                {highCount} HIGH
              </span>
            </div>
          </div>
          {ackError && (
            <div className="alert-error" role="alert">
              {ackError}<button onClick={clearAckError} title="Close">×</button>
            </div>
          )}
          <div className="rp-scroll">
            {alerts.length === 0 && <div className="empty-msg">No active alerts</div>}
            {alerts.slice(0, 50).map(alert => (
              <AlertRow key={alert.id} alert={alert} pending={ackingAll || !!acking[alert.id]}
                onDismiss={() => acknowledgeAlert(alert.id)} />
            ))}
          </div>
        </div>

      </div>
    </>
  )
}

// Remote ID make/model, decoded server-side from the CTA-2063-A serial.
// Returns display text + a variant that drives color, or null when there's
// nothing worth showing (non-serial IDs).
function identInfo(drone) {
  const src = drone.id_source
  if (src === 'doc')    return { text: [drone.make, drone.model].filter(Boolean).join(' '), variant: 'ok' }
  if (src === 'prefix') return { text: drone.make || '—', variant: 'ok' }
  if (src === 'unknown_mfr') return { text: drone.mfr_code ? `Unknown (${drone.mfr_code})` : 'Unknown', variant: 'muted' }
  if (src === 'unverified')  return { text: 'Unverified serial', variant: 'danger' }
  return null  // 'na' / missing — e.g. a CAA registration ID, nothing to decode
}
const IDENT_COLOR = { ok: 'var(--olive)', muted: 'var(--muted)', danger: 'var(--danger)' }

function DroneRow({ drone, selected, onClick }) {
  const noRid   = !drone.has_valid_rid
  const score   = drone.threat_score
  const sc      = threatColor(score)
  const imperial = useUnits()
  return (
    <div className={`drone-row ${selected ? 'selected' : ''}`} onClick={onClick}>
      <div className="dr-header">
        <span className="dr-id">{drone.drone_id}</span>
        {(() => {
          const id = identInfo(drone)
          if (!id) return null
          return (
            <span style={{
              fontFamily:'var(--mono)', fontSize:9, color:IDENT_COLOR[id.variant],
              border:`1px solid ${IDENT_COLOR[id.variant]}`, borderRadius:2,
              padding:'0 4px', marginLeft:4, opacity:0.9, whiteSpace:'nowrap',
            }}>{id.text}</span>
          )
        })()}
        <div style={{display:'flex',alignItems:'center',gap:4,marginLeft:'auto'}}>
          {score != null && (
            <span style={{
              fontFamily:'var(--mono)',fontSize:9,fontWeight:'bold',
              color:sc,background:'rgba(0,0,0,0.4)',
              padding:'1px 5px',borderRadius:2,border:`1px solid ${sc}`,
            }}>{score.toFixed(0)}</span>
          )}
          <span className={`dr-badge ${noRid ? 'db-alert' : 'db-ok'}`}>
            {ridBadge(drone)}
          </span>
        </div>
      </div>
      <div className="dr-meta">
        <span>▲ {fmtAgl(drone, imperial)} AGL</span>
        <span>⟶ {fmtSpeed(drone.speed_h, imperial)}</span>
        <span className="dr-meta-t">{drone.last_transport?.toUpperCase() || '—'}</span>
        {drone.mlat_mismatch_m > 250 && (
          <span style={{color:'var(--danger)'}}>Δ{fmtDist(drone.mlat_mismatch_m, imperial)}</span>
        )}
      </div>
    </div>
  )
}

function DroneDetail({ drone }) {
  const noRid  = !drone.has_valid_rid
  const imperial = useUnits()
  return (
    <div className="detail-section">
      <div className="detail-title">Selected Contact</div>
      <div className="contact-head">
        <span className="cid">{drone.drone_id}</span>
        <span className={`dr-badge ${noRid ? 'db-alert' : 'db-ok'}`}>{ridBadge(drone)}</span>
        {drone.threat_score != null && (
          <span className="cscore" style={{ color: threatColor(drone.threat_score),
            border: `1px solid ${threatColor(drone.threat_score)}` }}>
            {drone.threat_score.toFixed(0)}
          </span>
        )}
      </div>
      <div className="detail-type">{drone.ua_type || 'Unknown type'}</div>
      {isUnidentified(drone) && (
        <div className="detail-type" style={{color:'var(--danger)'}}>Sends no drone ID, tracked by radio address</div>
      )}
      {drone.threat_score != null && (
        <div className="contact-threat">
          <div className="ct-head">
            <span className="ct-label">Threat Level</span>
            <span className="ct-tier" style={{ color: threatColor(drone.threat_score) }}>
              {threatLabel(drone.threat_score)} · {drone.threat_score.toFixed(0)}/100
            </span>
          </div>
          <div className="ct-track">
            <div className="ct-fill" style={{
              width: `${Math.max(0, Math.min(100, drone.threat_score))}%`,
              background: threatColor(drone.threat_score),
              boxShadow: `0 0 8px ${threatColor(drone.threat_score)}`,
            }}/>
          </div>
        </div>
      )}
      <div className="detail-grid">
        <div className="detail-cell">
          <div className="dc-label">Status</div>
          <div className={`dc-val ${noRid ? 'danger' : 'green'}`}>{noRid ? '⚠ ' : '✓ '}{ridBadge(drone)}</div>
        </div>
        <div className="detail-cell">
          <div className="dc-label">Height AGL</div>
          <div className="dc-val amber"
               title={aglNote(drone) || undefined}>
            {fmtAgl(drone, imperial)}
          </div>
        </div>
        <div className="detail-cell">
          <div className="dc-label">Climb</div>
          <div className="dc-val">{fmtClimb(drone.speed_v, imperial)}</div>
        </div>
        <div className="detail-cell">
          <div className="dc-label">Speed</div>
          <div className="dc-val">{fmtSpeed(drone.speed_h, imperial)}</div>
        </div>
        <div className="detail-cell">
          <div className="dc-label">Heading</div>
          <div className="dc-val">{drone.heading != null ? drone.heading.toFixed(0)+'°' : '—'}</div>
        </div>
        <div className="detail-cell">
          <div className="dc-label">RSSI</div>
          <div className="dc-val ice">{drone.last_rssi != null ? drone.last_rssi+' dBm' : '—'}</div>
        </div>
      </div>
      <div className="detail-row">
        <span className="detail-row-label">Position</span>
        <span className="detail-row-val" style={{color: posAge(drone) || !hasPosition(drone) ? 'var(--threat-med)' : undefined}}>
          {hasPosition(drone) ? `${drone.lat.toFixed(5)}, ${drone.lon.toFixed(5)}` : 'not reported'}
          {posAge(drone) && ` · ${posAge(drone)}`}
        </span>
      </div>
      <div className="detail-row">
        <span className="detail-row-label">Operator</span>
        <span className="detail-row-val" style={{color: drone.operator_id ? 'var(--olive)' : 'var(--danger)'}}>
          {drone.operator_id || '— NONE —'}
        </span>
      </div>
      <div className="detail-row">
        <span className="detail-row-label">ID Type</span>
        <span className="detail-row-val">{drone.id_type || '—'}</span>
      </div>
      {(() => {
        const id = identInfo(drone)
        return (
          <div className="detail-row">
            <span className="detail-row-label">Make</span>
            <span className="detail-row-val" style={{color: id ? IDENT_COLOR[id.variant] : 'var(--muted)'}}>
              {id ? (id.variant === 'danger' ? `⚠ ${id.text}` : id.text) : '—'}
            </span>
          </div>
        )
      })()}
      <div className="detail-row">
        <span className="detail-row-label">Detections</span>
        <span className="detail-row-val">{drone.detection_count || 0}</span>
      </div>
      <div className="detail-row" style={{border:'none'}}>
        <span className="detail-row-label">Seen By</span>
        <span className="detail-row-val">{activeNodes(drone).join(', ') || '—'}</span>
      </div>
    </div>
  )
}

function AlertRow({ alert, pending, onDismiss }) {
  const levelClass = alert.level === 'high' ? 'ar-high' : alert.level === 'medium' ? 'ar-medium' : 'ar-low'
  let timeStr = ''
  try {
    timeStr = formatDistanceToNow(new Date(alert.created_at), { addSuffix: true })
  } catch { timeStr = '—' }

  return (
    <div className={`alert-row ${levelClass} ${pending ? 'pending' : ''}`}>
      <div className="alert-header">
        <div className="alert-title">{alert.title}</div>
        <div style={{display:'flex',alignItems:'center',gap:4,flexShrink:0}}>
          <div className="alert-time">{timeStr}</div>
          <button
            className="alert-dismiss"
            onClick={e => { e.stopPropagation(); onDismiss() }}
            disabled={pending}
            title={pending ? 'Dismissing…' : 'Dismiss'}
          >{pending ? '…' : '×'}</button>
        </div>
      </div>
      {alert.description && (
        <div className="alert-desc">{alert.description.slice(0, 100)}</div>
      )}
    </div>
  )
}
