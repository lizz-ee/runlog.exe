import { useEffect, useState, useCallback, memo } from 'react'
import { getFrameUrl, getThumbnailUrl, getCaptureProfile, api, dismissRecording, dismissAllFailed } from '../lib/api'
import type { CaptureProfile } from '../lib/types'
import { useStore } from '../lib/store'
import { formatTime } from '../lib/utils'

function formatTimestamp(isoStr: string | null): string {
  if (!isoStr) return ''
  try {
    const d = new Date(isoStr)
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false })
  } catch {
    return ''
  }
}

const PHASE_LABELS: Record<string, string> = {
  queued: 'QUEUED',
  extracting_frames: 'FRAMES',
  analyzing_stats: 'STATS',
  phase1_done: 'STATS',
  saving: 'STATS',
  analyzing_gameplay: 'GAMEPLAY',
  analyzing: 'GAMEPLAY',
  cutting_clips: 'CLIPS',
  error: 'FAILED',
}

// Ordered pipeline stages — items vanish after CLIPS
const PIPELINE_STAGES = [
  { key: 'queued', label: 'QUEUED', short: 'Q' },
  { key: 'extracting_frames', label: 'FRAMES', short: 'FR' },
  { key: 'analyzing_stats', label: 'STATS', short: 'ST' },
  { key: 'analyzing_gameplay', label: 'GAMEPLAY', short: 'GP' },
  { key: 'cutting_clips', label: 'CLIPS', short: 'CL' },
]

function getStageIndex(status: string): number {
  // Handle aliases
  const key = status === 'analyzing' ? 'analyzing_gameplay'
    : status === 'phase1_failed' ? 'phase1_done'
    : status
  const idx = PIPELINE_STAGES.findIndex(s => s.key === key)
  return idx >= 0 ? idx : -1
}

