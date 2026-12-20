import { useEffect, useLayoutEffect, useState, useCallback, useRef, useSyncExternalStore } from 'react'
import { flushSync } from 'react-dom'
import { format } from 'date-fns'
import { getRuns, updateRun, getClips, getClipUrl, getRecordingAssets, getPendingRecordingCleanups, api, markRunViewed, toggleFavorite, cutClip, deleteClip, deleteKeptRecording } from '../lib/api'
import { scheduledReleaseLabel, useShellCatalog } from '../lib/shellCatalog'
import { useStore } from '../lib/store'
import { formatTime } from '../lib/utils'
import type { RecordingAssets } from '../lib/api'
import type { Run, Clip, PaginatedRuns } from '../lib/types'
import rankedIcon from '../assets/ranked.png'
import RunEvidence from './RunEvidence'

// Grade colors — rarity tier system matching NEURAL.LINK
// S=gold, A=purple, B=blue, C=green, D/F=grey
const GRADE_COLORS: Record<string, { text: string; border: string; bg: string }> = {
  S: { text: '#FFD700', border: '#FFD70060', bg: '#FFD70015' },
  A: { text: '#A855F7', border: '#A855F760', bg: '#A855F715' },
  B: { text: '#3B82F6', border: '#3B82F660', bg: '#3B82F615' },
  C: { text: '#22C55E', border: '#22C55E60', bg: '#22C55E15' },
  D: { text: '#888888', border: '#88888860', bg: '#88888815' },
  F: { text: '#888888', border: '#88888860', bg: '#88888815' },
}

/* ── Hexagon Favorite Icon ── */
function HexFavorite({ filled, onClick }: { filled: boolean; onClick: (e: React.MouseEvent) => void }) {
  return (
    <button
      onClick={onClick}
      className={`transition-all ${filled ? 'text-[#c8ff00]' : 'text-m-text-muted/30 hover:text-[#c8ff00]/50'}`}
      title={filled ? 'Unfavorite' : 'Favorite'}
    >
      <svg width="14" height="16" viewBox="0 0 14 16">
        {filled ? (
          <polygon points="7,0 13.5,4 13.5,12 7,16 0.5,12 0.5,4" fill="currentColor" />
        ) : (
          <polygon points="7,0 13.5,4 13.5,12 7,16 0.5,12 0.5,4" fill="none" stroke="currentColor" strokeWidth="1.2" />
        )}
      </svg>
    </button>
  )
}

/* ── Shell Picker (inline edit) ── */
function ShellPicker({ run, onUpdate }: { run: Run; onUpdate: () => void }) {
  const [editing, setEditing] = useState(false)
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState('')
  const { profile, error, retry } = useShellCatalog(editing)
  const handleSelect = async (name: string | null) => {
    setSaving(true)
    setSaveError('')
    try {
      await updateRun(run.id, { shell_name: name })
      setEditing(false)
      onUpdate()
      void useStore.getState().refreshData()
    } catch {
      setSaveError('Could not save the shell. Try again.')
    } finally {
      setSaving(false)
    }
  }

  if (!editing) {
    return (
      <button
        onClick={(e) => { e.stopPropagation(); setSaveError(''); setEditing(true) }}
        className="text-[9px] font-mono text-m-text-muted/40 hover:text-m-green transition-colors ml-3 tracking-wider"
        title="Change shell"
      >
        CHANGE SHELL ✎
      </button>
    )
  }

  return (
    <div className="flex gap-1 flex-wrap mt-1" onClick={e => e.stopPropagation()}>
      {error && <button type="button" onClick={retry} className="text-xs text-m-cyan">Reload shell list</button>}
      {!profile && !error && <span role="status" className="text-xs text-m-text-muted">Loading shells…</span>}
      {profile && !profile.shells.length && <span className="text-xs text-m-text-muted">The active profile has no shells.</span>}
      {profile?.shells.map(name => {
        const release = scheduledReleaseLabel(profile.shell_release_dates?.[name])
        const selected = run.shell_name?.toLowerCase() === name.toLowerCase()
        return <button
          key={name}
          type="button"
          disabled={saving}
          aria-pressed={selected}
          onClick={() => void handleSelect(name)}
          className={`text-[9px] font-mono px-1.5 py-0.5 border transition-all ${
            selected
              ? 'border-m-green text-m-green bg-m-green-glow'
              : 'border-m-border text-m-text-muted hover:text-m-text hover:border-m-text'
          }`}
        >
          {name.toUpperCase()}{release && ` · ${release}`}
        </button>
      })}
      <button
        type="button"
        disabled={saving}
        aria-pressed={run.shell_name == null}
        onClick={() => void handleSelect(null)}
        className="text-[9px] font-mono px-1.5 py-0.5 border border-m-border text-m-text-muted hover:text-m-text"
      >
        UNCONFIRMED
      </button>
      {saveError && <span role="alert" className="text-xs text-m-red">{saveError}</span>}
      <button
        type="button"
        aria-label="Cancel shell change"
        disabled={saving}
        onClick={(e) => { e.stopPropagation(); setEditing(false) }}
        className="text-[9px] font-mono px-1 text-m-text-muted hover:text-m-red"
      >
        ✕
      </button>
    </div>
  )
}

/* ── Clip Timeline — video player with seekbar + IN/OUT editor ── */

let desktopRecording = false
function watchMediaVisibility(onChange: () => void) {
  document.addEventListener('visibilitychange', onChange)
  const unsubscribeDesktop = window.runlog?.onMatchRecording?.(recording => {
    desktopRecording = recording
    onChange()
  })
  const unsubscribe = useStore.subscribe((state, previous) => {
    if (!!state.captureStatus?.recording !== !!previous.captureStatus?.recording) onChange()
  })
  return () => {
    unsubscribeDesktop?.()
    unsubscribe()
    document.removeEventListener('visibilitychange', onChange)
  }
}

const ignoreMediaVisibility = () => () => {}
const matchActive = () => desktopRecording || !!useStore.getState().captureStatus?.recording
const playbackVisibility = () => document.hidden ? (matchActive() ? 'hidden-match' : 'hidden') : 'visible'

