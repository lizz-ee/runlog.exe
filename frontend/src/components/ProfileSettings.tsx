import { useEffect, useState } from 'react'
import { getCaptureProfile, importCaptureProfile, rollbackCaptureProfile } from '../lib/api'
import type { CaptureProfile } from '../lib/types'

export default function ProfileSettings() {
  const [profile, setProfile] = useState<CaptureProfile | null>(null)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  useEffect(() => {
    getCaptureProfile().then(setProfile).catch(() => setMessage('Could not load the detection profile.'))
  }, [])

  function updated(value: CaptureProfile) {
    setProfile(value)
    setMessage(`Using ${value.name} profile ${value.version}.`)
    window.dispatchEvent(new Event('runlog-profile-updated'))
  }

  function failed(error: unknown) {
    const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
    setMessage(typeof detail === 'string' ? detail : error instanceof Error ? error.message : 'Could not update the profile.')
  }

  async function importFile(file: File) {
    setBusy(true)
    setMessage('')
    try {
      const value: unknown = JSON.parse(await file.text())
      if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('Select a JSON profile object.')
      updated(await importCaptureProfile(value as Record<string, unknown>))
    } catch (error) {
      failed(error)
    } finally {
      setBusy(false)
    }
  }

  async function rollback() {
    setBusy(true)
    setMessage('')
    try {
      updated(await rollbackCaptureProfile())
    } catch (error) {
      failed(error)
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="border border-m-border bg-m-card">
      <div className="px-5 py-4 border-b border-m-border">
        <p className="label-tag text-m-green mb-1">DETECTION PROFILE</p>
        <p className="text-xs text-m-text-muted">Import Marathon layout and detection updates, or restore the previous profile.</p>
      </div>
      <div className="px-5 py-4 space-y-3">
        <p className="text-xs font-mono text-m-text">{profile ? `${profile.name} · ${profile.id} · ${profile.version}` : 'Loading profile…'}</p>
        <div className="flex items-center gap-4">
          <label className={`label-tag text-m-cyan ${busy ? 'opacity-40' : 'cursor-pointer'}`}>
            IMPORT JSON PROFILE
            <input type="file" accept="application/json,.json" disabled={busy} className="sr-only"
              onChange={event => {
                const file = event.target.files?.[0]
                event.target.value = ''
                if (file) void importFile(file)
              }} />
          </label>
          <button type="button" disabled={busy} onClick={rollback} className="label-tag text-m-text-muted disabled:opacity-40">RESTORE PREVIOUS</button>
        </div>
        {busy && <p role="status" className="text-xs font-mono text-m-text-muted">Updating profile…</p>}
        {message && <p role="status" className="text-xs font-mono text-m-text-muted">{message}</p>}
      </div>
    </section>
  )
}