const PipelineProgress = memo(function PipelineProgress({ status, detail, p1Failed, p2Failed, runId, autoP2, pausedForGameplay, pausedPhase }: {
  status: string
  detail?: string | null
  p1Failed?: boolean
  p2Failed?: boolean
  runId?: number | null
  autoP2?: boolean
  pausedForGameplay?: boolean
  pausedPhase?: 'p1' | 'p2' | null
}) {
  const isP1Failed = status === 'phase1_failed' || !!p1Failed
  const isP2Failed = !!p2Failed
  const p1EndIdx = 2  // FRAMES, STATS = indices 1-2 (QUEUED=0 is Phase 0)
  const p2StartIdx = 3  // GAMEPLAY, CLIPS = indices 3-4

  // If status is "queued" but run_id exists, P1 is done — item is waiting for a P2 slot
  const p1Done = !!runId
  const isP2Waiting = status === 'queued' && p1Done
  // P1 done but P2 is off — paused state
  const isP2Paused = (status === 'phase1_done' || isP2Waiting) && autoP2 === false
  const currentIdx = isP2Waiting ? 0 : getStageIndex(status)

  // Shape per stage: P1 (circle, triangle, square), P2 (triangle, square)
  const SHAPES = ['circle', 'triangle', 'square', 'triangle', 'square'] as const

  // Determine label text
  let labelText = ''
  let labelColor = 'text-m-cyan'
  if (pausedForGameplay) {
    labelText = pausedPhase === 'p2' ? 'HIGHLIGHTS PAUSED' : 'OCR PAUSED'
    labelColor = 'text-m-yellow'
  } else if (isP2Paused) {
    labelText = 'P2.PAUSED'
    labelColor = 'text-m-yellow'
  } else if (status === 'phase1_done') {
    labelText = 'STATS'
    labelColor = 'text-m-green'
  } else if (isP2Waiting) {
    labelText = 'QUEUED'
    labelColor = 'text-m-text-muted'
  } else if (status !== 'done' && status !== 'encoding' && !(status === 'queued' && !p1Done)) {
    labelText = PHASE_LABELS[status] || status.toUpperCase()
    labelColor = isP1Failed ? 'text-m-red' : 'text-m-cyan'
  }

  return (
    <div className="flex items-center gap-0">
      {/* Detail text + flags before shapes */}
      <div className="flex flex-col items-end mr-2 gap-0">
        {labelText && (
          <span className={`text-[9px] font-mono tracking-wider ${labelColor}`}>
            {labelText}
          </span>
        )}
        {detail && status !== 'done' && (
          <span className="text-[8px] font-mono text-m-text-muted/60 tracking-wider truncate max-w-[150px]">
            {detail}
          </span>
        )}
      </div>
      {PIPELINE_STAGES.map((stage, i) => {
        const isCompleted = i < currentIdx
        const isActive = i === currentIdx
        const isDone = status === 'done'
        const phaseGap = i === 3  // Gap between P1 and P2
        const shape = SHAPES[i]
        const isP2Stage = i >= p2StartIdx

        let colorClass: string
        if (isP2Paused) {
          // P1 done, P2 paused: P1 stages green, P2 stages amber/yellow
          if (i <= p1EndIdx) {
            colorClass = isP1Failed ? 'text-m-red/60' : 'text-m-green'
          } else {
            colorClass = 'text-m-yellow/30'
          }
        } else if (isP2Waiting) {
          colorClass = i === 0 ? 'text-m-cyan'
            : i <= p1EndIdx ? 'text-m-green'
            : 'text-m-border/40'
        } else if (isDone) {
          colorClass = isP1Failed && i <= p1EndIdx ? 'text-m-red/60'
            : isP2Failed && isP2Stage ? 'text-m-red/60'
            : 'text-m-green'
        } else if (isP1Failed && i <= p1EndIdx) {
          colorClass = isActive ? 'text-m-red' : isCompleted ? 'text-m-red/60' : 'text-m-border/40'
        } else if (status === 'phase1_done' && i <= p1EndIdx) {
          colorClass = 'text-m-green'
        } else if (isCompleted) {
          colorClass = 'text-m-green'
        } else if (isActive) {
          colorClass = pausedForGameplay ? 'text-m-yellow' : 'text-m-cyan'
        } else {
          colorClass = 'text-m-border/40'
        }

        const spin = isActive && !pausedForGameplay && !isP2Waiting && !isP2Paused && (shape === 'square' || shape === 'triangle')

        return (
          <div key={stage.key} className={`flex items-center ${phaseGap ? 'ml-2' : 'ml-[3px]'} ${i === 0 ? 'ml-0' : ''}`}>
            {/* Pause separator between P1 and P2 when paused */}
            {phaseGap && isP2Paused && (
              <span className="text-m-yellow/50 text-[7px] font-mono mr-1" title="Phase 2 paused">⏸</span>
            )}
            <div>
              <svg width="8" height="8" viewBox="0 0 8 8" className={`${colorClass} ${spin ? 'animate-spin-slow' : ''}`} style={{
                ...(spin ? { animationDuration: '3s' } : {}),
                ...((isActive || (isP2Waiting && i === 0)) && !pausedForGameplay && !isP2Paused ? { filter: 'drop-shadow(0 0 3px currentColor)' } : {}),
              }}>
                {shape === 'circle' && (
                  <circle cx="4" cy="4" r="3.5" fill="currentColor" />
                )}
                {shape === 'square' && (
                  <rect x="0.5" y="0.5" width="7" height="7" rx="1" fill="currentColor" />
                )}
                {shape === 'triangle' && (
                  <polygon points="4,0.5 7.5,7 0.5,7" fill="currentColor" />
                )}
              </svg>
            </div>
          </div>
        )
      })}
    </div>
  )
})

function ScanLine({ gradient }: { gradient: string }) {
  const [key, setKey] = useState(0)
  const [duration, setDuration] = useState(() => 5 + Math.random() * 6)
  const onEnd = useCallback(() => {
    setDuration(5 + Math.random() * 6)
    setKey(k => k + 1)
  }, [])
  return (
    <div
      key={key}
      className={`absolute left-0 right-0 h-[15px] bg-gradient-to-b ${gradient} to-transparent`}
      style={{
        animation: `feedScan ${duration}s linear 1 forwards`,
      }}
      onAnimationEnd={onEnd}
    />
  )
}


