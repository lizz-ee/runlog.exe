import { useState } from 'react'
import { getRunEvidenceUrl, reprocessRunEvidence, updateRun } from '../lib/api'
import type { Run } from '../lib/types'
import { useStore } from '../lib/store'

const FIELDS = [
  { key: 'survived', label: 'Outcome', kind: 'outcome' },
  { key: 'map_name', label: 'Map', kind: 'text' },
  { key: 'combatant_eliminations', label: 'PvE kills', kind: 'number' },
  { key: 'runner_eliminations', label: 'Runner kills', kind: 'number' },
  { key: 'deaths', label: 'Deaths', kind: 'number' },
  { key: 'crew_revives', label: 'Revives', kind: 'number' },
  { key: 'loot_value_total', label: 'Loot value', kind: 'number' },
  { key: 'duration_seconds', label: 'Duration in seconds', kind: 'number' },
] as const

type EditableField = typeof FIELDS[number]['key']

function displayValue(value: unknown, field: EditableField): string {
  if (value == null || value === '') return 'Unconfirmed'
  if (field === 'survived') return value === true ? 'Extracted' : 'Eliminated'
  return String(value)
}

export default function RunEvidence({ run, onUpdate }: { run: Run; onUpdate: () => void }) {
  const [editing, setEditing] = useState<EditableField | null>(null)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)
  const [reprocessing, setReprocessing] = useState(false)
  const [message, setMessage] = useState('')
  const [cropMissing, setCropMissing] = useState(false)
  const [readingIndex, setReadingIndex] = useState(0)
  const fieldEvidence = editing ? run.field_evidence?.[editing] : null
  const readings = fieldEvidence?.observations?.slice(0, 8) ?? []
  const currentIndex = readings.length > 1 ? Math.min(readingIndex, readings.length - 1) : undefined
  const evidence = currentIndex === undefined ? fieldEvidence : readings[currentIndex]
  const selected = FIELDS.find(field => field.key === editing)
  const captureWarning = run.field_evidence?.capture_warning?.value

  function edit(field: EditableField) {
    setReadingIndex(0)
    setEditing(field)
    setDraft(run[field] == null ? '' : String(run[field]))
    setMessage('')
    setCropMissing(false)
  }

  async function save() {
    if (!selected || saving) return
    let value: string | number | boolean | null = draft.trim() || null
    if (selected.kind === 'outcome') value = draft === '' ? null : draft === 'true'
    if (selected.kind === 'number' && value !== null) {
      value = Number(draft)
      if (!Number.isFinite(value) || !Number.isInteger(value) || (selected.key !== 'loot_value_total' && value < 0)) {
        setMessage('Enter a valid whole number, or clear the field when unconfirmed.')
        return
      }
    }
    setSaving(true)
    setMessage('')
    try {
      await updateRun(run.id, { [selected.key]: value } as Partial<Run>)
      setEditing(null)
      setMessage('Correction saved.')
      onUpdate()
      void useStore.getState().refreshData()
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
      setMessage(typeof detail === 'string' ? detail : 'Could not save the correction. Try again.')
    } finally {
      setSaving(false)
    }
  }

  async function reprocess() {
    setReprocessing(true)
    setMessage('')
    try {
      await reprocessRunEvidence(run.id)
      setMessage('Evidence queued for reprocessing.')
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
      setMessage(typeof detail === 'string' ? detail : 'Could not queue this evidence for reprocessing.')
    } finally {
      setReprocessing(false)
    }
  }

  return (
    <>
    {typeof captureWarning === 'string' && captureWarning && (
      <p role="status" className="border border-m-yellow/30 bg-m-yellow/5 px-3 py-2 text-[10px] font-mono text-m-yellow">
        {captureWarning}
      </p>
    )}
    <details className="border-t border-m-border pt-3" open={run.needs_review || undefined}>
      <summary className="label-tag text-m-text-muted cursor-pointer">
        {run.needs_review ? 'REVIEW DETECTED STATS' : 'DETECTION EVIDENCE & CORRECTIONS'}
      </summary>
      <div className="mt-3 space-y-3">
        <p className="text-[10px] font-mono text-m-text-muted">
          {run.game_id || 'marathon'}{run.profile_version ? ` · profile ${run.profile_version}` : ''}
          {run.capture_mode === 'stats' ? ' · stats only' : ''}
        </p>
        <button type="button" onClick={reprocess} disabled={reprocessing || saving}
          className="label-tag text-m-cyan disabled:opacity-40">
          {reprocessing ? 'QUEUING…' : 'REPROCESS EVIDENCE'}
        </button>
        <div className="grid grid-cols-2 gap-2">
          {FIELDS.map(field => {
            const observation = run.field_evidence?.[field.key]
            const corrected = Object.prototype.hasOwnProperty.call(run.field_overrides || {}, field.key)
            const status = corrected ? 'corrected' : observation?.status || (run[field.key] == null ? 'unconfirmed' : 'recorded')
            const confidence = observation?.confidence
            return (
              <button key={field.key} onClick={() => edit(field.key)}
                className={`text-left px-3 py-2 border ${editing === field.key ? 'border-m-cyan' : 'border-m-border hover:border-m-cyan/40'}`}>
                <span className="text-[10px] font-mono text-m-text-muted block">{field.label}</span>
                <span className="text-xs font-mono text-m-text block">{displayValue(run[field.key], field.key)}</span>
                <span className="text-[9px] font-mono text-m-text-muted block mt-1">
                  {status}{typeof confidence === 'number' ? ` · ${Math.round(Math.max(0, Math.min(1, confidence)) * 100)}%` : ''}
                </span>
              </button>
            )
          })}
        </div>
        {selected && (
          <form onSubmit={event => { event.preventDefault(); void save() }} className="border border-m-cyan/30 p-3 space-y-3">
            <label className="text-xs font-mono text-m-text block">
              {selected.label}
              {selected.kind === 'outcome' ? (
                <select value={draft} onChange={event => setDraft(event.target.value)} disabled={saving}
                  className="block mt-2 bg-m-black border border-m-border p-2 text-m-text">
                  <option value="">Unconfirmed</option>
                  <option value="true">Extracted</option>
                  <option value="false">Eliminated</option>
                </select>
              ) : (
                <input value={draft} onChange={event => setDraft(event.target.value)} disabled={saving}
                  type={selected.kind === 'number' ? 'number' : 'text'} step={1}
                  min={selected.kind === 'number' && selected.key !== 'loot_value_total' ? 0 : undefined}
                  className="block mt-2 w-full bg-m-black border border-m-border p-2 text-m-text"
                  placeholder="Unconfirmed" />
              )}
            </label>
            <p className="text-[10px] font-mono text-m-text-muted">Clear a field to mark it unconfirmed.</p>
            {currentIndex !== undefined && (
              <div role="group" aria-label="Conflicting readings" className="flex flex-wrap items-center gap-2">
                <span className="text-[10px] font-mono text-m-text-muted">Compare readings</span>
                {readings.map((reading, index) => (
                  <button type="button" key={index} aria-pressed={currentIndex === index}
                    onClick={() => { setCropMissing(false); setReadingIndex(index) }}
                    className="label-tag border border-m-border px-2 py-1 aria-pressed:text-m-cyan">
                    {index + 1} · {displayValue(reading.value, selected.key)}
                  </button>
                ))}
              </div>
            )}
            {evidence?.image_path && !cropMissing && (
              <img key={`${selected.key}-${currentIndex}`} src={getRunEvidenceUrl(run.id, selected.key, currentIndex)} alt={`Evidence for ${selected.label.toLowerCase()}`}
                onError={() => setCropMissing(true)} className="max-h-56 max-w-full object-contain border border-m-border" />
            )}
            {cropMissing && <p className="text-[10px] text-m-text-muted">This evidence image is unavailable.</p>}
            {evidence?.raw_text && <p className="text-[10px] font-mono text-m-text-muted whitespace-pre-wrap">{evidence.raw_text}</p>}
            {evidence && (
              <p className="text-[10px] font-mono text-m-text-muted">
                {evidence.method || 'Detection'}{evidence.source_seconds != null ? ` · ${evidence.source_seconds.toFixed(1)}s` : ''}
              </p>
            )}
            <div className="flex gap-3">
              <button type="submit" disabled={saving} className="label-tag text-m-cyan disabled:opacity-40">{saving ? 'SAVING…' : 'SAVE CORRECTION'}</button>
              <button type="button" disabled={saving} onClick={() => setEditing(null)} className="label-tag text-m-text-muted">CANCEL</button>
            </div>
          </form>
        )}
        {message && <p role="status" className="text-[10px] font-mono text-m-text">{message}</p>}
      </div>
    </details>
    </>
  )
}
