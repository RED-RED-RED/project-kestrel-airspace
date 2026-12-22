// src/auth.js
// The server's API key (KESTREL_API_KEY), typed in once and kept in this
// browser. It is never part of the build: anyone can download the built files.

const STORE = 'kestrel_api_key'
let memory = ''                       // used when the browser blocks localStorage
let denied = () => {}

export function getKey() {
  try { return localStorage.getItem(STORE) || memory } catch { return memory }
}
export function saveKey(key) {
  memory = key
  try { key ? localStorage.setItem(STORE, key) : localStorage.removeItem(STORE) } catch {}
}
export function onDenied(fn) { denied = fn }

// fetch() for /api/*: sends the key, and reports a refused one.
export async function apiFetch(url, opts = {}) {
  const key = getKey()
  const res = await fetch(url, key ? { ...opts, headers: { ...opts.headers, 'X-Api-Key': key } } : opts)
  if (res.status === 401 && key === getKey()) denied()     // not a late answer to an older key
  return res
}

// Save an API response as a file. A plain link can't send the key.
export async function apiDownload(url, fallbackName) {
  const res = await apiFetch(url)
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  const name = /filename="([^"]+)"/.exec(res.headers.get('Content-Disposition') || '')?.[1] || fallbackName
  const href = URL.createObjectURL(await res.blob())
  const a = document.createElement('a')
  a.href = href
  a.download = name
  a.click()
  setTimeout(() => URL.revokeObjectURL(href), 10000)
}