export default function Live() {
  const status = useStore(s => s.captureStatus)
  const error = useStore(s => s.captureError)
  const [frameKey, setFrameKey] = useState<number | null>(null)
  const [profile, setProfile] = useState<CaptureProfile | null>(null)
  const [profileError, setProfileError] = useState(false)
  // dismissing state removed — recordings auto-save on completion
  const addToast = useStore(s => s.addToast)

  useEffect(() => {
    let cancelled = false
    getCaptureProfile().then(value => {
      if (cancelled) return
      setProfile(value)
      setProfileError(false)
    }).catch(() => {
      if (!cancelled) setProfileError(true)
    })
    return () => { cancelled = true }
  }, [status?.game_id, status?.profile_version])

  const hasPreview = status?.active && status.capture_mode === 'wgc' && status.has_frame
  const previewSequence = status?.preview_sequence
  const recording = status?.recording
  // Status already carries the latest preview revision. A static menu can remain
  // on screen indefinitely without downloading and decoding the same JPEG again.
  useEffect(() => {
    if (!hasPreview) {
      setFrameKey(null)
      return
    }
    const refresh = () => {
      if (!document.hidden) setFrameKey(previous =>
        recording && previous !== null ? previous : previewSequence ?? Date.now())
    }
    refresh()
    document.addEventListener('visibilitychange', refresh)
    // Compatibility with an older backend that does not report a revision.
    const timer = previewSequence == null && !recording ? window.setInterval(refresh, 5000) : undefined
    return () => {
      document.removeEventListener('visibilitychange', refresh)
      window.clearInterval(timer)
    }
  }, [hasPreview, previewSequence, recording])

  const allItems = status?.processing_items || []
  // Filter out done/complete items — they vanish from the queue
  const processingItems = allItems.filter(i => !['done', 'complete'].includes(i.status))
  const counts = status?.status_counts || {}
  const pausedItems = processingItems.filter(item => item.paused_for_gameplay)
  const pausedHighlights = pausedItems.filter(item => item.paused_phase === 'p2').length
  const pausedOcr = pausedItems.length - pausedHighlights
  const queuedCount = processingItems.filter(item => item.status === 'queued' && !item.paused_for_gameplay).length
  const fullGameGuard = status?.processing_guard_mode === 'game'
  const statsOnly = status?.tracking_mode === 'stats' || status?.recording_backend === 'stats'

  // Show newest first
  const displayItems = [...processingItems].reverse()

  return (
    <div className="max-w-7xl mx-auto space-y-4">
      {/* Header */}
      <div>
        <p className="label-tag text-m-green">CAPTURE // DETECT.EXE</p>
        <h2 className="text-xl font-display font-black tracking-wider text-m-text mt-1">
          DETECTION SYSTEM
        </h2>
        <p className="text-[10px] font-mono text-m-text-muted mt-2">
          {profile ? `${profile.name} · profile ${profile.version}` : profileError ? 'Detection profile unavailable' : 'Loading detection profile…'}
        </p>
      </div>
      {status?.capture_warning && (
        <p role="status" className="border border-m-yellow/30 bg-m-yellow/5 px-3 py-2 text-[10px] font-mono text-m-yellow">
          {status.capture_warning}
        </p>
      )}

      {/* Detection Feed — cyberpunk terminal with CSS overlays */}
      <div>
        <div className={`relative overflow-hidden border-2 transition-colors duration-500 ${
          status?.recording ? 'border-m-red/50' : 'border-m-green/10'
        }`} style={{ background: 'radial-gradient(ellipse at center, #080812 0%, #030306 70%)' }}>
          {/* CRT effects — identical to UPLINK chat terminal */}
          <div className="absolute inset-0 pointer-events-none z-10"
            style={{ backgroundImage: 'repeating-linear-gradient(0deg, transparent, transparent 2px, rgba(200,255,0,0.025) 2px, rgba(200,255,0,0.025) 3px)' }} />
          <div className="absolute inset-0 pointer-events-none z-10"
            style={{ boxShadow: 'inset 0 0 60px rgba(0,0,0,0.5), inset 0 0 120px rgba(0,0,0,0.3)' }} />

          {/* Top-left overlay: Engine + Detection */}
          <div className="absolute top-3 left-3 z-20 pointer-events-none feed-overlay-block feed-overlay-block-left">
            <p className={`text-[11px] font-mono font-bold tracking-wider ${
              status?.active ? 'text-m-green animate-rgb-split' : error ? 'text-m-red' : 'text-m-yellow'
            }`}>
              {error ? 'ENGINE.OFFLINE' : status?.capture_mode === 'unavailable' ? 'RECORDER.MISSING' : status?.active ? 'ENGINE.ACTIVE' : 'ENGINE.WAITING'}
            </p>
            <p className="text-[10px] font-mono text-m-text-muted mt-0.5">
              DET: <span className={
                !status?.last_detection ? 'text-m-text-muted/50'
                : status.last_detection === 'deploy' ? 'text-m-green'
                : status.last_detection === 'ready_up' ? 'text-m-yellow'
                : status.last_detection === 'run' ? 'text-m-yellow'
                : status.last_detection === 'deploying' ? 'text-m-yellow'
                : status.last_detection === 'searching' ? 'text-m-cyan'
                : status.last_detection === 'endgame' ? 'text-m-red'
                : status.last_detection === 'exfiltrated' ? 'text-m-green'
                : status.last_detection === 'eliminated' ? 'text-m-red'
                : status.last_detection === 'prepare' ? 'text-m-cyan'
                : status.last_detection === 'select_zone' ? 'text-m-cyan'
                : 'text-m-green'
              }>
                {status?.last_detection === 'run' ? 'RUN.EXE' : status?.last_detection?.toUpperCase().replace('_', '.') || 'NONE'}
              </span>
            </p>
          </div>

          {/* Top-right overlay: Branding + Recording */}
          <div className="absolute top-3 right-3 z-20 pointer-events-none feed-overlay-block feed-overlay-block-right">
            <p className="text-[11px] font-mono font-bold tracking-wider text-m-green">
              RUNLOG CAPTURE SYSTEMS
            </p>
            {status?.window_found && status.wgc_delivery_mode && (
              <p className="text-[9px] font-mono text-m-text-muted">
                CAPTURE LIMIT {status.wgc_delivery_cap_fps != null ? `${status.wgc_delivery_cap_fps} FPS` : 'SYSTEM DEFAULT'}
              </p>
            )}
            {status?.recording ? (
              <>
              <p className="text-[10px] font-mono text-m-red font-bold mt-0.5">
                {statsOnly ? '● STATS' : '■ REC'} {formatTime(status.recording_seconds)}
              </p>
              {!statsOnly && <>
              <p className={`text-[8px] font-mono tracking-widest ${
                status.recording_health === 'healthy'
                  ? 'text-m-green'
                  : status.recording_health === 'degraded' || status.recording_health === 'stalled'
                    ? 'text-m-red'
                    : 'text-m-yellow'
              }`}>
                CAP {(status.recording_capture_fps_recent || 0).toFixed(1)}
                {' // '}ENC {(status.recording_submitted_fps_recent || 0).toFixed(1)}
                {' // '}DROP {status.recording_dropped_frames || 0}
                {status.recording_health === 'recovering' ? ' // RECOVERING' : ''}
                {(status.recording_recoveries || 0) > 0 ? ` // RECOVERIES ${status.recording_recoveries}` : ''}
              </p>
              <p className={`text-[8px] font-mono tracking-widest ${
                status.audio_capture_active
                  ? 'text-m-green'
                  : status.audio_capture_error
                    ? 'text-m-yellow'
                    : 'text-m-text-muted/50'
              }`}>
                {status.audio_capture_active
                  ? 'AUDIO.ON'
                  : status.audio_capture_error
                    ? 'VIDEO.ONLY'
                    : 'AUDIO.STANDBY'}
              </p>
              </>}
              </>
            ) : (
              <p className={`text-[10px] font-mono mt-0.5 ${
                status?.active && status?.window_found && status?.has_frame
                  ? 'text-m-cyan'
                  : 'text-m-text-muted/50'
              }`}>
                {status?.active && status?.window_found && status?.has_frame
                  ? statsOnly ? 'ARMED // STATS START AT DEPLOYMENT' : 'ARMED // REC STARTS AT DEPLOYMENT'
                  : 'STANDBY'}
              </p>
            )}
          </div>

          {/* Bottom data bar — Marathon-style ticker. Hugs bottom in standby, overlays frame when active */}
          <div className={`absolute left-0 right-0 z-20 pointer-events-none flex items-center justify-between px-3 py-1.5 ${
            status?.has_frame && status?.window_found ? 'bottom-[30px]' : 'bottom-1'
          }`}>
            <div className="flex items-center gap-4">
              {status?.recording && status.recording_path && (
                <p className="text-[9px] font-mono text-m-text-muted/50">
                  {status.recording_path.split(/[/\\]/).pop()}
                </p>
              )}
              <p className="text-[8px] font-mono text-m-cyan/50 tracking-widest">
                {status?.recording
                  ? statsOnly ? 'DIAGNOSTIC PREVIEW PAUSED // STATS CAPTURE ACTIVE' : 'DIAGNOSTIC PREVIEW PAUSED // RECORDING UNAFFECTED'
                  : 'DIAGNOSTIC PREVIEW // 0.5 FPS // RECORDING INDEPENDENT'}
              </p>
            </div>
            <div className="flex items-center gap-4">
              <p className="text-[8px] font-mono text-m-green/20 tracking-widest">
                IRT 7962 // TGSSPASK 7211
              </p>
              <p className="text-[9px] font-mono text-m-green/30 tracking-wider">
                {status?.capture_mode === 'wgc' ? `WGC // ${status?.capture_resolution || '...'}` : status?.capture_mode?.toUpperCase() || ''}
              </p>
            </div>
          </div>

          {/* Draw the same normalized regions used by the active capture profile. */}
          {status?.active && status?.capture_mode === 'wgc' && status?.has_frame && profile &&
            Object.entries(profile.regions).map(([name, [x0, y0, x1, y1]]) => (
              <div key={name} className="absolute z-10 pointer-events-none" style={{
                left: `${x0 * 100}%`, top: `${y0 * 100}%`,
                width: `${(x1 - x0) * 100}%`, height: `${(y1 - y0) * 100}%`,
              }}>
                <span className="absolute -top-4 left-0 text-[8px] font-mono text-m-cyan tracking-wider">OCR.{name.toUpperCase()}</span>
                <div className="w-full h-full border border-m-cyan/30 bg-m-cyan/[0.02] overflow-hidden relative">
                  <ScanLine gradient="from-m-cyan/[0.1]" />
                </div>
              </div>
            ))}

          {/* The actual feed — no PIL debug overlay */}
          {hasPreview && frameKey !== null ? (
            <img
              src={getFrameUrl(frameKey)}
              alt=""
              className="w-full relative z-0 text-transparent"
            />
          ) : (
            <div className="h-[400px] flex items-center justify-center flex-col gap-4 relative z-0">
              {/* Empty state — cyberpunk terminal */}
              <div className="animate-glitch">
                <p className="text-m-green/60 text-lg font-mono tracking-[0.3em] font-bold">
                  {error
                    ? 'ENGINE.OFFLINE'
                    : status?.capture_mode === 'unavailable'
                      ? 'RECORDER.MISSING'
                      : status?.capture_mode === 'wgc' && status?.window_found
                        ? 'INITIALIZING...'
                        : 'AWAITING SIGNAL'}
                </p>
              </div>
              <div className="text-center space-y-2">
                <p className="text-m-text-muted text-[10px] font-mono tracking-[0.2em]">
                  {status?.capture_mode === 'unavailable' ? 'RECORDER.MISSING' : status?.active ? 'ENGINE.ACTIVE' : 'ENGINE.STANDBY'} // {status?.capture_mode?.toUpperCase() || 'NONE'}
                </p>
                {!(status?.capture_mode === 'wgc' && status?.window_found) && (
                  <p className="text-m-text-muted text-[10px] font-mono tracking-wider">
                    {status?.capture_error || (status?.capture_mode === 'unavailable'
                      ? 'Rust recorder binary not found — build with cargo or download from releases'
                      : 'Launch Marathon to begin detection')}
                  </p>
                )}
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Pipeline Overview */}
      <div>
        <div className="flex items-center justify-between mb-3">
          <p className="label-tag text-m-text-muted">PIPELINE.STATUS</p>
          <div className="flex items-center gap-3 text-[10px] font-mono text-m-text-muted">
            {status?.processing_guard_active && (
              <span className="text-m-yellow">
                {fullGameGuard ? 'FULL GAME GUARD' : 'RUN GUARD'}
              </span>
            )}
            <span>{processingItems.length} TOTAL</span>
            {(counts.done || 0) > 0 && <span className="text-m-green">{counts.done} DONE</span>}
            {(counts.error || 0) > 0 && (
              <>
                <span className="text-m-red">{counts.error} FAILED</span>
                <button
                  onClick={() => {
                    dismissAllFailed()
                      .then(() => addToast({ type: 'info', title: 'CLEARED', body: `${counts.error} failed item(s) removed` }))
                      .catch(() => addToast({ type: 'error', title: 'CLEAR FAILED', body: 'Could not clear failed items' }))
                  }}
                  className="label-tag px-2 py-0.5 border border-m-red/40 text-m-red hover:bg-m-red/10 transition-all"
                >
                  CLEAR FAILED
                </button>
              </>
            )}
          </div>
        </div>
      <div className="bg-m-card border border-m-border px-6 pt-4 pb-5 relative overflow-hidden">
        {status?.processing_guard_active && (pausedItems.length > 0 || queuedCount > 0) && (
          <div className="mb-4 border border-m-yellow/30 bg-m-yellow/[0.04] px-4 py-3 flex items-center justify-between gap-4">
            <div>
              <p className="text-[10px] font-mono font-bold tracking-[0.16em] text-m-yellow">
                {fullGameGuard ? 'PROCESSING PAUSED WHILE MARATHON IS OPEN' : 'PROCESSING PAUSED FOR THIS MATCH'}
              </p>
              <p className="mt-1 text-[9px] font-mono tracking-wider text-m-text-muted">
                {pausedOcr > 0 && <>{pausedOcr} OCR JOB{pausedOcr === 1 ? '' : 'S'} PAUSED · </>}
                {pausedHighlights > 0 && <>{pausedHighlights} HIGHLIGHT JOB{pausedHighlights === 1 ? '' : 'S'} PAUSED · </>}
                {queuedCount > 0 && <>{queuedCount} QUEUED · </>}
                RESUMES {fullGameGuard ? 'WHEN MARATHON CLOSES' : 'AFTER THE MATCH'}
              </p>
            </div>
            <span className="shrink-0 text-[10px] font-mono font-bold text-m-yellow">
              {fullGameGuard ? 'FULL GAME' : 'RUN ONLY'}
            </span>
          </div>
        )}

        {/* Pill-shaped pipeline — Marathon HUD style */}
        {(() => {
          const phases = [
            { label: 'PHASE.00 // QUEUE', stages: PIPELINE_STAGES.slice(0, 1) },
            { label: 'PHASE.01 // STATS', stages: PIPELINE_STAGES.slice(1, 3) },
            { label: 'PHASE.02 // NARRATIVE', stages: PIPELINE_STAGES.slice(3) },
          ]

          function pillColor(key: string, hasItems: boolean) {
            if (!hasItems) return 'border-m-border/20 bg-m-surface/50'
            if (key === 'done') return 'border-m-green bg-m-green/15'
            if (key === 'queued') return 'border-m-text-muted/60 bg-m-text-muted/5'
            return 'border-m-cyan bg-m-cyan/10 animate-pill-glow'
          }

          function pillTextColor(key: string, hasItems: boolean) {
            if (!hasItems) return 'text-m-text-muted/25'
            if (key === 'done') return 'text-m-green'
            if (key === 'queued') return 'text-m-text-muted'
            return 'text-m-cyan'
          }

          return (
            <div className="flex items-start gap-4">
              {phases.map((phase, pi) => (
                <div key={pi} style={{ flex: phase.stages.length }}>
                  <p className="text-[8px] font-mono tracking-[0.2em] text-m-text-muted/40 mb-2">{phase.label}</p>
                  <div className="flex gap-[2px]">
                    {phase.stages.map((stage, si) => {
                      const phaseCount = stage.key === 'analyzing_gameplay'
                        ? (counts[stage.key] || 0) + (counts['analyzing'] || 0)
                        : (counts[stage.key] || 0)
                      const count = phaseCount - pausedItems.filter(item => item.status === stage.key).length
                      const hasItems = count > 0
                      const isFirst = si === 0
                      const isLast = si === phase.stages.length - 1
                      const rounded = isFirst && isLast
                        ? 'rounded-full'
                        : isFirst
                          ? 'rounded-l-full rounded-r-[3px]'
                          : isLast
                            ? 'rounded-r-full rounded-l-[3px]'
                            : 'rounded-[3px]'

                      return (
                        <div
                          key={stage.key}
                          className={`flex-1 flex items-center justify-center border ${rounded} h-7 transition-all ${pillColor(stage.key, hasItems)}`}
                        >
                          <span className={`text-[9px] font-mono font-bold tracking-wider ${pillTextColor(stage.key, hasItems)}`}>
                            {hasItems ? `${count} ${stage.label}` : stage.label}
                          </span>
                        </div>
                      )
                    })}
                  </div>
                </div>
              ))}
            </div>
          )
        })()}
      </div>
      </div>

      {/* Processing Queue - always visible */}
      <div>
        <p className="label-tag text-m-text-muted mb-3">PROCESSING.QUEUE</p>
        <div className="bg-m-card border border-m-border">
          {displayItems.length === 0 ? (
            <div className="px-5 py-4 flex items-center gap-3">
              <div className="w-2 h-2 bg-m-text-muted/40 rounded-full" />
              <span className="text-xs font-mono text-m-text-muted">
                WAITING FOR RUNS
              </span>
            </div>
          ) : (
            <div className="divide-y divide-m-border max-h-[500px] overflow-y-auto">
              {displayItems.map((item, i) => (
                <div key={`${item.file}-${i}`} className="px-5 py-3 flex items-center gap-4">
                  {/* Thumbnail */}
                  {item.thumbnail ? (
                    <img
                      src={getThumbnailUrl(item.thumbnail)}
                      alt=""
                      className="w-16 h-9 object-cover rounded border border-m-border flex-shrink-0"
                    />
                  ) : (
                    <div className="w-16 h-9 bg-m-border/30 rounded border border-m-border flex-shrink-0" />
                  )}


                  {/* Info */}
                  <div className="flex-1 min-w-0">
                    <span className="text-xs font-mono text-m-text truncate block">
                      {item.file}
                    </span>
                    <div className="flex items-center gap-3 mt-0.5">
                      {item.created_at && (
                        <span className="text-[10px] font-mono text-m-text-muted">
                          TIME: {formatTimestamp(item.created_at)}
                        </span>
                      )}
                      {item.duration_seconds && (
                        <span className="text-[10px] font-mono text-m-text-muted">
                          LENGTH: {formatTime(item.duration_seconds)}
                        </span>
                      )}
                      {item.status === 'error' && (
                        <span className="text-[10px] font-mono text-m-red">FAILED</span>
                      )}
                    </div>
                  </div>

                  {/* Status + actions — fixed width for alignment */}
                  <div className="flex items-center gap-3 flex-shrink-0 w-[240px] justify-end">
                    {item.status === 'error' ? (
                      <div className="flex items-center gap-2">
                        <button
                          onClick={() => {
                            api.post(`/capture/recording/retry`, { filename: item.file })
                              .then(() => addToast({ type: 'info', title: 'RETRYING', body: item.file }))
                              .catch(() => addToast({ type: 'error', title: 'RETRY FAILED', body: item.file }))
                          }}
                          className="label-tag px-2 py-1 border border-m-yellow/40 text-m-yellow hover:bg-m-yellow/10 transition-all"
                        >
                          RETRY
                        </button>
                        <button
                          onClick={() => {
                            dismissRecording(item.file)
                              .then(() => addToast({ type: 'info', title: 'CLEARED', body: item.file }))
                              .catch(() => addToast({ type: 'error', title: 'CLEAR FAILED', body: item.file }))
                          }}
                          className="label-tag px-2 py-1 border border-m-red/40 text-m-red hover:bg-m-red/10 transition-all"
                        >
                          CLEAR
                        </button>
                        <div className="flex flex-col items-end">
                          <span className="text-xs font-mono font-bold tracking-wider text-m-red">
                            FAILED
                          </span>
                          {item.detail && (
                            <span className="text-[8px] font-mono text-m-red/50 tracking-wider truncate max-w-[120px]" title={item.detail}>
                              {item.detail}
                            </span>
                          )}
                        </div>
                      </div>
                    ) : (
                      <PipelineProgress status={item.status} detail={item.detail} p1Failed={item.p1_failed} p2Failed={item.p2_failed} runId={item.run_id} autoP2={status?.auto_p2} pausedForGameplay={item.paused_for_gameplay} pausedPhase={item.paused_phase} />
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>

    </div>
  )
}