function ClipTimeline({ src, clipPath, label: _label, onClose, onClipCreated, onPlayClip }: {
  src: string
  clipPath: string
  label: string
  onClose: () => void
  onClipCreated: () => void
  onPlayClip?: (clipPath: string) => void
}) {
  const videoRef = useRef<HTMLVideoElement>(null)
  const visibility = useSyncExternalStore(watchMediaVisibility, playbackVisibility)
  const resumeWhenShown = useRef(false)
  useLayoutEffect(() => {
    const video = videoRef.current
    if (!video) return
    if (visibility === 'hidden-match') {
      const pauseForMatch = () => {
        if (video.paused || video.ended) return
        resumeWhenShown.current = true
        video.pause()
      }
      pauseForMatch()
      video.addEventListener('play', pauseForMatch)
      return () => video.removeEventListener('play', pauseForMatch)
    }
    if (visibility === 'visible' && resumeWhenShown.current) {
      resumeWhenShown.current = false
      void video.play().catch(() => {})
    }
  }, [visibility])
  useLayoutEffect(() => {
    const video = videoRef.current
    return () => {
      if (!video) return
      video.pause()
      video.removeAttribute('src')
      video.load()
    }
  }, [])
  const timelineRef = useRef<HTMLDivElement>(null)
  const nameInputRef = useRef<HTMLInputElement>(null)
  const [currentTime, setCurrentTime] = useState(0)
  const [duration, setDuration] = useState(0)
  const [isPaused, setIsPaused] = useState(false)
  const [isSeeking, setIsSeeking] = useState(false)
  const [inPoint, setInPoint] = useState<number | null>(null)
  const [outPoint, setOutPoint] = useState<number | null>(null)
  const [isNaming, setIsNaming] = useState(false)
  const [clipName, setClipName] = useState('')
  const [isCreating, setIsCreating] = useState(false)
  const [isLooping, setIsLooping] = useState(true)
  const [draggingMarker, setDraggingMarker] = useState<'in' | 'out' | null>(null)

  // Seek from mouse position on timeline
  const seekFromEvent = useCallback((e: MouseEvent | React.MouseEvent) => {
    if (!timelineRef.current || !videoRef.current || !duration) return
    const rect = timelineRef.current.getBoundingClientRect()
    const x = Math.max(0, Math.min(e.clientX - rect.left, rect.width))
    const time = (x / rect.width) * duration
    videoRef.current.currentTime = time
    setCurrentTime(time)
  }, [duration])

  // Convert mouse X to time on timeline
  const mouseToTime = useCallback((e: MouseEvent) => {
    if (!timelineRef.current || !duration) return null
    const rect = timelineRef.current.getBoundingClientRect()
    const x = Math.max(0, Math.min(e.clientX - rect.left, rect.width))
    return (x / rect.width) * duration
  }, [duration])

  // Global mouse handlers for timeline drag + marker drag
  useEffect(() => {
    if (!isSeeking && !draggingMarker) return
    const handleMove = (e: MouseEvent) => {
      if (draggingMarker) {
        const time = mouseToTime(e)
        if (time === null) return
        if (draggingMarker === 'in') {
          const clamped = outPoint !== null ? Math.min(time, outPoint - 0.1) : time
          setInPoint(Math.max(0, clamped))
        } else {
          const clamped = inPoint !== null ? Math.max(time, inPoint + 0.1) : time
          setOutPoint(Math.min(duration, clamped))
        }
      } else {
        seekFromEvent(e)
      }
    }
    const handleUp = () => {
      setIsSeeking(false)
      setDraggingMarker(null)
    }
    window.addEventListener('mousemove', handleMove)
    window.addEventListener('mouseup', handleUp)
    return () => {
      window.removeEventListener('mousemove', handleMove)
      window.removeEventListener('mouseup', handleUp)
    }
  }, [isSeeking, draggingMarker, seekFromEvent, mouseToTime, inPoint, outPoint, duration])

  // Focus name input when naming mode activates
  useEffect(() => {
    if (isNaming && nameInputRef.current) nameInputRef.current.focus()
  }, [isNaming])

  const handleSetIn = (e: React.MouseEvent) => {
    e.stopPropagation()
    const time = videoRef.current?.currentTime ?? 0
    setInPoint(time)
    if (outPoint !== null && outPoint <= time) setOutPoint(null)
  }

  const handleSetOut = (e: React.MouseEvent) => {
    e.stopPropagation()
    const time = videoRef.current?.currentTime ?? 0
    if (inPoint !== null && time <= inPoint) return
    setOutPoint(time)
    // Jump to IN and start looping preview
    if (inPoint !== null && videoRef.current) {
      videoRef.current.currentTime = inPoint
      videoRef.current.play()
    }
  }

  const handleClear = (e: React.MouseEvent) => {
    e.stopPropagation()
    setInPoint(null)
    setOutPoint(null)
    setIsNaming(false)
    setClipName('')
  }

  const handleCreateClick = (e: React.MouseEvent) => {
    e.stopPropagation()
    setIsNaming(true)
  }

  const handleNameSubmit = async () => {
    if (!clipName.trim() || inPoint === null || outPoint === null) return
    setIsCreating(true)
    try {
      const result = await cutClip(clipPath, inPoint, outPoint, clipName.trim())
      setInPoint(null)
      setOutPoint(null)
      setIsNaming(false)
      setClipName('')
      // Load the new clip into the player
      if (result.filename && onPlayClip) {
        onPlayClip(result.filename)
      }
      // Refresh clips list
      onClipCreated()
      setTimeout(() => onClipCreated(), 1500)
    } catch (err) {
      console.error('Clip creation failed:', err)
    } finally {
      setIsCreating(false)
    }
  }

  const handleNameKeyDown = (e: React.KeyboardEvent) => {
    e.stopPropagation()
    if (e.key === 'Enter') handleNameSubmit()
    if (e.key === 'Escape') { setIsNaming(false); setClipName('') }
  }

  return (
    <div className="mt-3 rounded-2xl overflow-hidden shadow-[0_4px_24px_rgba(0,0,0,0.6)] relative bg-m-black" onClick={e => e.stopPropagation()}>
      {/* Video */}
      <video
        ref={videoRef}
        src={src}
        autoPlay
        loop={isLooping}
        className="w-full"
        onTimeUpdate={() => {
          const t = videoRef.current?.currentTime ?? 0
          setCurrentTime(t)
          // Loop: between IN/OUT if both set, or whole video if no markers
          if (isLooping) {
            if (inPoint !== null && outPoint !== null && t >= outPoint) {
              videoRef.current!.currentTime = inPoint
            }
          }
        }}
        onLoadedMetadata={() => setDuration(videoRef.current?.duration ?? 0)}
        onPlay={() => setIsPaused(false)}
        onPause={() => setIsPaused(true)}
        onClick={(e) => {
          e.stopPropagation()
          const vid = videoRef.current
          if (vid) vid.paused ? vid.play() : vid.pause()
        }}
        style={{ cursor: 'pointer' }}
      />

      {/* CREATE CLIP — absolute center of the entire pill, above controls */}
      {inPoint !== null && outPoint !== null && duration > 0 && !isNaming && (
        <div className="absolute bottom-[90px] left-1/2 -translate-x-1/2 z-30">
          <button onClick={handleCreateClick}
            className="label-tag px-3 py-1 border border-[#c8ff00]/60 text-[#c8ff00] bg-[#c8ff00]/10 hover:bg-[#c8ff00]/20 transition-all whitespace-nowrap shadow-[0_2px_8px_rgba(0,0,0,0.6)]">
            CREATE CLIP // {formatTime(outPoint - inPoint)}
          </button>
        </div>
      )}
      {isNaming && inPoint !== null && outPoint !== null && duration > 0 && (
        <div className="absolute bottom-[90px] left-1/2 -translate-x-1/2 z-30 flex items-center gap-1.5">
          <input
            ref={nameInputRef}
            value={clipName}
            onChange={(e) => setClipName(e.target.value)}
            onKeyDown={handleNameKeyDown}
            onClick={(e) => e.stopPropagation()}
            placeholder="name this clip..."
            disabled={isCreating}
            className="text-[11px] font-mono tracking-wider bg-m-black/90 border border-[#c8ff00]/40 text-[#c8ff00] px-2 py-0.5 w-44 focus:outline-none placeholder:text-m-text-muted/40 shadow-[0_2px_8px_rgba(0,0,0,0.6)]"
          />
          {isCreating ? (
            <span className="label-tag text-[#c8ff00] animate-pulse">CUTTING...</span>
          ) : (
            <button onClick={(e) => { e.stopPropagation(); setIsNaming(false); setClipName('') }}
              className="label-tag text-m-text-muted hover:text-m-red transition-colors">
              ✕
            </button>
          )}
        </div>
      )}

      {/* Bottom controls overlay */}
      <div className="absolute bottom-0 left-0 right-0 bg-gradient-to-t from-black/90 via-black/60 to-transparent pt-10 pb-2 px-3 rounded-b-2xl">

        {/* Timeline */}
        <div
          ref={timelineRef}
          className="relative h-5 cursor-pointer mb-2 group/tl"
          onMouseDown={(e) => { e.stopPropagation(); setIsSeeking(true); seekFromEvent(e) }}
        >
          {/* Track background */}
          <div className="absolute left-0 right-0 top-1/2 -translate-y-1/2 h-[3px] bg-white/10 rounded-full" />

          {/* IN/OUT highlighted region */}
          {inPoint !== null && outPoint !== null && duration > 0 && (
            <div
              className="absolute top-1/2 -translate-y-1/2 h-[5px] bg-[#c8ff00]/40 rounded-full"
              style={{
                left: `${(inPoint / duration) * 100}%`,
                width: `${((outPoint - inPoint) / duration) * 100}%`,
              }}
            />
          )}

          {/* Played portion */}
          {duration > 0 && (
            <div
              className="absolute left-0 top-1/2 -translate-y-1/2 h-[3px] bg-m-cyan/50 rounded-full"
              style={{ width: `${(currentTime / duration) * 100}%` }}
            />
          )}

          {/* IN marker — draggable */}
          {inPoint !== null && duration > 0 && (
            <div
              className="absolute top-0 bottom-0 w-[2px] bg-[#c8ff00]"
              style={{ left: `${(inPoint / duration) * 100}%` }}
            >
              <span
                className={`absolute -top-4 left-1/2 -translate-x-1/2 text-[8px] font-mono font-bold tracking-widest cursor-ew-resize select-none px-1 py-0.5 rounded transition-colors ${
                  draggingMarker === 'in' ? 'text-m-cyan bg-m-cyan/10' : 'text-[#c8ff00] hover:text-m-cyan'
                }`}
                style={{ zIndex: 30, textShadow: '0 0 4px rgba(200,255,0,0.5)' }}
                onMouseDown={(e) => { e.stopPropagation(); e.preventDefault(); setDraggingMarker('in') }}
              >IN</span>
            </div>
          )}

          {/* OUT marker — draggable */}
          {outPoint !== null && duration > 0 && (
            <div
              className="absolute top-0 bottom-0 w-[2px] bg-[#c8ff00]"
              style={{ left: `${(outPoint / duration) * 100}%` }}
            >
              <span
                className={`absolute -top-4 left-1/2 -translate-x-1/2 text-[8px] font-mono font-bold tracking-widest cursor-ew-resize select-none px-1 py-0.5 rounded transition-colors ${
                  draggingMarker === 'out' ? 'text-m-cyan bg-m-cyan/10' : 'text-[#c8ff00] hover:text-m-cyan'
                }`}
                style={{ zIndex: 30, textShadow: '0 0 4px rgba(200,255,0,0.5)' }}
                onMouseDown={(e) => { e.stopPropagation(); e.preventDefault(); setDraggingMarker('out') }}
              >OUT</span>
            </div>
          )}

          {/* Playhead */}
          {duration > 0 && (
            <div
              className="absolute top-1/2 -translate-y-1/2 w-3 h-3 bg-m-cyan rounded-full border border-m-cyan -translate-x-1/2"
              style={{
                left: `${(currentTime / duration) * 100}%`,
                boxShadow: '0 0 8px rgba(0,221,255,0.6)',
              }}
            />
          )}
        </div>

        {/* Controls — CSS Grid full width, timecode absolutely positioned left */}
        <div className="relative" style={{ height: 30 }}>
          {/* Far left: timecode — absolute so it doesn't affect grid */}
          <span className="absolute left-0 top-1/2 -translate-y-1/2 text-[11px] font-mono text-m-text tabular-nums tracking-wider whitespace-nowrap">
            {formatTime(currentTime)} // {formatTime(duration)}
          </span>

          {/* Grid: 3 columns, PLAY locked center, takes full width */}
          <div style={{ display: 'grid', gridTemplateColumns: '1fr auto 1fr', alignItems: 'center', height: '100%' }}>
          {/* LEFT column — loop + IN, right-aligned */}
          <div className="flex items-center justify-end gap-2">
            <button onClick={(e) => {
              e.stopPropagation()
              const newLooping = !isLooping
              setIsLooping(newLooping)
              if (newLooping && videoRef.current) {
                // Restart: jump to IN if set, otherwise start of video
                videoRef.current.currentTime = inPoint ?? 0
                videoRef.current.play()
              }
            }}
              className={`label-tag px-2 py-1 border transition-all flex items-center ${
                isLooping
                  ? 'border-[#c8ff00]/60 text-[#c8ff00] bg-[#c8ff00]/10'
                  : 'border-m-border/40 text-m-text-muted hover:text-m-text'
              }`}
              title={isLooping ? 'Disable loop' : 'Enable loop'}>
              ⟳
            </button>
            <button onClick={handleSetIn}
              className={`label-tag px-3 py-1 border transition-all whitespace-nowrap flex items-center ${
                inPoint !== null
                  ? 'border-[#c8ff00]/60 text-[#c8ff00] bg-[#c8ff00]/10'
                  : 'border-m-border/60 text-m-text hover:text-[#c8ff00] hover:border-[#c8ff00]/40'
              }`}>
              [ IN {inPoint !== null ? formatTime(inPoint) : '—'}
            </button>
          </div>

          {/* CENTER column — PLAY only, never moves */}
          <div className="mx-2">
            <button onClick={(e) => {
              e.stopPropagation()
              const vid = videoRef.current
              if (vid) vid.paused ? vid.play() : vid.pause()
            }} className="label-tag px-4 py-1 border border-m-cyan/40 text-m-cyan hover:bg-m-cyan/10 transition-all whitespace-nowrap flex items-center">
              {isPaused ? '▶ PLAY' : '⏸ PAUSE'}
            </button>
          </div>

          {/* RIGHT column — OUT + clear + close, left-aligned */}
          <div className="flex items-center justify-start gap-2">
            <button onClick={handleSetOut}
              className={`label-tag px-3 py-1 border transition-all whitespace-nowrap flex items-center ${
                outPoint !== null
                  ? 'border-[#c8ff00]/60 text-[#c8ff00] bg-[#c8ff00]/10'
                  : 'border-m-border/60 text-m-text hover:text-[#c8ff00] hover:border-[#c8ff00]/40'
              }`}>
              OUT {outPoint !== null ? formatTime(outPoint) : '—'} ]
            </button>
            <button onClick={(inPoint !== null || outPoint !== null) ? handleClear : undefined}
              className={`label-tag px-2 py-1 border transition-all flex items-center ${
                inPoint !== null || outPoint !== null
                  ? 'border-m-red/40 text-m-red hover:bg-m-red/10 cursor-pointer'
                  : 'border-m-border/40 text-m-text-muted/30 cursor-default'
              }`}>
              ✕
            </button>
            <button onClick={(e) => { e.stopPropagation(); onClose() }}
              className="label-tag px-3 py-1 border border-m-border/60 text-m-text hover:text-m-red hover:border-m-red/40 transition-colors whitespace-nowrap flex items-center ml-auto">
              CLOSE
            </button>
          </div>
          </div>
        </div>
      </div>
    </div>
  )
}

