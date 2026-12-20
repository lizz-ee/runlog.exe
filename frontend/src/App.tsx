import { lazy, Suspense, useEffect, useRef } from 'react'
import { useStore } from './lib/store'
import { getRecentRuns, getOverviewStats, getRunners, getLoadouts, getCaptureStatus, getSettings, authenticatedMediaUrl } from './lib/api'
import { onScreenshotParsed } from './lib/electron'
import type { CaptureStatus } from './lib/types'
import Sidebar from './components/Sidebar'
import Toasts from './components/Toasts'
import TitleBar from './components/TitleBar'
import ErrorBoundary from './components/ErrorBoundary'

const Dashboard = lazy(() => import('./components/Dashboard'))
const RunHistory = lazy(() => import('./components/RunHistory'))
const Maps = lazy(() => import('./components/Maps'))
const Live = lazy(() => import('./components/Live'))
const Shells = lazy(() => import('./components/Shells'))
const Squad = lazy(() => import('./components/Squad'))
const Settings = lazy(() => import('./components/Settings'))
const Uplink = lazy(() => import('./components/Uplink'))

const MAP_VIEW_TO_SELECTION: Record<string, { name: string; variant?: 'Day' | 'Night' }> = {
  'map-perimeter': { name: 'Perimeter' },
  'map-dire-marsh': { name: 'Dire Marsh' },
  'map-dire-marsh-day': { name: 'Dire Marsh', variant: 'Day' },
  'map-dire-marsh-night': { name: 'Dire Marsh', variant: 'Night' },
  'map-outpost': { name: 'Outpost' },
  'map-cryo-archive': { name: 'Cryo Archive' },
}

function getSeenRunId(): number | null {
  const v = sessionStorage.getItem('runlog_lastSeenRunId')
  return v ? parseInt(v, 10) : null
}
function setSeenRunId(id: number) {
  sessionStorage.setItem('runlog_lastSeenRunId', String(id))
}
function wasResumeToastShown(): boolean {
  return sessionStorage.getItem('runlog_resumeToastShown') === '1'
}
function markResumeToastShown() {
  sessionStorage.setItem('runlog_resumeToastShown', '1')
}

