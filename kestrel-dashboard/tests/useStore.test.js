// The store against a stand-in WebSocket, fetch and clock: no browser needed.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

let sockets, routes, mod, auth

class FakeSocket {
  constructor() { this.sent = []; sockets.push(this) }
  send(m) { this.sent.push(m) }
  close(code = 1000) {
    if (this.closed) return
    this.closed = true
    this.onclose?.({ code })
  }
  open() { this.onopen() }
  live(payload = {}) { this.onmessage({ data: JSON.stringify({ type: 'live_state', payload }) }) }
}

const reply = (body, status = 200) =>
  Promise.resolve({ ok: status < 400, status, json: async () => body })
const store = () => mod.useStore.getState()
const socket = () => sockets.at(-1)
const settle = () => vi.advanceTimersByTimeAsync(0)
const wait = s => vi.advanceTimersByTimeAsync(s * 1000)
const link = () => mod.linkState(store(), Date.now())
const openIds = () => mod.selectOpenAlerts(store()).map(a => a.id)

const ALERTS = [
  { id: 1, level: 'high', ref_id: 'c1' },
  { id: 2, level: 'low', ref_id: null },
]
const LIVE = {
  recent_alerts: ALERTS,
  rf_contacts: [{ contact_id: 'c1' }],
  drones: [{ drone_id: 'D1' }],
}