/* ── Clip Pill — pill-shaped card with sprite scrub ── */
function ClipPill({ label, thumbnail, sprite, spriteCols, spriteRows, spriteFrames, isActive, onPlay, onDelete }: {
  label: string
  thumbnail: string | null
  sprite: string | null
  spriteCols: number | null
  spriteRows: number | null
  spriteFrames: number | null
  isActive: boolean
  onPlay: (e: React.MouseEvent) => void
  onDelete?: () => void | Promise<void>
}) {
  const pillRef = useRef<HTMLDivElement>(null)
  const [scrubbing, setScrubbing] = useState(false)
  const [scrubProgress, setScrubProgress] = useState(0)
  const [spritePos, setSpritePos] = useState<{ x: number; y: number } | null>(null)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const [deleting, setDeleting] = useState(false)

  const handleMouseMove = useCallback((e: React.MouseEvent) => {
    if (!sprite || !spriteCols || !spriteRows || !spriteFrames || !pillRef.current) return
    const rect = pillRef.current.getBoundingClientRect()
    const x = Math.max(0, Math.min(e.clientX - rect.left, rect.width))
    const progress = x / Math.max(1, rect.width)
    const frameIdx = Math.min(Math.floor(progress * spriteFrames), spriteFrames - 1)
    const col = frameIdx % spriteCols
    const row = Math.floor(frameIdx / spriteCols)
    // Use percentage-based positioning so it scales to any pill size
    const xPct = (col / (spriteCols - 1 || 1)) * 100
    const yPct = (row / (spriteRows - 1 || 1)) * 100
    setSpritePos({ x: xPct, y: yPct })
    setScrubProgress(progress)
    setScrubbing(true)
  }, [sprite, spriteCols, spriteRows, spriteFrames])

  const handleMouseLeave = useCallback(() => {
    setScrubbing(false)
    setScrubProgress(0)
    setSpritePos(null)
  }, [])

  const hasThumbnail = !!thumbnail
  const hasSprite = !!sprite && !!spriteCols

  return (
    <div className="relative group/clip" ref={pillRef}
      onMouseMove={(e) => {
        if (hasSprite) handleMouseMove(e)
        else if (pillRef.current) {
          const rect = pillRef.current.getBoundingClientRect()
          const x = Math.max(0, Math.min(e.clientX - rect.left, rect.width))
          setScrubProgress(x / Math.max(1, rect.width))
          setScrubbing(true)
        }
      }}
      onMouseLeave={() => {
        if (hasSprite) handleMouseLeave()
        setScrubbing(false)
        setScrubProgress(0)
      }}
    >
      <button
        onClick={onPlay}
        className={`w-full rounded-2xl overflow-hidden text-left transition-all relative ${
          isActive
            ? 'ring-2 ring-m-cyan shadow-[0_0_15px_rgba(0,221,255,0.3)]'
            : 'shadow-[0_2px_12px_rgba(0,0,0,0.5)] hover:shadow-[0_4px_20px_rgba(0,0,0,0.7)]'
        }`}
        style={{ aspectRatio: '16/9' }}
      >
        {/* Background: thumbnail, sprite scrub, or placeholder */}
        {scrubbing && hasSprite ? (
          <div className="absolute inset-0 bg-m-black" style={{
            backgroundImage: `url(${sprite})`,
            backgroundPosition: spritePos ? `${spritePos.x}% ${spritePos.y}%` : '0% 0%',
            backgroundSize: `${(spriteCols || 1) * 100}% ${(spriteRows || 1) * 100}%`,
          }} />
        ) : hasThumbnail ? (
          <img src={thumbnail} alt="" className="absolute inset-0 w-full h-full object-cover"
            onError={(e) => { (e.target as HTMLImageElement).style.display = 'none' }} />
        ) : (
          <div className="absolute inset-0 bg-m-border/10 flex items-center justify-center">
            <div className="flex flex-col items-center gap-1">
              <svg width="20" height="20" viewBox="0 0 16 16" fill="currentColor" className="text-m-cyan/60">
                <path d="M4 2l10 6-10 6V2z"/>
              </svg>
              <span className="text-[9px] font-mono text-m-cyan/60 tracking-widest">FULL RECORDING</span>
            </div>
          </div>
        )}

        {/* Bottom bar: scrub track + label */}
        <div className="absolute bottom-0 left-0 right-0 pointer-events-none">
          {/* Gray track background */}
          <div className="relative h-6 bg-black/50 flex items-center justify-center">
            {/* Track line */}
            <div className="absolute left-0 right-0 h-[2px] bg-white/10 rounded-full" />
            {/* Green cursor — only visible while scrubbing */}
            {scrubbing && (
              <div
                className="absolute top-1 bottom-1 w-[2px] rounded-full"
                style={{
                  left: `${scrubProgress * 100}%`,
                  backgroundColor: '#c8ff00',
                  boxShadow: '0 0 6px rgba(200,255,0,0.6), 0 0 12px rgba(200,255,0,0.3)',
                }}
              />
            )}
            {/* Label text on top */}
            <span className="relative z-10 text-[10px] font-mono font-bold tracking-widest text-m-cyan drop-shadow-[0_1px_3px_rgba(0,0,0,0.9)]">
              {label}
            </span>
          </div>
        </div>
      </button>

      {/* Hover delete X */}
      {onDelete && !confirmDelete && !deleting && (
        <button
          onClick={(e) => { e.stopPropagation(); setConfirmDelete(true) }}
          className="absolute top-1 right-1 z-20 w-5 h-5 flex items-center justify-center rounded-full bg-black/70 text-m-text-muted/60 hover:text-m-red hover:bg-black/90 transition-all opacity-0 group-hover/clip:opacity-100"
          title="Delete"
        >
          <svg width="8" height="8" viewBox="0 0 12 12" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
            <path d="M2 2l8 8M10 2l-8 8"/>
          </svg>
        </button>
      )}

      {/* Deleting animation overlay */}
      {deleting && (
        <div className="absolute inset-0 z-30 rounded-2xl overflow-hidden pointer-events-none"
          onClick={(e) => e.stopPropagation()}>
          {/* Red wipe sweeping left to right */}
          <div className="absolute inset-0 bg-m-red/40 animate-wipe-delete" />
          {/* Scanline effect */}
          <div className="absolute inset-0 bg-[repeating-linear-gradient(0deg,transparent,transparent_2px,rgba(0,0,0,0.15)_2px,rgba(0,0,0,0.15)_4px)]" />
          {/* DELETING text */}
          <div className="absolute inset-0 flex items-center justify-center">
            <span className="text-[11px] font-mono font-bold tracking-[0.3em] text-m-red drop-shadow-[0_0_8px_rgba(255,0,68,0.8)] animate-pulse">
              DELETING
            </span>
          </div>
        </div>
      )}

      {/* Confirmation overlay */}
      {confirmDelete && !deleting && (
        <div className="absolute inset-0 z-20 rounded-2xl bg-black/85 flex flex-col items-center justify-center gap-3 p-4"
          onClick={(e) => e.stopPropagation()}>
          <span className="text-[10px] font-mono font-bold tracking-widest text-m-red text-center leading-relaxed">
            DELETE?<br />
            <span className="text-m-text-muted/60 text-[8px]">THIS CANNOT BE UNDONE</span>
          </span>
          <div className="flex gap-2">
            <button
              onClick={async (e) => {
                e.stopPropagation()
                setDeleting(true)
                setConfirmDelete(false)
                try { await onDelete?.() } finally { setDeleting(false) }
              }}
              className="label-tag px-3 py-1 border border-m-red/60 text-m-red hover:bg-m-red/20 transition-all text-[9px]"
            >
              CONFIRM
            </button>
            <button
              onClick={(e) => { e.stopPropagation(); setConfirmDelete(false) }}
              className="label-tag px-3 py-1 border border-m-border/60 text-m-text-muted hover:text-m-text transition-all text-[9px]"
            >
              CANCEL
            </button>
          </div>
        </div>
      )}

    </div>
  )
}

