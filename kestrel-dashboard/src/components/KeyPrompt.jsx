// src/components/KeyPrompt.jsx
// Shown instead of the dashboard when the server wants an API key.
import { useState } from 'react'
import { useStore } from '../store/useStore'

const css = `
.kp-wrap { height:100vh; display:flex; align-items:center; justify-content:center; background:var(--bg0); }
.kp-box { width:340px; max-width:calc(100vw - 32px); box-sizing:border-box; padding:22px;
  background:var(--bg-surface); border:1px solid var(--bg-border); border-radius:3px; }
.kp-title { font-family:var(--cond); font-weight:700; font-size:19px; letter-spacing:.2em; color:var(--text-bright); }
.kp-label { display:block; margin:14px 0 6px; font-family:var(--mono); font-size:11px; line-height:1.6; color:var(--text-secondary); }
.kp-input { width:100%; box-sizing:border-box; padding:8px; background:var(--bg0); color:var(--text-primary);
  border:1px solid var(--bg-border); border-radius:3px; font-family:var(--mono); font-size:12px; }
.kp-btn { width:100%; margin-top:12px; padding:8px; cursor:pointer; border:none; border-radius:3px;
  background:var(--steel-blue); color:#fff; font-family:var(--mono); font-size:12px; }
.kp-btn:disabled { opacity:.5; cursor:default; }
.kp-err { min-height:16px; margin-top:10px; font-family:var(--mono); font-size:11px; color:var(--threat-high); }
`

export default function KeyPrompt() {
  const [key, setKey] = useState('')
  const submitKey = useStore(s => s.submitKey)
  const error     = useStore(s => s.authError)
  const busy      = useStore(s => s.wsStatus === 'connecting')

  function submit(e) {
    e.preventDefault()
    if (key.trim()) submitKey(key.trim())
  }

  return (
    <div className="kp-wrap">
      <style>{css}</style>
      <form className="kp-box" onSubmit={submit}>
        <div className="kp-title">KESTREL</div>
        <label className="kp-label" htmlFor="kp-key">
          This server needs its API key (KESTREL_API_KEY). It is remembered in this browser.
        </label>
        <input id="kp-key" className="kp-input" type="password" autoFocus autoComplete="current-password"
               value={key} onChange={e => setKey(e.target.value)} />
        <button className="kp-btn" disabled={busy || !key.trim()}>{busy ? 'Checking…' : 'Connect'}</button>
        <div className="kp-err" role="alert">{error}</div>
      </form>
    </div>
  )
}