beforeEach(async () => {
  vi.useFakeTimers()
  vi.resetModules()
  sockets = []
  routes = {
    '/api/analysis/threats': () => reply([{ drone_id: 'D1', threat_score: 80 }]),
    '/health': () => reply({ db: 'ok' }),
    '/api/detections': () => reply([]),
    '/api/rf/contacts': () => reply([]),
  }
  const saved = {}
  vi.stubGlobal('localStorage', {
    getItem: k => saved[k] ?? null,
    setItem: (k, v) => { saved[k] = v },
    removeItem: k => { delete saved[k] },
  })
  vi.stubGlobal('window', { location: { protocol: 'http:', host: 'kestrel' } })
  vi.stubGlobal('WebSocket', FakeSocket)
  vi.stubGlobal('fetch', vi.fn(url => {
    const path = Object.keys(routes).find(p => url.split('?')[0] === p)
    return path ? routes[path](url) : reply({}, 404)
  }))
  mod = await import('../src/store/useStore')
  auth = await import('../src/auth')
  store().connect()
  socket().open()
  socket().live(LIVE)
  await settle()
})
afterEach(() => {
  vi.clearAllTimers()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('dismissing alerts', () => {
  const one = '/api/alerts/1/acknowledge'
  const all = '/api/alerts/acknowledge-all'

  it('keeps an alert listed and pending until the server confirms', async () => {
    let answer
    routes[one] = () => new Promise(r => { answer = r })
    const done = store().acknowledgeAlert(1)
    expect(store().acking).toEqual({ 1: true })
    expect(openIds()).toEqual([1, 2])
    expect(store().dismissed).toEqual({})

    answer({ ok: true, status: 200 })
    await done
    expect(store().acking).toEqual({})
    expect(openIds()).toEqual([2])
    expect(store().dismissed).toEqual({ c1: true })
    expect(store().ackError).toBe('')
  })

  it('sends one request however often the button is pressed', async () => {
    routes[one] = vi.fn(() => reply({}))
    await Promise.all([store().acknowledgeAlert(1), store().acknowledgeAlert(1)])
    expect(routes[one]).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['a server error', () => reply({}, 500), /error \(500\)/],
    ['no network', () => Promise.reject(new TypeError('Failed to fetch')), /no answer/],
  ])('keeps the alert and its RF contact, and says so, after %s', async (_, route, message) => {
    routes[one] = route
    await store().acknowledgeAlert(1)
    expect(openIds()).toEqual([1, 2])
    expect(store().acking).toEqual({})
    expect(store().dismissed).toEqual({})
    expect(store().ackError).toMatch(message)

    routes[one] = () => reply({})
    await store().acknowledgeAlert(1)
    expect(openIds()).toEqual([2])
    expect(store().ackError).toBe('')
  })

  it('does not bring a dismissed alert back from a live state already on its way', async () => {
    routes[one] = () => reply({})
    await store().acknowledgeAlert(1)
    socket().live(LIVE)
    expect(openIds()).toEqual([2])
    socket().live({ ...LIVE, recent_alerts: [ALERTS[1]] })
    expect(store().acked).toEqual({})
  })

  it('dismisses all once the server confirms', async () => {
    routes[all] = () => reply({ acknowledged: 2 })
    const done = store().acknowledgeAll()
    expect(store().ackingAll).toBe(true)
    expect(openIds()).toEqual([1, 2])
    await done
    expect(store().ackingAll).toBe(false)
    expect(openIds()).toEqual([])
  })

  it.each([
    ['a server error', () => reply({}, 500), /error \(500\)/],
    ['no network', () => Promise.reject(new TypeError('Failed to fetch')), /no answer/],
  ])('keeps every alert, and says so, when dismissing all meets %s', async (_, route, message) => {
    routes[all] = route
    await store().acknowledgeAll()
    expect(openIds()).toEqual([1, 2])
    expect(store().ackingAll).toBe(false)
    expect(store().ackError).toMatch(message)
  })

  it('asks for the key instead of showing an error when the key is refused', async () => {
    routes[one] = () => reply({}, 401)
    await store().acknowledgeAlert(1)
    expect(store().ackError).toBe('')
    expect(openIds()).toEqual([1, 2])
    expect(socket().closed).toBe(true)
  })
})

describe('old data', () => {
  it('turns stale when an open connection brings no updates, and recovers', async () => {
    expect(link()).toEqual({ status: 'live', age: '0 s' })
    await wait(4)
    expect(link().status).toBe('live')
    await wait(1)
    expect(link()).toEqual({ status: 'stale', age: '5 s' })
    await wait(180)
    expect(link()).toEqual({ status: 'stale', age: '3 min' })
    socket().live(LIVE)
    expect(link().status).toBe('live')
  })

  it('is not kept fresh by other messages', async () => {
    await wait(6)
    socket().onmessage({ data: JSON.stringify({ type: 'node_update', payload: { node_id: 'KN-01' } }) })
    expect(link().status).toBe('stale')
  })

  it('names a feed after two failures in a row, until it works again', async () => {
    const works = routes['/api/analysis/threats']
    routes['/api/analysis/threats'] = () => reply({}, 500)
    await wait(3)
    expect(mod.failingFeeds(store().feedFails)).toEqual([])
    await wait(3)
    expect(mod.failingFeeds(store().feedFails)).toEqual(['Threat scores'])
    routes['/api/analysis/threats'] = works
    await wait(3)
    expect(mod.failingFeeds(store().feedFails)).toEqual([])
  })

  it('drops threat scores it can no longer refresh', async () => {
    expect(store().drones.D1.threat_score).toBe(80)
    routes['/api/analysis/threats'] = () => Promise.reject(new TypeError('Failed to fetch'))
    await wait(20)
    socket().live(LIVE)
    expect(store().drones.D1.threat_score).toBe(80)
    await wait(12)
    socket().live(LIVE)
    expect(store().drones.D1.threat_score).toBeUndefined()
  })

  it('loads the packet history again after a failure, without repeating live packets', async () => {
    socket().close(1006)
    routes['/api/detections'] = () => reply({}, 500)
    await wait(1)
    socket().open()
    socket().live(LIVE)
    await settle()
    expect(mod.failingFeeds(store().feedFails)).toEqual(['Packet history'])

    const send = (type, payload) => socket().onmessage({ data: JSON.stringify({ type, payload }) })
    send('detection', { ts: 100, drone_id: 'D1' })
    send('rf_detection', { ts: 101, contact_id: 'c1', node_id: 'KN-01' })
    send('detection', { ts: 103, drone_id: 'D1' })
    routes['/api/detections'] = () => reply([100, 90].map(t =>
      ({ detected_at: new Date(t * 1000).toISOString(), drone_id: 'D1' })))
    await wait(10)
    expect(store().recentPackets.map(p => p.ts)).toEqual([103, 101, 100, 90])
    expect(mod.failingFeeds(store().feedFails)).toEqual([])
  })
})

describe('reconnecting', () => {
  it('reconnects after a dropped connection', async () => {
    socket().close(1006)
    expect(store().wsStatus).toBe('disconnected')
    await wait(1)
    expect(sockets).toHaveLength(2)
    socket().open()
    socket().live(LIVE)
    expect(link().status).toBe('live')
  })

  it('asks for a key when refused, and connects with the one given', async () => {
    socket().close(4401)
    await wait(60)
    expect(store().authNeeded).toBe(true)
    expect(sockets).toHaveLength(1)
    store().submitKey('new-key')
    socket().open()
    expect(JSON.parse(socket().sent[0])).toEqual({ type: 'auth', key: 'new-key' })
    socket().live(LIVE)
    expect(store().authNeeded).toBe(false)
  })

  it('reconnects without the key once it is forgotten', async () => {
    auth.saveKey('old-key')
    store().forgetKey()
    await wait(1)
    expect(sockets).toHaveLength(2)
    socket().open()
    expect(socket().sent).toEqual([])
  })
})
