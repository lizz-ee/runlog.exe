import { useEffect, useState } from 'react'
import { getCaptureProfile } from './api'
import type { CaptureProfile } from './types'

export function useShellCatalog(enabled = true) {
  const [profile, setProfile] = useState<CaptureProfile | null>(null)
  const [error, setError] = useState(false)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    if (!enabled) return
    let current = true
    setError(false)
    setProfile(null)
    getCaptureProfile().then(result => {
      if (current) setProfile(result)
    }).catch(() => {
      if (current) setError(true)
    })
    const reload = () => setAttempt(value => value + 1)
    window.addEventListener('runlog-profile-updated', reload)
    return () => {
      current = false
      window.removeEventListener('runlog-profile-updated', reload)
    }
  }, [enabled, attempt])

  return { profile, error, retry: () => setAttempt(value => value + 1) }
}

const releaseDateFormat = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC',
})

export function scheduledReleaseLabel(date?: string): string | undefined {
  if (!date) return
  const time = Date.parse(date)
  if (time > Date.now()) return `Scheduled ${releaseDateFormat.format(time)}`
}