export default function App() {
  const view = useStore(s => s.view)
  const lastRunId = useStore(s => s.captureStatus?.last_result?.run_id)
  const phase1RunId = useStore(s => s.captureStatus?.processing_items?.find(item => item.status === 'phase1_done' && item.run_id)?.run_id)
  const processingFiles = useStore(s => s.captureStatus?.processing_items?.map(item => item.file).join('\0') || '')
  const resumedCount = useStore(s => s.captureStatus?.resumed_count || 0)
  const resourceMode = useStore(s => s.resourceMode)
  const { setRuns, setStats, setRunners, setLoadouts, addToast, setPendingCapture, setCaptureStatus, setCaptureError, refreshData, refreshUnviewed, setResourceMode } = useStore.getState()

  useEffect(() => {
    getSettings().then(settings => setResourceMode(settings.resource_mode || 'balanced'))
      .catch(error => console.error('Failed to load resource settings:', error))
  }, [])

  useEffect(() => {
    async function load() {
      try {
        const [runs, stats, runners, loadouts] = await Promise.all([
          getRecentRuns(20),
          getOverviewStats(),
          getRunners(),
          getLoadouts(),
        ])
        setRuns(runs)
        setStats(stats)
        setRunners(runners)
        setLoadouts(loadouts)
      } catch (e) {
        console.error('Failed to load data:', e)
      }
    }
    load()
  }, [])

  useEffect(() => {
    return onScreenshotParsed((event) => {
      setPendingCapture(event)
      if (event.type === 'run') {
        const d = event.data as Record<string, number | string | boolean | null>
        const status = d.survived === true ? 'EXTRACTED' : d.survived === false ? 'KIA' : 'UNCONFIRMED'
        const kills = (Number(d.combatant_eliminations) || 0) + (Number(d.runner_eliminations) || 0)
        addToast({
          type: d.survived === true ? 'success' : d.survived === false ? 'error' : 'info',
          title: `RUN CAPTURED — ${status}`,
          body: `${kills} KILLS | $${d.loot_value_total || 0} LOOT | ${d.map_name || 'UNKNOWN'}${d.map_variant ? ` // ${d.map_variant}` : ''}`,
        })
      } else if (event.type === 'spawn') {
        const d = event.data as Record<string, string | null>
        addToast({
          type: 'info',
          title: 'SPAWN LOGGED',
          body: `${d.map_name || 'UNKNOWN'} — ${d.spawn_location || 'UNKNOWN'}`,
        })
      }
    })
  }, [])

  // SSE for real-time capture status, with polling fallback
  useEffect(() => {
    let eventSource: EventSource | null = null
    let interval: number | undefined
    let intervalMs = 0
    let request: AbortController | undefined
    let revision = 0
    let disposed = false

    function handleStatusUpdate(status: CaptureStatus) {
      setCaptureStatus(status)
      setCaptureError(null)
    }

    async function poll() {
      if (request || disposed || document.hidden) return
      const controller = new AbortController()
      request = controller
      const atStart = revision
      try {
        const s = await getCaptureStatus(controller.signal)
        if (!controller.signal.aborted && revision === atStart) handleStatusUpdate(s)
      } catch {
        if (!controller.signal.aborted && revision === atStart) setCaptureError('Capture engine not running')
      } finally {
        if (request === controller) request = undefined
      }
    }

    function schedulePoll(refresh = false) {
      if (disposed) return
      if (document.hidden) {
        window.clearInterval(interval)
        intervalMs = 0
        request?.abort()
        request = undefined
        return
      }
      if (refresh) void poll()
      const period = eventSource && eventSource.readyState === EventSource.OPEN ? 5000 : 20000
      if (intervalMs === period) return
      window.clearInterval(interval)
      intervalMs = period
      interval = window.setInterval(poll, period)
    }
    const visibilityChanged = () => schedulePoll(true)

    // Try SSE first
    try {
      eventSource = new EventSource(authenticatedMediaUrl('/api/sse/events'))
      eventSource.addEventListener('capture_status', (e) => {
        try {
          const status = JSON.parse((e as MessageEvent).data)
          revision++
          handleStatusUpdate(status)
        } catch (err) {
          console.error('[SSE] Failed to parse capture_status:', err)
        }
      })
      eventSource.onopen = () => schedulePoll()
      eventSource.onerror = () => schedulePoll()
    } catch {
      eventSource = null
    }

    // The desktop HUD already tracks recording independently. A dashboard in
    // the tray needs push events and one fresh snapshot when it becomes visible.
    document.addEventListener('visibilitychange', visibilityChanged)
    schedulePoll(true)

    return () => {
      disposed = true
      document.removeEventListener('visibilitychange', visibilityChanged)
      eventSource?.close()
      request?.abort()
      window.clearInterval(interval)
    }
  }, [])

  // Auto-refresh dashboard data when a new run is processed
  useEffect(() => {
    const newRunId = lastRunId
    if (newRunId && newRunId !== getSeenRunId()) {
      setSeenRunId(newRunId)
      refreshData()
      addToast({
        type: 'success',
        title: 'RUN PROCESSED',
        body: 'Run analyzed and saved',
      })
    }
  }, [lastRunId])

  // Refresh dashboard when Phase 1 stats are ready
  useEffect(() => {
    if (phase1RunId) {
      refreshData()
    }
  }, [phase1RunId])

  // Notify when a run finishes processing (item vanishes from queue)
  const prevItemFiles = useRef<Set<string>>(new Set())
  useEffect(() => {
    const currentFiles = new Set(processingFiles ? processingFiles.split('\0') : [])
    const prevFiles = prevItemFiles.current

    // Check if any items from previous set are gone (completed/removed)
    if (prevFiles.size > 0) {
      const removed = [...prevFiles].filter(f => !currentFiles.has(f))
      if (removed.length > 0) {
        refreshData()
        refreshUnviewed()
      }
    }
    prevItemFiles.current = currentFiles
  }, [processingFiles])

  // Show toast for auto-resumed recordings
  useEffect(() => {
    if (resumedCount > 0 && !wasResumeToastShown()) {
      markResumeToastShown()
      addToast({
        type: 'info',
        title: 'RESUMING PROCESSING',
        body: `Found ${resumedCount} unprocessed recording${resumedCount > 1 ? 's' : ''} from last session`,
      })
    }
  }, [resumedCount])

  const mapSelection = MAP_VIEW_TO_SELECTION[view]

  return (
    <div className={`flex flex-col h-screen bg-m-bg splash-bg ${resourceMode === 'low' ? 'resource-low' : ''}`}>
      {/* Splash background elements */}
      {/* Corner deco — centered in the main area's bottom-right padding */}
      <div className="corner-bracket corner-br" />
      <div className="fixed bottom-[1rem] right-[3.5rem] text-[8px] tracking-widest font-mono text-m-text-muted/15 select-none pointer-events-none z-[2]">
        0x4D415241 // 0x54484F4E
      </div>
      <TitleBar />
      <div className="flex flex-1 overflow-hidden relative z-10">
      <Sidebar />
      <main className="flex-1 overflow-y-auto px-8 pt-5 pb-8">
        <ErrorBoundary>
        <Suspense fallback={<div className="label-tag text-m-text-muted">LOADING...</div>}>
          {view === 'dashboard' && <Dashboard />}
          {view === 'history' && <RunHistory />}
          {view === 'shells' && <Shells />}
          {view === 'squad' && <Squad />}
          {mapSelection && <Maps selectedMap={mapSelection.name} variant={mapSelection.variant} />}
          {view === 'live' && <Live />}
          {view === 'uplink' && <Uplink />}
          {view === 'settings' && <Settings />}
        </Suspense>
        </ErrorBoundary>
      </main>
      <Toasts />
      </div>
    </div>
  )
}