/* ── Clip matcher (exported for Dashboard reuse) ── */
export function matchRunClips(run: Run, clips: Clip[]): Clip[] {
  const d = new Date(run.date)
  const runTs = [
    d.getFullYear(),
    String(d.getMonth() + 1).padStart(2, '0'),
    String(d.getDate()).padStart(2, '0'),
    '_',
    String(d.getHours()).padStart(2, '0'),
    String(d.getMinutes()).padStart(2, '0'),
    String(d.getSeconds()).padStart(2, '0'),
  ].join('')
  // Primary: match by clip timestamp (from clip filename)
  const directMatch = clips.filter(c => c.run_timestamp === runTs)
  if (directMatch.length > 0) return directMatch
  // Secondary: match by run_folder name (recording start timestamp)
  const folderTs = `run_${runTs}`
  const folderMatch = clips.filter(c => c.run_folder === folderTs)
  if (folderMatch.length > 0) return folderMatch
  // No fallback — clips must match by timestamp or folder name.
  // The 2-hour window caused cross-contamination between back-to-back runs.
  return []
}

/* ── Main Component ── */
const RUNS_PER_PAGE = 21

interface HistoryQuery {
  page: number
  outcomeFilter: 'all' | 'survived' | 'died'
  gradeFilter: string
  mapFilter: string
  mapVariantFilter: 'Day' | 'Night' | ''
  rankedFilter: boolean
  favFilter: boolean
}

