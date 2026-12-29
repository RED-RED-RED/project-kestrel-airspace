// src/components/PacketFeed.jsx
import { useEffect, useRef } from 'react'
import { useStore, useUnits, droneAgl, fmtAgl } from '../store/useStore'

const css = `
.pf-wrap {
  width: 100%;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: var(--bg0);
}
.pf-toolbar {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 14px;
  border-bottom: 1px solid var(--border);
  background: var(--bg1);
  flex-shrink: 0;
}
.pf-toolbar-label {
  font-family: var(--mono);
  font-size: 9px;
  letter-spacing: 2px;
  text-transform: uppercase;
  color: var(--muted);
}
.pf-count {
  font-family: var(--mono);
  font-size: 10px;
  color: var(--amber);
}
.pf-cols {
  display: grid;
  grid-template-columns: 68px 58px 44px 38px 1fr;
  gap: 0 10px;
  padding: 4px 14px;
  border-bottom: 1px solid var(--border);
  font-family: var(--mono);
  font-size: 8px;
  letter-spacing: 1.5px;
  text-transform: uppercase;
  color: var(--muted);
  flex-shrink: 0;
}
.pf-feed {
  flex: 1;
  overflow-y: auto;
  padding: 4px 0;
}
.pf-row {
  display: grid;
  grid-template-columns: 68px 58px 44px 38px 1fr;
  gap: 0 10px;
  padding: 2px 14px;
  font-family: var(--mono);
  font-size: 10px;
  line-height: 1.6;
  border-bottom: 1px solid rgba(42,48,40,0.25);
  transition: background 0.1s;
}
.pf-row:hover { background: var(--bg2); }
.pf-row.new   { animation: sweep-in 0.2s ease; }
.pf-time  { color: var(--muted); }
.pf-node  { color: var(--olive); }
.pf-type  {}
.pf-wifi  { color: var(--ice); }
.pf-bt    { color: var(--steel-blue-light); }
.pf-sdr   { color: var(--amber); }
.pf-row.rf { background: rgba(200,146,74,0.05); }
.pf-dark  { color: var(--threat-high); font-weight: 600; }
.pf-dark-low { color: var(--muted); }
.pf-ok    { color: var(--threat-low); }
.pf-band  {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 8px;
  font-family: var(--mono);
  padding: 1px 4px;
  border-radius: 3px;
  letter-spacing: 0;
  line-height: 1.4;
  white-space: nowrap;
  align-self: center;
}
.pf-band-24  { background: rgba(74,111,165,0.25); color: var(--steel-blue-light); }
.pf-band-5   { background: rgba(122,159,208,0.18); color: var(--ice); }
.pf-band-unk { background: rgba(80,80,80,0.2);    color: var(--muted); }
.pf-data  { color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.pf-drone { color: var(--text); }
`

export default function PacketFeed() {
  const packets  = useStore(s => s.recentPackets)
  const imperial = useUnits()
  const feedRef  = useRef(null)
  const prevLen  = useRef(0)

  // Auto-scroll to bottom when new packets arrive
  useEffect(() => {
    if (packets.length > prevLen.current && feedRef.current) {
      feedRef.current.scrollTop = 0   // newest at top
    }
    prevLen.current = packets.length
  }, [packets.length])

  return (
    <>
      <style>{css}</style>
      <div className="pf-wrap">
        <div className="pf-toolbar">
          <span className="pf-toolbar-label">Live Packet Feed</span>
          <span className="pf-count">{packets.length} events</span>
        </div>
        <div className="pf-cols">
          <span>Time</span>
          <span>Node</span>
          <span>Radio</span>
          <span>Band</span>
          <span>Data</span>
        </div>
        <div className="pf-feed" ref={feedRef}>
          {packets.length === 0 && (
            <div style={{padding:'16px 14px',fontFamily:'var(--mono)',fontSize:9,color:'var(--muted)'}}>
              Waiting for detections…
            </div>
          )}
          {packets.map((pkt, i) => {
            const t = new Date(pkt.ts * 1000)
            const timeStr = [t.getHours(), t.getMinutes(), t.getSeconds()]
              .map(n => n.toString().padStart(2,'0')).join(':')
            const isNew = i < 3

            // RF (SDR) packet — different columns than a Remote ID detection.
            if (pkt.kind === 'rf') {
              const bandCls = pkt.band === '2g4' ? 'pf-band-24'
                            : pkt.band === '5g8' ? 'pf-band-5' : 'pf-band-unk'
              return (
                <div key={`${pkt.ts}-${i}`} className={`pf-row rf ${isNew ? 'new' : ''}`}>
                  <span className="pf-time">{timeStr}</span>
                  <span className="pf-node">{pkt.node_id}</span>
                  <span className="pf-type pf-sdr">SDR</span>
                  <span className={`pf-band ${bandCls}`}>{pkt.band ?? '—'}</span>
                  <span className="pf-data">
                    <span className="pf-drone">{pkt.signal_type}</span>
                    {' '}
                    {pkt.rssi != null && `rssi=${Math.round(pkt.rssi)}dBm`}
                    {' '}
                    {pkt.confidence != null && `conf=${Math.round(pkt.confidence*100)}%`}
                    {' '}
                    {pkt.correlated
                      ? <span className="pf-ok">[RID nearby]</span>
                      : (pkt.threat_score ?? 0) >= 40
                        ? <span className="pf-dark">[NO RID]</span>
                        : <span className="pf-dark-low">[no RID]</span>}
                  </span>
                </div>
              )
            }

            return (
              <div key={`${pkt.ts}-${i}`} className={`pf-row ${isNew ? 'new' : ''}`}>
                <span className="pf-time">{timeStr}</span>
                <span className="pf-node">{pkt.node_id}</span>
                <span className={`pf-type ${pkt.transport === 'wifi_nan' ? 'pf-wifi' : 'pf-bt'}`}>
                  {pkt.transport === 'wifi_nan' ? 'WiFi' : 'BT'}
                </span>
                <span className={`pf-band ${
                  pkt.band === '2.4' ? 'pf-band-24' :
                  pkt.band === '5'   ? 'pf-band-5'  : 'pf-band-unk'
                }`}>
                  {pkt.band ?? '—'}
                </span>
                <span className="pf-data">
                  <span className="pf-drone">{pkt.drone_id}</span>
                  {' '}
                  {pkt.rssi != null && `rssi=${pkt.rssi}dBm`}
                  {' '}
                  {droneAgl(pkt) != null && `agl=${fmtAgl(pkt, imperial).replace(' ', '')}`}
                  {' '}
                  {pkt.speed_h != null && `spd=${pkt.speed_h.toFixed(1)}m/s`}
                  {' '}
                  {pkt.status && `[${pkt.status}]`}
                </span>
              </div>
            )
          })}
        </div>
      </div>
    </>
  )
}
