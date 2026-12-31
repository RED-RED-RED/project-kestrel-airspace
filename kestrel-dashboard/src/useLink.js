// src/useLink.js
import { useEffect, useState } from 'react'
import { useStore, linkState } from './store/useStore'

// linkState(), kept current while no data arrives.
export function useLink() {
  const wsStatus    = useStore(s => s.wsStatus)
  const lastStateAt = useStore(s => s.lastStateAt)
  const [, tick] = useState(0)
  useEffect(() => {
    const t = setInterval(() => tick(n => n + 1), 1000)
    return () => clearInterval(t)
  }, [])
  return linkState({ wsStatus, lastStateAt }, Date.now())
}