export default function RunHistory() {
  const focusRunId = useStore(state => state.focusRunId)
  const setFocusRunId = useStore(state => state.setFocusRunId)
  const [query, setQuery] = useState<HistoryQuery>({
    page: 0, outcomeFilter: 'all', gradeFilter: '', mapFilter: '',
    mapVariantFilter: '', rankedFilter: false, favFilter: false,
  })
  const { page, outcomeFilter, gradeFilter, mapFilter, mapVariantFilter, rankedFilter, favFilter } = query
  const [loaded, setLoaded] = useState<{ query: HistoryQuery; data: PaginatedRuns } | null>(null)
  const [failedQuery, setFailedQuery] = useState<HistoryQuery | null>(null)
  const [revision, setRevision] = useState(0)
  const refreshRuns = useCallback(() => setRevision(value => value + 1), [])
  const data = loaded?.query === query ? loaded.data : null
  const pageRuns = data?.items ?? []
  const totalCount = data?.total ?? 0
  const maps = loaded?.data.maps ?? []
  const [clips, setClips] = useState<Clip[]>([])
  const [expanded, setExpanded] = useState<Set<number>>(new Set())
  const lastRunId = useStore(state => state.captureStatus?.last_result?.run_id)
  const doneCount = useStore(state => state.captureStatus?.processing_items?.filter(i => i.status === 'done').length ?? 0)

  const changeFilters = (filters: Partial<Omit<HistoryQuery, 'page'>>) => {
    setQuery(prev => ({ ...prev, ...filters, page: 0 }))
  }

  useEffect(() => {
    let active = true
    const { page, outcomeFilter, gradeFilter, mapFilter, mapVariantFilter, rankedFilter, favFilter } = query
    const params: Record<string, string | number | boolean> = {
      limit: RUNS_PER_PAGE,
      offset: page * RUNS_PER_PAGE,
    }
    if (outcomeFilter === 'survived') params.survived = true
    if (outcomeFilter === 'died') params.survived = false
    if (gradeFilter) params.grade = gradeFilter
    if (mapFilter) params.map_name = mapFilter
    if (mapVariantFilter) params.map_variant = mapVariantFilter
    if (rankedFilter) params.is_ranked = true
    if (favFilter) params.is_favorite = true

    setFailedQuery(null)
    getRuns(params).then(result => {
      if (!active) return
      const lastPage = Math.max(0, Math.ceil(result.total / RUNS_PER_PAGE) - 1)
      if (page > lastPage) {
        setQuery(current => current === query ? { ...current, page: lastPage } : current)
      } else {
        setLoaded({ query, data: result })
      }
    }).catch(error => {
      if (!active) return
      console.error('[RunHistory] fetch runs failed:', error)
      setFailedQuery(query)
    })
    return () => { active = false }
  }, [query, revision, lastRunId, doneCount])

  // Handle focusRunId — new runs are always page 0
  useEffect(() => {
    if (focusRunId) {
      setQuery(current => current.page === 0 ? current : { ...current, page: 0 })
      setExpanded(new Set([focusRunId]))
      setFocusRunId(null)
    }
  }, [focusRunId])

  useEffect(() => {
    let active = true
    getClips().then(result => { if (active) setClips(result) })
      .catch(error => console.error('[RunHistory] fetch clips failed:', error))
    return () => { active = false }
  }, [lastRunId, doneCount])

  const totalPages = Math.max(1, Math.ceil(totalCount / RUNS_PER_PAGE))

  function getRunClips(run: Run): Clip[] {
    return matchRunClips(run, clips)
  }

  const handleToggleFavorite = async (e: React.MouseEvent, runId: number) => {
    e.stopPropagation()
    try {
      await toggleFavorite(runId)
      refreshRuns()
    } catch (err) {
      console.error('Failed to toggle favorite:', err)
    }
  }

  const toggleExpand = (runId: number) => {
    const markViewed = !expanded.has(runId) && pageRuns.some(run => run.id === runId && !run.viewed)
    setExpanded(prev => {
      const next = new Set(prev)
      if (next.has(runId)) next.delete(runId)
      else next.add(runId)
      return next
    })
    if (markViewed) {
      markRunViewed(runId).then(() => {
        refreshRuns()
        void useStore.getState().refreshUnviewed()
      }).catch(error => console.error('[RunHistory] mark run viewed failed:', error))
    }
  }

  return (
    <div className="max-w-7xl mx-auto space-y-4">
      <div>
        <p className="label-tag text-m-green">SYSTEM // RUN.LOG</p>
        <h2 className="text-xl font-display font-black tracking-wider text-m-text mt-1">
          RUN LOG
        </h2>
      </div>

      {/* Filters */}
      <div className="flex items-center gap-3 flex-wrap">
        {/* Outcome filter */}
        <div className="flex gap-[1px] bg-m-border">
          {(['all', 'survived', 'died'] as const).map((f) => (
            <button
              key={f}
              onClick={() => changeFilters({ outcomeFilter: f })}
              className={`px-3 py-2 text-xs tracking-widest uppercase transition-all ${
                outcomeFilter === f
                  ? 'bg-[#c8ff00]/10 text-[#c8ff00] border-b-2 border-[#c8ff00]'
                  : 'bg-m-card text-m-text-muted hover:text-m-text'
              }`}
            >
              {f === 'all' ? 'ALL' : f === 'survived' ? 'EXFIL' : 'KIA'}
            </button>
          ))}
        </div>

        {/* Grade filter */}
        <div className="flex gap-[1px] bg-m-border">
          <button
            onClick={() => changeFilters({ gradeFilter: '' })}
            className={`px-2.5 py-2 text-xs tracking-widest uppercase transition-all ${
              !gradeFilter
                ? 'bg-[#c8ff00]/10 text-[#c8ff00] border-b-2 border-[#c8ff00]'
                : 'bg-m-card text-m-text-muted hover:text-m-text'
            }`}
          >
            ALL
          </button>
          {(['S', 'A', 'B', 'C', 'D', 'F'] as const).map((g) => {
            const gc = GRADE_COLORS[g]
            return (
              <button
                key={g}
                onClick={() => changeFilters({ gradeFilter: gradeFilter === g ? '' : g })}
                className={`px-2.5 py-2 text-xs font-display font-black tracking-wider transition-all ${
                  gradeFilter === g
                    ? 'border-b-2'
                    : 'bg-m-card hover:brightness-125'
                }`}
                style={{
                  color: gc.text,
                  borderColor: gradeFilter === g ? gc.text : undefined,
                  backgroundColor: gradeFilter === g ? gc.bg : undefined,
                }}
              >
                {g}
              </button>
            )
          })}
        </div>

        {/* Map filter */}
        {maps.length > 0 && (
          <select
            value={mapFilter}
            onChange={(e) => changeFilters({ mapFilter: e.target.value, mapVariantFilter: '' })}
            className="px-3 py-2 text-xs bg-m-black text-m-text border border-1 border-m-border focus:outline-none appearance-none"
            style={{ colorScheme: 'dark' }}
          >
            <option value="">ALL ZONES</option>
            {maps.map((m) => (
              <option key={m} value={m!}>{m!.toUpperCase()}</option>
            ))}
          </select>
        )}

        {mapFilter === 'Dire Marsh' && (
          <select
            value={mapVariantFilter}
            onChange={(e) => changeFilters({ mapVariantFilter: e.target.value as HistoryQuery['mapVariantFilter'] })}
            className="px-3 py-2 text-xs bg-m-black text-m-text border border-1 border-m-border focus:outline-none appearance-none"
            style={{ colorScheme: 'dark' }}
          >
            <option value="">ALL VARIANTS</option>
            <option value="Day">DAY</option>
            <option value="Night">NIGHT</option>
          </select>
        )}

        {/* Ranked toggle */}
        <button
          onClick={() => changeFilters({ rankedFilter: !rankedFilter })}
          className={`flex items-center justify-center px-2.5 h-[34px] transition-all border ${
            rankedFilter
              ? 'border-[#c8ff00]/40 bg-[#c8ff00]/10'
              : 'border-m-border hover:border-[#c8ff00]/20'
          }`}
          title="Filter ranked"
        >
          <img src={rankedIcon} alt="Ranked" className={`h-3 w-auto ${rankedFilter ? 'opacity-90' : 'opacity-30 hover:opacity-50'}`} />
        </button>

        {/* Favorites toggle — icon only, Marathon green */}
        <button
          onClick={() => changeFilters({ favFilter: !favFilter })}
          className={`flex items-center justify-center px-2.5 h-[34px] transition-all border ${
            favFilter
              ? 'border-[#c8ff00]/40 text-[#c8ff00] bg-[#c8ff00]/10'
              : 'border-m-border text-m-text-muted hover:text-[#c8ff00]/60'
          }`}
          title="Filter favorites"
        >
          <svg width="14" height="16" viewBox="0 0 14 16">
            {favFilter ? (
              <polygon points="7,0 13.5,4 13.5,12 7,16 0.5,12 0.5,4" fill="currentColor" />
            ) : (
              <polygon points="7,0 13.5,4 13.5,12 7,16 0.5,12 0.5,4" fill="none" stroke="currentColor" strokeWidth="1.2" />
            )}
          </svg>
        </button>

        <span className="label-tag text-m-text-muted ml-auto">
          {data && `${totalCount} TRANSMISSION${totalCount !== 1 ? 'S' : ''}`}
        </span>
      </div>

      {/* Column headers */}
      <div className="grid grid-cols-[36px_6px_auto_1fr_36px_36px_36px_36px_75px_50px_18px] items-center gap-x-3 px-4 py-2 border-b border-m-border">
        <span className="label-tag text-m-text-muted text-center">GRADE</span>
        <span />
        <span className="label-tag text-m-text-muted">SHELL</span>
        <span className="label-tag text-m-text-muted">LOCATION</span>
        <span className="label-tag text-m-text-muted text-right">PVE</span>
        <span className="label-tag text-m-text-muted text-right">RNR</span>
        <span className="label-tag text-m-text-muted text-right">DTH</span>
        <span className="label-tag text-m-text-muted text-right">RVV</span>
        <span className="label-tag text-m-text-muted text-right">LOOT</span>
        <span className="label-tag text-m-text-muted text-right">TIME</span>
        <span />
      </div>

      {/* Run List */}
      {failedQuery === query && (
        <div role="alert" className="border border-m-border bg-m-card p-4 text-sm text-m-text">
          Could not load the run log. <button onClick={refreshRuns} className="text-m-cyan underline">Retry</button>
        </div>
      )}
      {!data ? (
        failedQuery !== query && <p role="status" className="label-tag text-m-text-muted">Loading runs…</p>
      ) : totalCount === 0 ? (
        <div className="border border-1 border-m-border bg-m-card p-10 text-center">
          <p className="text-m-text-muted text-sm">
            {favFilter ? 'NO FAVORITED RUNS' : (outcomeFilter !== 'all' || gradeFilter || mapFilter || rankedFilter) ? 'NO MATCHING RUNS' : 'NO RUNS LOGGED'}
          </p>
          {outcomeFilter === 'all' && !gradeFilter && !mapFilter && !rankedFilter && !favFilter && (
            <p className="label-tag text-m-text-muted mt-2">
              LAUNCH MARATHON TO START AUTO-TRACKING
            </p>
          )}
        </div>
      ) : (
        <div className="border border-1 border-m-green/20 divide-y divide-m-border">
          {pageRuns.map((run) => (
            <RunRow
              key={run.id}
              run={run}
              isExpanded={expanded.has(run.id)}
              onToggle={() => toggleExpand(run.id)}
              onToggleFavorite={(e) => handleToggleFavorite(e, run.id)}
              onUpdate={refreshRuns}
              clips={getRunClips(run)}
              onClipsRefresh={() => { refreshRuns(); getClips().then(setClips).catch((e) => console.error('[RunHistory] refresh clips failed:', e)) }}
            />
          ))}
        </div>
      )}

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-center gap-3 pt-2">
          <button
            onClick={() => setQuery(current => ({ ...current, page: Math.max(0, current.page - 1) }))}
            disabled={page === 0}
            className="label-tag px-3 py-1.5 border border-m-border text-m-text-muted hover:text-m-text hover:border-m-green/40 disabled:opacity-30 disabled:cursor-not-allowed transition-all"
          >
            PREV
          </button>
          <span className="text-[9px] font-mono text-m-text-muted tracking-wider">
            {page + 1} // {totalPages}
          </span>
          <button
            onClick={() => setQuery(current => ({ ...current, page: Math.min(totalPages - 1, current.page + 1) }))}
            disabled={page === totalPages - 1}
            className="label-tag px-3 py-1.5 border border-m-border text-m-text-muted hover:text-m-text hover:border-m-green/40 disabled:opacity-30 disabled:cursor-not-allowed transition-all"
          >
            NEXT
          </button>
        </div>
      )}
    </div>
  )
}

/* ── Run Row (exported for use in Dashboard/Terminal) ── */
export function RunRow({ run, isExpanded, onToggle, onToggleFavorite, onUpdate, clips, onClipsRefresh: _onClipsRefresh }: {
  run: Run
  isExpanded: boolean
  onToggle: () => void
  onToggleFavorite: (e: React.MouseEvent) => void
  onUpdate: () => void
  clips: Clip[]
  onClipsRefresh?: () => void
}) {
  const [highlightsOpen, setHighlightsOpen] = useState(false)
  const watchingAssets = isExpanded && highlightsOpen
  const deferAssets = useSyncExternalStore(
    watchingAssets ? watchMediaVisibility : ignoreMediaVisibility,
    () => watchingAssets && (document.hidden || matchActive()),
  )
  const [debriefOpen, setDebriefOpen] = useState(false)
  const [playingClip, setPlayingClip] = useState<string | null>(null)
  const [recordingCleanupPending, setRecordingCleanupPending] = useState(false)
  const [recordingDeleteWarning, setRecordingDeleteWarning] = useState<string | null>(null)
  const [deletingRecording, setDeletingRecording] = useState(false)
  const [folderSize, setFolderSize] = useState<number | null>(null)
  const [folderSizeTick, setFolderSizeTick] = useState(0)
  // Local clips override — when user creates/deletes clips, fetch fresh from API
  const [localClips, setLocalClips] = useState<Clip[] | null>(null)
  const [recordingAssets, setRecordingAssets] = useState<RecordingAssets | null>(null)
  const activeClips = localClips ?? clips
  const recordingRelPath = run.recording_path
    ? (run.recording_path.split(/[/\\]clips[/\\]/).pop() || '').replace(/\\/g, '/')
    : null
  const runFolder = activeClips[0]?.run_folder || recordingRelPath?.split('/')[0] || null

  const refreshLocalClips = useCallback(() => {
    getClips().then(allClips => {
      const matched = matchRunClips(run, allClips)
      setLocalClips(matched)
    }).catch((e) => console.error('[RunHistory] refresh local clips failed:', e))
  }, [run])

  useEffect(() => {
    if (!isExpanded) return
    let cancelled = false
    getPendingRecordingCleanups().then(ids => {
      if (cancelled) return
      const pending = ids.includes(run.id)
      setRecordingCleanupPending(pending)
      if (pending) setRecordingDeleteWarning('Some recording files are still on disk. Close playback or make the files writable, then retry deletion.')
      else setRecordingDeleteWarning(null)
    }).catch(error => console.error('[RunHistory] Could not check pending recording cleanup:', error))
    return () => { cancelled = true }
  }, [isExpanded, run.id, run.recording_path])

  async function handleDeleteRecording() {
    if (deletingRecording) return
    setDeletingRecording(true)
    setRecordingDeleteWarning(null)
    try {
      // Commit the player unmount and release its Windows handle before the
      // backend tries to stage/remove this recording family.
      if (playingClip && (playingClip === recordingRelPath || recordingCleanupPending)) {
        flushSync(() => setPlayingClip(null))
      }
      const result = await deleteKeptRecording(run.id)
      const pending = result.status === 'cleanup_pending'
      setRecordingCleanupPending(pending)
      if (pending) setRecordingDeleteWarning(result.warning || 'Some recording files are still on disk. Close playback, then retry deletion.')
      onUpdate()
      refreshLocalClips()
      setFolderSizeTick(t => t + 1)
    } catch (error) {
      const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
      setRecordingDeleteWarning(typeof detail === 'string' ? detail : 'Could not delete this recording. Close playback and try again.')
    } finally {
      setDeletingRecording(false)
    }
  }

  useEffect(() => {
    if (!isExpanded || !highlightsOpen || !recordingRelPath) {
      setRecordingAssets(null)
      return
    }
    if (deferAssets) return

    const controller = new AbortController()
    let retryTimer: number | undefined
    let attempts = 0

    const scheduleRetry = () => {
      if (attempts < 24) {
        retryTimer = window.setTimeout(loadAssets, Math.min(5000 * attempts, 30000))
      }
    }
    const loadAssets = () => {
      attempts += 1
      getRecordingAssets(recordingRelPath, controller.signal)
        .then((assets) => {
          if (controller.signal.aborted) return
          setRecordingAssets(assets)

          const spriteReady = !!assets.sprite && !!assets.sprite_cols && !!assets.sprite_rows && !!assets.sprite_frames
          if (!spriteReady) scheduleRetry()
        })
        .catch(error => {
          if (controller.signal.aborted) return
          setRecordingAssets(null)
          const status: number | undefined = error.response?.status
          if (!status || status >= 500 || status === 408 || status === 429) scheduleRetry()
        })
    }

    loadAssets()

    return () => {
      controller.abort()
      if (retryTimer) window.clearTimeout(retryTimer)
    }
  }, [isExpanded, highlightsOpen, recordingRelPath, deferAssets])

  useEffect(() => {
    setFolderSize(null)
    if (!isExpanded || !runFolder) return
    const controller = new AbortController()
    api.get(`/capture/folder-size/${encodeURIComponent(runFolder)}`, { signal: controller.signal })
      .then(({ data }) => { if (!controller.signal.aborted) setFolderSize(data.size_mb) })
      .catch(() => { if (!controller.signal.aborted) setFolderSize(null) })
    return () => controller.abort()
  }, [isExpanded, runFolder, folderSizeTick])

  const gc = run.grade ? (GRADE_COLORS[run.grade] || GRADE_COLORS.D) : null

  return (
    <div>
      {/* Collapsed row */}
      <div
        onClick={onToggle}
        className={`relative grid grid-cols-[36px_6px_auto_1fr_36px_36px_36px_36px_75px_50px_18px] items-center gap-x-3 px-4 py-3 transition-colors cursor-pointer ${
          !run.viewed
            ? 'bg-m-cyan/[0.04] border-l-2 border-l-m-cyan/40 hover:bg-m-cyan/[0.08]'
            : 'bg-m-card hover:bg-m-surface'
        }`}
      >
        {/* Unviewed grid overlay */}
        {!run.viewed && (
          <div className="absolute inset-0 pointer-events-none opacity-[0.03]" style={{
            backgroundImage: 'linear-gradient(to right, rgba(0,221,255,0.4) 1px, transparent 1px), linear-gradient(to bottom, rgba(0,221,255,0.4) 1px, transparent 1px)',
            backgroundSize: '20px 20px',
          }} />
        )}
        {/* Grade badge */}
        {gc ? (
          <span
            className="text-sm font-display font-black text-center px-1 py-0.5 border rounded"
            style={{ color: gc.text, borderColor: gc.border, backgroundColor: gc.bg }}
          >
            {run.grade}
          </span>
        ) : (
          <span className="text-sm font-display font-black text-center text-m-text-muted/30">--</span>
        )}

        {/* Status bar */}
        <div className={`w-1.5 h-8 ${run.survived === true ? 'bg-m-green' : run.survived === false ? 'bg-m-red' : 'bg-m-yellow'}`}
          title={run.survived === true ? 'Extracted' : run.survived === false ? 'Eliminated' : 'Outcome unconfirmed'} />

        {/* Shell */}
        <span className="text-xs text-m-cyan tracking-wider uppercase truncate">
          {run.shell_name ?? '—'}
        </span>

        {/* Map + Spawn */}
        <span className="text-xs text-m-text tracking-wider uppercase truncate flex items-center gap-1.5">
          {run.is_ranked && (
            <img src={rankedIcon} alt="Ranked" className="h-3 w-auto opacity-80" />
          )}
          {run.map_name ?? 'UNKNOWN'}
          {run.needs_review && <span className="text-m-yellow text-[9px]" title="Detected values need review">REVIEW</span>}
          {run.map_variant && (
            <span className={run.map_variant === 'Night' ? 'text-m-cyan' : 'text-m-yellow'}>
              {' '}// {run.map_variant.toUpperCase()}
            </span>
          )}
          {run.spawn_location && (
            <span className="text-m-text-muted"> — {run.spawn_location}</span>
          )}
        </span>

        <span className={`text-xs font-mono text-right ${run.combatant_eliminations ? 'text-white' : 'text-m-text-muted'}`}>
          {run.combatant_eliminations ?? '—'}<span className="text-m-text-muted text-2xs"> PVE</span>
        </span>
        <span className={`text-xs font-mono text-right ${run.runner_eliminations ? 'text-m-cyan' : 'text-m-text-muted'}`}>
          {run.runner_eliminations ?? '—'}<span className="text-m-text-muted text-2xs"> RNR</span>
        </span>
        <span className={`text-xs font-mono text-right ${run.deaths ? 'text-m-red' : 'text-m-text-muted'}`}>
          {run.deaths ?? '—'}<span className="text-m-text-muted text-2xs"> DTH</span>
        </span>
        <span className={`text-xs font-mono text-right ${run.crew_revives ? 'text-m-green' : 'text-m-text-muted'}`}>
          {run.crew_revives ?? '—'}<span className="text-m-text-muted text-2xs"> RVV</span>
        </span>
        <span className={`text-xs font-mono text-right ${
          run.loot_value_total == null ? 'text-m-text-muted' : run.loot_value_total >= 0 ? 'text-m-yellow' : 'text-m-red'
        }`}>
          {run.loot_value_total == null ? '—' : `$${run.loot_value_total.toLocaleString()}`}
        </span>
        <span className="text-xs font-mono text-m-text-muted text-right">
          {run.duration_seconds ? formatTime(run.duration_seconds) : '—'}
        </span>

        {/* Favorite hexagon */}
        <HexFavorite filled={!!run.is_favorite} onClick={onToggleFavorite} />
      </div>

      {/* Expanded content */}
      {isExpanded && (
        <div className="px-6 py-4 bg-m-surface border-t border-m-border space-y-3">
          {/* New compact detail — no repeated data */}
          <div className="space-y-2">
            {/* DATE + CHANGE SHELL */}
            <div className="flex items-center gap-2">
              <span className="text-[9px] font-mono text-m-text-muted tracking-wider w-20">DATE</span>
              <span className="text-[10px] font-mono text-m-text-muted">
                {format(new Date(run.date), 'yyyy.MM.dd HH:mm')}
              </span>
              <ShellPicker run={run} onUpdate={onUpdate} />
            </div>

            {/* SQUAD */}
            <div className="flex items-center gap-2">
              <span className="text-[9px] font-mono text-m-text-muted tracking-wider w-20">SQUAD</span>
              <span className="text-[10px] font-mono text-m-text">
                {run.squad_members && run.squad_members.length > 0
                  ? run.squad_members.join('  ·  ')
                  : run.squad_size === 3
                    ? 'Trio'
                    : run.squad_size === 2
                      ? 'Duo'
                      : 'Solo'}
              </span>
            </div>

            {/* WEAPONS */}
            <div className="flex items-center gap-2">
              <span className="text-[9px] font-mono text-m-text-muted tracking-wider w-20">PRIMARY</span>
              <span className="text-[10px] font-mono text-m-text">{run.primary_weapon ?? '—'}</span>
              <span className="text-[9px] font-mono text-m-text-muted tracking-wider ml-6">SECONDARY</span>
              <span className="text-[10px] font-mono text-m-text">{run.secondary_weapon ?? '—'}</span>
            </div>

            {/* INVENTORY — survived: start → end (+delta), eliminated: just lost value */}
            <div className="flex items-center gap-2">
              <span className="text-[9px] font-mono text-m-text-muted tracking-wider w-20">INVENTORY</span>
              {run.starting_loadout_value != null && run.loot_value_total != null ? (() => {
                const delta = run.loot_value_total - run.starting_loadout_value
                return (
                  <span className="text-[10px] font-mono">
                    <span className="text-m-text-muted">${run.starting_loadout_value.toLocaleString()}</span>
                    <span className="text-m-text-muted"> → </span>
                    <span className={run.loot_value_total >= 0 ? 'text-m-yellow' : 'text-m-red'}>
                      ${run.loot_value_total.toLocaleString()}
                    </span>
                    {run.survived !== false && (
                      <span className={`ml-2 ${delta >= 0 ? 'text-m-green' : 'text-m-red'}`}>
                        ({delta >= 0 ? '+' : ''}{delta.toLocaleString()})
                      </span>
                    )}
                  </span>
                )
              })() : (
                <span className={`text-[10px] font-mono ${run.loot_value_total == null ? 'text-m-text-muted' : run.loot_value_total >= 0 ? 'text-m-yellow' : 'text-m-red'}`}>
                  {run.loot_value_total == null ? 'Unconfirmed' : `$${run.loot_value_total.toLocaleString()}`}
                </span>
              )}
            </div>

            {/* KILLED BY or EXTRACTED//CLEAN */}
            <div className="flex items-center gap-2 flex-wrap">
              {run.survived === true ? (
                <>
                  <span className="text-[9px] font-mono text-m-green tracking-wider">EXTRACTED//CLEAN</span>
                </>
              ) : run.survived === false ? (
                <>
                  <span className="text-[9px] font-mono text-m-text-muted tracking-wider w-20">KILLED BY</span>
                  {run.damage_contributors && run.damage_contributors.length > 0 ? (
                    <span className="text-[10px] font-mono text-m-red">
                      {run.damage_contributors.map((c, i) => (
                        <span key={i}>
                          {i > 0 && <span className="text-m-text-muted/50"> + </span>}
                          {c.finished && run.killed_by ? run.killed_by : c.name} <span className="text-m-text-muted">{c.damage}</span>
                        </span>
                      ))}
                    </span>
                  ) : (
                    <span className="text-[10px] font-mono text-m-red">
                      {run.killed_by
                        ? <>{run.killed_by}{run.killed_by_damage ? <> <span className="text-m-text-muted"> {run.killed_by_damage}</span></> : ''}</>
                        : 'Unknown'}
                    </span>
                  )}
                </>
              ) : <span className="text-[10px] font-mono text-m-yellow">OUTCOME UNCONFIRMED</span>}
            </div>
          </div>

          <RunEvidence run={run} onUpdate={onUpdate} />
          {(recordingCleanupPending || recordingDeleteWarning) && (
            <div role="status" className="border border-m-yellow/30 bg-m-yellow/5 px-3 py-2 space-y-2">
              <p className="text-[10px] font-mono text-m-yellow">{recordingDeleteWarning || 'Recording cleanup is still pending.'}</p>
              <button type="button" disabled={deletingRecording} onClick={event => { event.stopPropagation(); void handleDeleteRecording() }}
                className="label-tag text-m-yellow disabled:opacity-40">
                {deletingRecording ? 'RETRYING CLEANUP…' : recordingCleanupPending ? 'RETRY RECORDING CLEANUP' : 'TRY DELETION AGAIN'}
              </button>
            </div>
          )}

          {/* ▷ HIGHLIGHTS */}
          <div className="border-t border-m-border pt-3">
            <div className="flex items-center justify-between">
              <button
                onClick={(e) => { e.stopPropagation(); setHighlightsOpen(!highlightsOpen) }}
                className="label-tag text-m-text-muted hover:text-m-text transition-colors flex items-center gap-2"
              >
                <span className={`text-[10px] transition-transform ${highlightsOpen ? 'rotate-90' : ''}`}>▷</span>
                HIGHLIGHTS
                {(activeClips.length > 0 || run.recording_path) && (() => {
                  const total = activeClips.length + (run.recording_path ? 1 : 0)
                  return <span className="text-m-cyan text-[9px]">{total} CLIP{total !== 1 ? 'S' : ''}</span>
                })()}
              </button>
              {runFolder && (
                  <button
                    onClick={(e) => {
                      e.stopPropagation()
                      api.post(`/capture/open-folder`, { folder: runFolder })
                    }}
                    className="label-tag px-2 py-0.5 border border-m-border text-m-text-muted hover:text-m-green hover:border-m-green/40 transition-all flex items-center gap-1.5"
                    title="Open clips folder"
                  >
                    <svg width="10" height="10" viewBox="0 0 16 16" fill="currentColor">
                      <path d="M1 3.5A1.5 1.5 0 012.5 2h3.879a1.5 1.5 0 011.06.44l1.122 1.12A1.5 1.5 0 009.62 4H13.5A1.5 1.5 0 0115 5.5v7a1.5 1.5 0 01-1.5 1.5h-11A1.5 1.5 0 011 12.5v-9z"/>
                    </svg>
                    OPEN
                    {folderSize != null && (
                      <span className="text-m-text-muted/40">{folderSize >= 1000 ? `${(folderSize / 1000).toFixed(1)}GB` : `${folderSize}MB`}</span>
                    )}
                  </button>
              )}
            </div>
            {highlightsOpen && (
              <div className="mt-3">
                {activeClips.length === 0 && !run.recording_path ? (
                  <p className="text-xs text-m-text-muted/50">No clips available. Phase 2 may still be processing.</p>
                ) : (
                  <>
                    <div className="grid grid-cols-3 gap-3">
                      {/* Full recording pill */}
                      {recordingRelPath && (() => {
                        return (
                          <ClipPill
                            key="full-run"
                            label="FULL RUN"
                            thumbnail={recordingAssets?.thumbnail ? getClipUrl(recordingAssets.thumbnail) : null}
                            sprite={recordingAssets?.sprite ? getClipUrl(recordingAssets.sprite) : null}
                            spriteCols={recordingAssets?.sprite_cols ?? null}
                            spriteRows={recordingAssets?.sprite_rows ?? null}
                            spriteFrames={recordingAssets?.sprite_frames ?? null}
                            isActive={playingClip === recordingRelPath}
                            onPlay={(e) => { e.stopPropagation(); setPlayingClip(recordingRelPath) }}
                            onDelete={handleDeleteRecording}
                          />
                        )
                      })()}
                      {activeClips.map((clip) => (
                        <ClipPill
                          key={clip.filename}
                          label={clip.type.toUpperCase().replace('_', ' ')}
                          thumbnail={clip.thumbnail ? getClipUrl(clip.thumbnail) : null}
                          sprite={clip.sprite ? getClipUrl(clip.sprite) : null}
                          spriteCols={clip.sprite_cols}
                          spriteRows={clip.sprite_rows}
                          spriteFrames={clip.sprite_frames}
                          isActive={playingClip === clip.filename}
                          onPlay={(e) => { e.stopPropagation(); setPlayingClip(clip.filename) }}
                          onDelete={async () => {
                            try {
                              await deleteClip(clip.filename)
                              if (playingClip === clip.filename) setPlayingClip(null)
                              refreshLocalClips()
                              setFolderSizeTick(t => t + 1)
                            } catch (e) { console.error('Failed to delete clip:', e) }
                          }}
                        />
                      ))}
                    </div>
                    {/* Inline video player with timeline + clip editor */}
                    {playingClip && (
                      <ClipTimeline
                        key={playingClip}
                        src={getClipUrl(playingClip)}
                        clipPath={playingClip}
                        label={playingClip.split('/').pop()?.replace('.mp4', '').replace(/^clip_\d+_\d+_/, '').replace(/_\d+$/, '').replace(/_/g, ' ').toUpperCase() || 'PLAYING'}
                        onClose={() => setPlayingClip(null)}
                        onPlayClip={(newClipPath) => setPlayingClip(newClipPath)}
                        onClipCreated={() => {
                          refreshLocalClips()
                          setTimeout(() => refreshLocalClips(), 1500)
                          setFolderSizeTick(t => t + 1)
                        }}
                      />
                    )}
                  </>
                )}
              </div>
            )}
          </div>

          {/* ▷ DEBRIEF */}
          <div className="border-t border-m-border pt-3">
            <button
              onClick={(e) => { e.stopPropagation(); setDebriefOpen(!debriefOpen) }}
              className="label-tag text-m-text-muted hover:text-m-text transition-colors flex items-center gap-2"
            >
              <span className={`text-[10px] transition-transform ${debriefOpen ? 'rotate-90' : ''}`}>▷</span>
              DEBRIEF
              {run.grade && (
                <span style={{ color: gc?.text }} className="text-[9px] font-display font-black">{run.grade}</span>
              )}
            </button>
            {debriefOpen && (
              <div className="mt-3">
                {run.summary ? (
                  <p className="text-sm text-m-text leading-relaxed whitespace-pre-line pl-4 border-l border-m-border">
                    {run.summary}
                  </p>
                ) : (
                  <p className="text-xs text-m-text-muted/50">No debrief available. Phase 2 may still be processing.</p>
                )}
              </div>
            )}
          </div>
        </div>
      )}

    </div>
  )
}
