const { app, BrowserWindow, Tray, Menu, Notification, nativeImage, ipcMain, dialog, powerSaveBlocker } = require('electron')
const path = require('path')
const fs = require('fs')
const http = require('http')
const { BackendManager, API_PORT, sanitizeLogLine } = require('./backend-manager')
const { isRendererUrl, isTrustedMainFrame, externalUrl, ownedMediaPath } = require('./bridge-security')
const { applyHiddenProcessBudget, applyAppRenderingSettings, applyHiddenWindowBudget, startDesktopStatusPolling } = require('./hidden-test-budget')

// Auto-updater — uncomment when code signing + GitHub releases are configured
// const { initAutoUpdater } = require('./auto-updater')

const isDev = !app.isPackaged
const isHiddenTest = process.env.RUNLOG_TEST_HIDDEN === '1'
applyHiddenProcessBudget(process.env, isHiddenTest)
const rendererEntry = path.resolve(__dirname, '../dist/index.html')

function loadDesktopSettings() {
  try {
    const settingsPath = path.join(app.getPath('userData'), 'settings.json')
    return JSON.parse(fs.readFileSync(settingsPath, 'utf-8'))
  } catch {
    return {}
  }
}

// Hardware acceleration remains the default: Chromium's software compositor
// costs substantially more CPU and memory on a 4K desktop. Keep an opt-out in
// SYS.CONFIG for driver-specific troubleshooting (restart required).
const initialDesktopSettings = loadDesktopSettings()
applyAppRenderingSettings(app, initialDesktopSettings, isHiddenTest)

// ── Window state persistence ─────────────────────────────────────────
const stateFile = path.join(app.getPath('userData'), 'window-state.json')

function loadWindowState() {
  try {
    return JSON.parse(fs.readFileSync(stateFile, 'utf-8'))
  } catch { return null }
}

function saveWindowState() {
  if (!mainWindow || mainWindow.isDestroyed()) return
  const bounds = mainWindow.getBounds()
  const isMaximized = mainWindow.isMaximized()
  fs.writeFileSync(stateFile, JSON.stringify({ ...bounds, isMaximized }))
}

let mainWindow = null
let overlayWindow = null
let latestOverlayState = { state: '', detail: '' }
let tray = null
let backendManager = null
let fatalRendererErrorShown = false

// ── Helpers ────────────────────────────────────────────────────────

// ── Overlay settings ──────────────────────────────────────────────
const overlaySettingsFile = path.join(app.getPath('userData'), 'overlay-settings.json')

const OVERLAY_SIZES = {
  small: { width: 250, height: 24, fontSize: 9 },
  medium: { width: 290, height: 30, fontSize: 11 },
  large: { width: 360, height: 38, fontSize: 14 },
}

function loadOverlaySettings() {
  let saved = {}
  try {
    saved = JSON.parse(fs.readFileSync(overlaySettingsFile, 'utf-8')) || {}
  } catch {}
  const hasCustomPosition = Number.isFinite(saved.customX) && Number.isFinite(saved.customY)
  return {
    enabled: typeof saved.enabled === 'boolean' ? saved.enabled : true,
    corner: ['top-left', 'top-center', 'top-right', 'bottom-left', 'bottom-center', 'bottom-right'].includes(saved.corner)
      || (saved.corner === 'custom' && hasCustomPosition) ? saved.corner : 'top-left',
    customX: hasCustomPosition ? Math.max(0, Math.min(100, saved.customX)) : undefined,
    customY: hasCustomPosition ? Math.max(0, Math.min(100, saved.customY)) : undefined,
    opacity: Number.isFinite(saved.opacity) ? Math.max(0, Math.min(100, saved.opacity)) : 88,
    size: Object.prototype.hasOwnProperty.call(OVERLAY_SIZES, saved.size) ? saved.size : 'medium',
    closeWhenDone: saved.closeWhenDone === true,
    autoHideMain: saved.autoHideMain === true,
  }
}

function saveOverlaySettings(settings) {
  try {
    fs.writeFileSync(overlaySettingsFile + '.tmp', JSON.stringify(settings))
    fs.renameSync(overlaySettingsFile + '.tmp', overlaySettingsFile)
  } catch (error) { console.error('[overlay] Could not save settings:', error.message) }
}

function autoHideMainForGameplay() {
  const settings = loadOverlaySettings()
  // Opt-in only. Older settings files do not contain autoHideMain, and must
  // not inherit the old focus-driven behavior that made Snipping Tool,
  // Alt-Tab, or clicking another app hide RunLog to the tray.
  if (settings.autoHideMain !== true) return
  if (!mainWindow || mainWindow.isDestroyed() || !mainWindow.isVisible()) return

  mainWindow.hide()
  console.log('[performance] Dashboard hidden while Marathon is active; capture and HUD remain running')
}

function getOverlayDims() {
  const settings = loadOverlaySettings()
  return OVERLAY_SIZES[settings.size] || OVERLAY_SIZES.medium
}

const OVERLAY_WIN_WIDTH = 500

function getOverlayPosition(corner) {
  const { screen } = require('electron')
  const display = screen.getPrimaryDisplay()
  const wa = display.workArea
  const h = getOverlayDims().height + 28
  const w = OVERLAY_WIN_WIDTH
  if (corner === 'custom') {
    const settings = loadOverlaySettings()
    return {
      x: wa.x + Math.round(settings.customX / 100 * Math.max(0, wa.width - w)),
      y: wa.y + Math.round(settings.customY / 100 * Math.max(0, wa.height - h)),
    }
  }
  switch (corner) {
    case 'top-right': return { x: wa.x + wa.width - w, y: wa.y }
    case 'top-center': return { x: wa.x + Math.round((wa.width - w) / 2), y: wa.y }
    case 'bottom-left': return { x: wa.x, y: wa.y + wa.height - h }
    case 'bottom-center': return { x: wa.x + Math.round((wa.width - w) / 2), y: wa.y + wa.height - h }
    case 'bottom-right': return { x: wa.x + wa.width - w, y: wa.y + wa.height - h }
    default: return { x: wa.x, y: wa.y } // top-left
  }
}

function setOverlayAlign(corner) {
  if (!overlayWindow) return
  overlayWindow.webContents.send('overlay-align', corner)
}

function createOverlay(existingSettings) {
  if (isHiddenTest || overlayWindow) return
  const settings = existingSettings ?? loadOverlaySettings()
  if (!settings.enabled) return
  const dims = getOverlayDims()
  const overlayHeight = dims.height + 28
  const corner = settings.corner || 'top-left'
  const pos = getOverlayPosition(corner)
  const alignment = corner === 'custom'
    ? `${settings.customY < 50 ? 'top' : 'bottom'}-${settings.customX > 66 ? 'right' : settings.customX > 33 ? 'center' : 'left'}`
    : corner
  overlayWindow = new BrowserWindow({
    width: OVERLAY_WIN_WIDTH,
    height: overlayHeight,
    minWidth: 100,
    maxWidth: 600,
    minHeight: overlayHeight,
    maxHeight: overlayHeight,
    x: pos.x,
    y: pos.y,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    focusable: false,
    resizable: false,
    hasShadow: false,
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      backgroundThrottling: true,
      spellcheck: false,
      preload: path.join(__dirname, 'overlay-preload.js'),
    },
  })
  restrictNavigation(overlayWindow, () => false)
  // The NVIDIA fast recorder captures the game display directly. Keep RunLog's
  // own HUD out of the resulting video while it remains visible to the player.
  overlayWindow.setContentProtection(true)
  overlayWindow.setIgnoreMouseEvents(true)
  overlayWindow.setAlwaysOnTop(true, 'screen-saver')  // Highest z-level — stays above fullscreen games
  overlayWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true })

  // Re-assert always-on-top periodically — Windows can steal it on focus change / alt-tab
  overlayWindow._keepAliveInterval = setInterval(() => {
    if (overlayWindow && !overlayWindow.isDestroyed()) {
      overlayWindow.setAlwaysOnTop(true, 'screen-saver')
      if (!overlayWindow.isVisible()) overlayWindow.showInactive()
    }
  }, 10000)

  function cleanupOverlay() {
    if (overlayWindow?._keepAliveInterval) {
      clearInterval(overlayWindow._keepAliveInterval)
      overlayWindow._keepAliveInterval = null
    }
  }
  overlayWindow.on('closed', () => {
    cleanupOverlay()
    overlayWindow = null
  })
  overlayWindow.webContents.on('destroyed', cleanupOverlay)

  const overlayHTML = `<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { width: 100%; height: 100%; }
body { background: transparent; overflow: hidden; user-select: none; -webkit-app-region: no-drag;
       display: flex; flex-direction: column; justify-content: flex-end; }
#bar { background: rgba(5,5,8,0.88); border-bottom: 1px solid rgba(200,255,0,0.15);
       border-right: 1px solid rgba(200,255,0,0.08);
       padding: 0 10px; font: 700 11px 'JetBrains Mono', monospace; letter-spacing: 0.18em;
       color: rgba(200,255,0,0.5); display: inline-flex; align-items: center; gap: 0; height: 30px;
       position: relative; overflow: hidden; white-space: nowrap; width: fit-content; }
#bar::after { content: ''; position: absolute; bottom: 0; left: 0; right: 0; height: 1px;
              background: linear-gradient(90deg, rgba(200,255,0,0.3), transparent 60%); }
#sym { color: rgba(200,255,0,0.25); margin-right: 6px; font-size: 12px; }
#main { color: rgba(200,255,0,0.6); }
#sep { color: rgba(200,255,0,0.15); margin: 0 6px; }
#aux { color: rgba(200,255,0,0.25); font-size: 9px; letter-spacing: 0.25em; }
#bar.rec { border-color: rgba(255,60,60,0.3); }
#bar.rec::after { background: linear-gradient(90deg, rgba(255,60,60,0.4), transparent 60%); }
/* Static REC dot — the 1.2s opacity pulse forced a recomposite of the
   always-on-top overlay every frame for the whole run (battery/heat/frame-timing
   cost on long sessions). A solid dot reads as "recording" without animating. */
#bar.rec #sym { color: rgba(255,60,60,0.95); }
#bar.rec #main { color: rgba(255,60,60,0.75); }
#bar.rec #aux { color: rgba(255,60,60,0.25); }
#wrap { position: relative; display: inline-flex; flex-direction: column; align-items: flex-start; }
#notif { background: rgba(5,5,8,0.92); border: 1px solid rgba(0,255,255,0.3);
         padding: 0 10px; font: 700 9px 'JetBrains Mono', monospace; letter-spacing: 0.2em;
         color: rgba(0,255,255,0.8); height: 24px; display: inline-flex; align-items: center;
         white-space: nowrap; width: fit-content; position: relative;
         transform: translateY(100%); opacity: 0; transition: transform 0.4s ease, opacity 0.3s ease;
         pointer-events: none; margin-bottom: 2px; }
#notif.show { transform: translateY(0); opacity: 1; }
#notif::after { content: ''; position: absolute; bottom: 0; left: 0; right: 0; height: 1px;
                background: linear-gradient(90deg, rgba(0,255,255,0.4), transparent 60%); }
</style></head><body>
<div id="wrap">
  <div id="notif"></div>
  <div id="bar">
    <span id="sym">&#x25C8;</span>
    <span id="main">RUNLOG.EXE</span>
    <span id="sep">&#x2500;&#x2500;</span>
    <span id="aux">INIT</span>
  </div>
</div>
<script>
var _notifTimer = null;
function showNotification(msg, duration) {
  var notif = document.getElementById('notif');
  notif.textContent = msg;
  notif.classList.add('show');
  if (_notifTimer) clearTimeout(_notifTimer);
  _notifTimer = setTimeout(function() {
    notif.classList.remove('show');
    _notifTimer = null;
  }, duration || 4000);
}
function updateOverlayState(s, d) {
  var bar = document.getElementById('bar');
  var sym = document.getElementById('sym');
  var main = document.getElementById('main');
  var aux = document.getElementById('aux');
  if (s === 'recording' || s === 'tracking') {
    bar.className = 'rec';
    sym.innerHTML = '&#x25A0;';
    var parts = (d||'').split('|');
    main.textContent = (s === 'tracking' ? 'STATS ' : 'REC ') + parts[0];
    aux.textContent = parts[1] ? parts[1] : s === 'tracking' ? 'LOCAL OCR' : 'WGC';
  } else {
    bar.className = '';
    sym.innerHTML = '&#x25C8;';
    if (d && d !== 'WATCHING') {
      main.textContent = 'DET: ' + d;
      aux.textContent = 'WGC';
    } else {
      main.textContent = 'RUNLOG.EXE';
      aux.textContent = 'SCAN.ACTIVE';
    }
  }
}
function setAlign(corner) {
  var isRight = corner && corner.includes('right');
  var isCenter = corner && corner.includes('center');
  var isTop = corner && corner.includes('top');
  var hAlign = isRight ? 'flex-end' : isCenter ? 'center' : 'flex-start';
  document.body.style.alignItems = hAlign;
  document.body.style.justifyContent = isTop ? 'flex-start' : 'flex-end';
  var w = document.getElementById('wrap');
  w.style.alignItems = hAlign;
  w.style.flexDirection = isTop ? 'column-reverse' : 'column';
}
function setBarSize(fontSize, height) {
  document.getElementById('bar').style.font = '700 ' + fontSize + 'px "JetBrains Mono", monospace';
  document.getElementById('bar').style.height = height + 'px';
}
if (window.overlayBridge) {
  window.overlayBridge.onState(function(s, d) { updateOverlayState(s, d); });
  window.overlayBridge.onNotification(function(msg, dur) { showNotification(msg, dur); });
  window.overlayBridge.onAlign(function(corner) { setAlign(corner); });
  window.overlayBridge.onResize(function(fontSize, height) { setBarSize(fontSize, height); });
}
</script></body></html>`

  void overlayWindow.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(overlayHTML))
    .catch(error => console.error('[overlay] Could not load the status overlay:', error.message))
  overlayWindow.webContents.on('did-finish-load', () => {
    setOverlayAlign(alignment)
    overlayWindow?.setOpacity((settings.opacity ?? 88) / 100)
    overlayWindow?.webContents.send('overlay-resize', dims.fontSize, dims.height)
    if (latestOverlayState.state) {
      overlayWindow?.webContents.send(
        'overlay-state',
        latestOverlayState.state,
        latestOverlayState.detail,
      )
    }
  })
}

function updateOverlay(state, detail) {
  latestOverlayState = {
    state: state || '',
    detail: (detail || '').toString(),
  }
  if (!overlayWindow) return
  overlayWindow.webContents.send(
    'overlay-state',
    latestOverlayState.state,
    latestOverlayState.detail,
  )
}

function notifyOverlay(message, duration = 4000) {
  if (!overlayWindow || overlayWindow.isDestroyed()) return
  overlayWindow.webContents.send(
    'overlay-notification',
    (message || '').toString(),
    duration,
  )
}

function showNotification(title, body) {
  // Replaced by overlay — no more Windows popups
}

function getCaptureStatus() {
  return new Promise((resolve) => {
    const req = http.get(`http://127.0.0.1:${API_PORT}/api/capture/desktop-status`, {
      headers: backendManager?.getAuthHeaders() || {},
    }, (res) => {
      let data = ''
      res.on('data', (chunk) => { data += chunk })
      res.on('end', () => {
        try { resolve(JSON.parse(data)) } catch { resolve(null) }
      })
    })
    req.on('error', () => resolve(null))
    req.setTimeout(2000, () => { req.destroy(); resolve(null) })
  })
}

function formatOverlayDuration(totalSeconds) {
  const seconds = Math.max(0, Math.floor(Number(totalSeconds) || 0))
  const minutes = Math.floor(seconds / 60)
  return `${minutes}:${String(seconds % 60).padStart(2, '0')}`
}

let lastAuthoritativeRecording = false
let overlaySuppressedAfterRecording = false
let overlayPreviewUntil = 0
let processingSnapshotInitialized = false
let previousProcessingItems = new Map()

async function reconcileOverlayFromBackend() {
  const status = await getCaptureStatus()
  refreshPowerBlocker(status)
  if (!status) return

  const isRecording = Boolean(status.recording)
  const recordingStarted = isRecording && !lastAuthoritativeRecording
  const recordingStopped = !isRecording && lastAuthoritativeRecording
  const previewActive = Date.now() < overlayPreviewUntil

  // Marathon presence and recording state come only from the Python engine.
  // The React dashboard can be hidden, throttled, or not loaded at all.
  if (!status.window_found && !previewActive) {
    overlaySuppressedAfterRecording = false
    if (overlayWindow && !overlayWindow.isDestroyed()) overlayWindow.close()
  } else if (recordingStarted || recordingStopped || !overlayWindow) {
    const settings = loadOverlaySettings()
    if (recordingStarted) overlaySuppressedAfterRecording = false
    if (recordingStopped && settings.closeWhenDone) {
      overlaySuppressedAfterRecording = true
      if (overlayWindow && !overlayWindow.isDestroyed()) overlayWindow.close()
    } else if (settings.enabled && (!overlaySuppressedAfterRecording || isRecording || previewActive)) {
      createOverlay(settings)
    }
  }

  let state = 'active'
  let detail = 'WATCHING'
  if (isRecording) {
    state = status.tracking_mode === 'stats' || status.recording_backend === 'stats' ? 'tracking' : 'recording'
    detail = formatOverlayDuration(status.recording_seconds)
    if (status.recording_health === 'recovering') {
      detail += '|RECOVERING'
    } else if (status.recording_health === 'degraded' || status.recording_health === 'stalled') {
      detail += `|ENC ${Number(status.recording_submitted_fps_recent || 0).toFixed(1)} FPS`
    } else if (status.last_detection === 'endgame') detail += '|RUN.COMPLETE'
    else if (status.last_detection === 'exfiltrated') detail += '|EXFILTRATED'
    else if (status.last_detection === 'eliminated') detail += '|ELIMINATED'
  } else if (status.active && status.last_detection) {
    detail = status.last_detection === 'run'
      ? 'RUN.EXE'
      : String(status.last_detection).toUpperCase().replaceAll('_', '.')
  }

  // Avoid repainting the transparent always-on-top window unless the visible
  // state actually changed.
  if (
    latestOverlayState.state !== state
    || latestOverlayState.detail !== detail
  ) {
    updateOverlay(state, detail)
  }

  lastAuthoritativeRecording = isRecording
  if (recordingStarted || recordingStopped) sendToRenderer('match-recording', isRecording)
  if (recordingStarted) autoHideMainForGameplay()

  // Processing notifications are also backend-derived, so they continue when
  // the dashboard renderer is sleeping behind the game.
  const currentProcessingItems = new Map(
    (status.processing_items || []).map(item => [item.file, item.status]),
  )
  if (processingSnapshotInitialized) {
    for (const [file, itemStatus] of currentProcessingItems) {
      if (
        itemStatus === 'phase1_done'
        && previousProcessingItems.get(file) !== 'phase1_done'
      ) {
        notifyOverlay('NEW STATS AVAILABLE')
      }
    }
    const completed = [...previousProcessingItems.keys()]
      .some(file => !currentProcessingItems.has(file))
    if (completed) notifyOverlay('RUN PROCESSED')
  }
  previousProcessingItems = currentProcessingItems
  processingSnapshotInitialized = true
}

async function checkProcessingActive() {
  const status = await getCaptureStatus()
  if (!status) return 0
  const items = status.processing_items || []
  return items.filter(i => !['done', 'error', 'queued'].includes(i.status)).length
}

// ── Power-save blocker — scoped to actual work ───────────────────────
// Blocking app suspension from boot keeps the machine from idling while
// runlog just sits in the tray. Only hold the blocker while a recording is
// live or the processing pipeline has work (active or queued).

let powerBlockerId = null

function setPowerBlocker(active) {
  if (active && powerBlockerId === null) {
    powerBlockerId = powerSaveBlocker.start('prevent-app-suspension')
    console.log('[power] Suspension blocker ON (recording/processing active)')
  } else if (!active && powerBlockerId !== null) {
    powerSaveBlocker.stop(powerBlockerId)
    powerBlockerId = null
    console.log('[power] Suspension blocker OFF (idle)')
  }
}

function refreshPowerBlocker(status) {
  if (!status) { setPowerBlocker(false); return }
  const items = status.processing_items || []
  const hasWork = !!status.recording
    || (status.queue_size || 0) > 0
    || items.some(i => !['done', 'error'].includes(i.status))
  setPowerBlocker(hasWork)
}

async function confirmQuitIfProcessing() {
  const status = await getCaptureStatus()
  const isRecording = Boolean(status?.recording)
  const items = status?.processing_items || []
  const activeCount = items.filter(i => !['done', 'error', 'queued'].includes(i.status)).length

  if (isRecording && mainWindow && !mainWindow.isDestroyed()) {
    const { response } = await dialog.showMessageBox(mainWindow, {
      type: 'warning',
      buttons: ['Cancel', 'Finalize & Quit'],
      defaultId: 0,
      cancelId: 0,
      title: 'Recording Active',
      message: 'A Marathon recording is still active.',
      detail: 'RunLog will stop capture and finalize the MP4 before the background engine exits.',
    })
    if (response !== 1) return false
  }

  if (activeCount > 0 && mainWindow && !mainWindow.isDestroyed()) {
    const { response } = await dialog.showMessageBox(mainWindow, {
      type: 'warning',
      buttons: ['Cancel', 'Close Anyway'],
      defaultId: 0,
      cancelId: 0,
      title: 'Processing Active',
      message: `${activeCount} background job${activeCount > 1 ? 's are' : ' is'} still in progress.`,
      detail: 'Closing now will cancel the analysis. The recording will be auto-resumed next time you open RunLog.',
    })
    return response === 1 // "Close Anyway"
  }
  return true // nothing processing, safe to quit
}

function sendToRenderer(channel, data) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(channel, data)
  }
}

function escapeHtml(value) {
  return String(value)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;')
}

function showFatalRendererError(code, message, detail = '') {
  console.error(`[renderer] ${code}: ${message}${detail ? ` (${detail})` : ''}`)
  if (!mainWindow || mainWindow.isDestroyed()) return
  if (fatalRendererErrorShown || app.isQuitting) return
  fatalRendererErrorShown = true

  const safeCode = escapeHtml(code)
  const safeMessage = escapeHtml(message)
  const safeDetail = escapeHtml(detail)
  void mainWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(`
    <!DOCTYPE html>
    <html><head><meta charset="utf-8"><style>
      body { margin: 0; background: #050508; color: #ff5555; font-family: Consolas, monospace;
             display: flex; align-items: center; justify-content: center; height: 100vh; }
      main { max-width: 640px; padding: 32px; border: 1px solid #ff555544; background: #0a0a0f; }
      h1 { margin: 0 0 14px; font-size: 20px; letter-spacing: .18em; }
      .code { color: #c8ff00; font-size: 11px; letter-spacing: .12em; }
      p { color: #999; font-size: 12px; line-height: 1.7; overflow-wrap: anywhere; }
    </style></head><body><main>
      <h1>RUNLOG.EXE</h1>
      <p class="code">// ${safeCode}</p>
      <p>${safeMessage}</p>
      ${safeDetail ? `<p>${safeDetail}</p>` : ''}
      <p>Rebuild with <strong>npm run dist</strong>. The package verifier now rejects releases without the renderer bundle.</p>
    </main></body></html>
  `)}`).catch(error => console.error('[renderer] Could not display startup error:', error.message))
}

async function loadRenderer() {
  const indexPath = path.join(__dirname, '../dist/index.html')
  if (!fs.existsSync(indexPath)) {
    showFatalRendererError('RENDERER.BUNDLE.MISSING', 'The packaged UI entry point was not found.', indexPath)
    return false
  }

  try {
    await mainWindow.loadFile(indexPath)
    // Poll from the main process rather than waiting on requestAnimationFrame.
    // Chromium can suspend animation frames while Marathon occludes the window;
    // that is desirable for gameplay performance, but must never block startup.
    let probe = null
    for (let attempt = 0; attempt < 30; attempt += 1) {
      probe = await mainWindow.webContents.executeJavaScript(`
        (() => {
          const root = document.getElementById('root')
          return {
            rootChildren: root ? root.childElementCount : 0,
            bodyText: document.body.innerText.slice(0, 120),
          }
        })()
      `)
      if (probe?.rootChildren > 0) break
      await new Promise((resolve) => setTimeout(resolve, 100))
    }
    if (!probe || probe.rootChildren < 1) {
      throw new Error(`React root did not render (${probe?.bodyText || 'no body text'})`)
    }
    console.log(`[renderer] Ready: ${probe.rootChildren} root child, "${probe.bodyText.replace(/\s+/g, ' ')}"`)
    return true
  } catch (error) {
    if (app.isQuitting || !mainWindow || mainWindow.isDestroyed()) return false
    showFatalRendererError('RENDERER.LOAD.FAILED', error.message, indexPath)
    return false
  }
}

// ── Window ──────────────────────────────────────────────────────────

function createWindow() {
  const saved = loadWindowState()
  mainWindow = new BrowserWindow({
    show: !isHiddenTest,
    focusable: !isHiddenTest,
    skipTaskbar: isHiddenTest,
    width: saved?.width || 1400,
    height: saved?.height || 900,
    x: saved?.x,
    y: saved?.y,
    minWidth: 900,
    minHeight: 600,
    backgroundColor: '#0a0a0f',
    frame: false,
    icon: path.join(__dirname, 'icon.ico'),
    webPreferences: {
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true,
      webSecurity: true,
      preload: path.join(__dirname, 'preload.js'),
      spellcheck: false,
      offscreen: isHiddenTest,
      backgroundThrottling: !isHiddenTest,
      // backgroundThrottling stays ON (default): detection runs in the Python
      // backend, not this renderer, and SSE/IPC events (which drive the HUD
      // overlay) are never throttled — only timers and painting are. Letting
      // Chromium throttle the hidden/occluded window keeps the animated UI
      // from burning CPU/GPU while Marathon is in the foreground.
    },
  })
  applyHiddenWindowBudget(mainWindow, isHiddenTest)
  restrictNavigation(mainWindow, url => isRendererUrl(url, rendererEntry, isDev))
  mainWindow.webContents.on('did-finish-load', () => {
    if (mainWindow && isRendererUrl(mainWindow.webContents.getURL(), rendererEntry, isDev)) {
      sendToRenderer('match-recording', lastAuthoritativeRecording)
    }
  })
  if (saved?.isMaximized && !isHiddenTest) mainWindow.maximize()

  // Overlay is created lazily — only when Marathon is first detected
  // (see recording manager status callback below)

  // Save position/size on move and resize
  mainWindow.on('resize', saveWindowState)
  mainWindow.on('move', saveWindowState)
  mainWindow.on('maximize', saveWindowState)
  mainWindow.on('unmaximize', saveWindowState)

  if (isDev) {
    void mainWindow.loadURL('http://localhost:5173')
      .catch(error => showFatalRendererError('RENDERER.LOAD.FAILED', error.message))
  }

  mainWindow.webContents.on('did-fail-load', (_event, errorCode, errorDescription, validatedURL, isMainFrame) => {
    // ERR_ABORTED is expected when the boot page is replaced by the app.
    if (isMainFrame && errorCode !== -3) {
      showFatalRendererError('RENDERER.NAVIGATION.FAILED', `${errorDescription} (${errorCode})`, validatedURL)
    }
  })
  // Prevent accidental desktop/privacy capture if the user alt-tabs while a
  // direct display recording is active.
  mainWindow.setContentProtection(true)
  mainWindow.webContents.on('render-process-gone', (_event, details) => {
    showFatalRendererError('RENDERER.PROCESS.GONE', details.reason, `exitCode=${details.exitCode}`)
  })
  mainWindow.webContents.on('console-message', (details) => {
    if (details.level === 'warning' || details.level === 'error') {
      console.error(sanitizeLogLine(`[renderer console] ${details.message} (${details.sourceId}:${details.lineNumber})`))
    }
  })
  mainWindow.on('unresponsive', () => {
    console.error('[renderer] Main window became unresponsive')
  })
  mainWindow.on('close', (e) => {
    if (!app.isQuitting) {
      e.preventDefault()
      mainWindow.hide()
    }
  })
}

// ── Tray ────────────────────────────────────────────────────────────

function createTray() {
  const icon = nativeImage.createFromPath(path.join(__dirname, 'icon.png'))

  tray = new Tray(icon)
  tray.setToolTip('runlog.exe')

  const contextMenu = Menu.buildFromTemplate([
    { label: 'Show runlog.exe', click: () => mainWindow.show() },
    { type: 'separator' },
    {
      label: 'Quit',
      click: async () => {
        const canQuit = await confirmQuitIfProcessing()
        if (!canQuit) return
        app.isQuitting = true
        if (backendManager) await backendManager.stop()
        app.quit()
      },
    },
  ])

  tray.setContextMenu(contextMenu)
  tray.on('double-click', () => mainWindow.show())
}

// ── Single instance lock ─────────────────────────────────────────────

const gotTheLock = app.requestSingleInstanceLock()
const quitForUpdate = process.argv?.includes('--quit-for-update') || false
if (!gotTheLock) {
  app.quit()
} else if (quitForUpdate) {
  app.whenReady().then(async () => {
    backendManager = new BackendManager((status, message) => console.log(`[backend-manager] ${status}: ${message}`))
    const stopped = await backendManager.stopExisting()
    app.exit(stopped ? 0 : 1)
  }).catch(error => { console.error(`[backend-manager] Update shutdown failed: ${error.message}`); app.exit(1) })
} else {
  app.on('second-instance', async (_event, commandLine) => {
    if (commandLine?.includes('--quit-for-update')) {
      const stopped = !backendManager || await backendManager.stop(true, true)
      if (!stopped) return
      app.isQuitting = true
      app.quit()
      return
    }
    if (isHiddenTest) return
    if (mainWindow) {
      mainWindow.show()
      if (mainWindow.isMinimized()) mainWindow.restore()
      mainWindow.focus()
    }
  })
}

// ── App lifecycle ───────────────────────────────────────────────────

if (gotTheLock && !quitForUpdate) app.whenReady().then(async () => {
  createWindow()
  if (!isHiddenTest) createTray()

  // Hold the suspension blocker only while there's real work (recording or
  // processing). The HUD's status sample also drives the suspension blocker.
  // Main-process reconciliation is independent of the hidden/occluded React
  // renderer. This prevents the HUD timer from freezing and guarantees REC is
  // cleared within two seconds after the backend finalizes a recording.
  // Hidden validation has no HUD or tray and needs neither polling loop.
  startDesktopStatusPolling(isHiddenTest, setInterval, reconcileOverlayFromBackend)

  // Auto-updater — uncomment when code signing + GitHub releases are configured
  // initAutoUpdater(mainWindow)

  // Start backend
  backendManager = new BackendManager((status, message) => {
    console.log(`[backend-manager] ${status}: ${message}`)
    sendToRenderer('backend-status', { status, message })
  })

  if (!isDev) {
    await mainWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(`
      <!DOCTYPE html>
      <html><head><style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body { background: #050508; color: #c8ff00; font-family: 'Consolas', 'Courier New', monospace;
               display: flex; align-items: center; justify-content: center; height: 100vh;
               flex-direction: column; -webkit-app-region: drag; overflow: hidden; position: relative; }

        /* Scanline overlay */
        body::before { content: ''; position: fixed; inset: 0; z-index: 10; pointer-events: none;
          background: repeating-linear-gradient(0deg, transparent, transparent 2px, rgba(0,0,0,0.08) 2px, rgba(0,0,0,0.08) 4px); }

        /* Animated grid background */
        body::after { content: ''; position: fixed; inset: -50%; z-index: 0; pointer-events: none; opacity: 0.04;
          background-image: linear-gradient(#c8ff00 1px, transparent 1px), linear-gradient(90deg, #c8ff00 1px, transparent 1px);
          background-size: 40px 40px; animation: gridDrift 20s linear infinite; }
        @keyframes gridDrift { 0% { transform: translate(0,0) rotate(0deg); } 100% { transform: translate(40px,40px) rotate(0.5deg); } }

        .content { position: relative; z-index: 5; display: flex; flex-direction: column; align-items: center; }

        /* Glitch title */
        .title { font-size: 32px; font-weight: 900; letter-spacing: 0.3em; margin: 0; position: relative;
          text-shadow: 0 0 20px rgba(200,255,0,0.4), 0 0 60px rgba(200,255,0,0.15), 0 0 100px rgba(200,255,0,0.05);
          animation: glitch 4s infinite; }
        @keyframes glitch {
          0%, 94%, 100% { transform: translate(0); filter: none; }
          95% { transform: translate(-2px, 1px); filter: hue-rotate(90deg); }
          96% { transform: translate(2px, -1px); filter: hue-rotate(-90deg); }
          97% { transform: translate(0); filter: none; }
        }

        .sub { color: #c8ff0035; font-size: 9px; letter-spacing: 0.4em; margin-top: 4px; }

        /* Corner brackets */
        .corner { position: fixed; width: 30px; height: 30px; border-color: #c8ff0015; border-style: solid; z-index: 5; }
        .tl { top: 1rem; left: 1rem; border-width: 1px 0 0 1px; }
        .tr { top: 1rem; right: 1rem; border-width: 1px 1px 0 0; }
        .bl { bottom: 1rem; left: 1rem; border-width: 0 0 1px 1px; }
        .br { bottom: 1rem; right: 1rem; border-width: 0 1px 1px 0; }

        /* Hex decoration */
        .hex { position: fixed; font-size: 8px; color: #111; letter-spacing: 0.1em; z-index: 1; }
        .hex-tl { top: 24px; left: 56px; }
        .hex-br { bottom: 24px; right: 56px; }

        /* Animated scan line */
        .line-wrap { width: 240px; height: 1px; margin-top: 28px; position: relative; background: #c8ff0008; overflow: hidden; }
        .line-scan { position: absolute; top: 0; left: -50%; width: 50%; height: 100%;
          background: linear-gradient(90deg, transparent, #c8ff00, transparent);
          animation: scan 1.8s ease-in-out infinite; }
        @keyframes scan { 0% { left: -50%; } 100% { left: 100%; } }

        /* Vertical scan bar */
        .vscan { position: fixed; top: 0; left: 0; width: 100%; height: 2px; z-index: 8; pointer-events: none;
          background: linear-gradient(180deg, rgba(200,255,0,0.06), transparent);
          box-shadow: 0 0 20px rgba(200,255,0,0.03);
          animation: vscan 3s linear infinite; }
        @keyframes vscan { 0% { top: -2px; } 100% { top: 100%; } }

        /* Boot log */
        .boot { margin-top: 24px; text-align: left; width: 320px; }
        .boot-line { color: #282828; font-size: 10px; letter-spacing: 0.1em; line-height: 2;
          opacity: 0; animation: fadeSlide 0.4s forwards; }
        .boot-line .ok { color: #c8ff0050; }
        .boot-line.active { color: #c8ff0080; }
        .boot-line:nth-child(1) { animation-delay: 0.1s; }
        .boot-line:nth-child(2) { animation-delay: 0.4s; }
        .boot-line:nth-child(3) { animation-delay: 0.8s; }
        .boot-line:nth-child(4) { animation-delay: 1.2s; }
        .boot-line:nth-child(5) { animation-delay: 1.6s; }
        .boot-line:nth-child(6) { animation-delay: 2.0s; }
        @keyframes fadeSlide { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }

        .blink { animation: blink 0.7s step-end infinite; }
        @keyframes blink { 50% { opacity: 0; } }

        .ver { color: #151515; font-size: 8px; letter-spacing: 0.3em; position: fixed; bottom: 16px; }
      </style></head><body>
        <div class="corner tl"></div><div class="corner tr"></div>
        <div class="corner bl"></div><div class="corner br"></div>
        <div class="hex hex-tl">0x4D415241</div>
        <div class="hex hex-br">0x54484F4E</div>
        <div class="vscan"></div>

        <div class="content">
          <p class="title">RUNLOG.EXE</p>
          <p class="sub">MARATHON // EXTRACTION TRACKER</p>

          <div class="line-wrap"><div class="line-scan"></div></div>

          <div class="boot" id="boot"></div>
          <script>
            const lines = [
              { text: 'SYS.INIT', delay: 100, okDelay: 300 },
              { text: 'LOADING MODULES', delay: 500, okDelay: 400 },
              { text: 'SPAWNING BACKEND PROCESS', delay: 1000, okDelay: 600 },
              { text: 'CONNECTING TO FASTAPI', delay: 1700, okDelay: 500 },
              { text: 'INITIALIZING CAPTURE ENGINE', delay: 2300, okDelay: 700 },
            ];
            const boot = document.getElementById('boot');
            lines.forEach((l) => {
              const p = document.createElement('p');
              p.className = 'boot-line';
              p.style.animationDelay = l.delay + 'ms';
              p.innerHTML = '> ' + l.text;
              boot.appendChild(p);
              setTimeout(() => {
                p.innerHTML = '> ' + l.text + ' <span class="ok">[OK]</span>';
              }, l.delay + l.okDelay);
            });
            const standby = document.createElement('p');
            standby.className = 'boot-line active';
            standby.style.animationDelay = '3100ms';
            standby.innerHTML = '> STANDING BY<span class="blink">_</span>';
            boot.appendChild(standby);
          </script>
        </div>
        <p class="ver">v1.0.0 // LOCAL FIRST // NO TELEMETRY</p>
      </body></html>
    `)}`)

    const started = await backendManager.start()
    if (started) {
      await loadRenderer()
    } else {
      await mainWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(`
        <!DOCTYPE html>
        <html><head><style>
          body { margin: 0; background: #050508; color: #ff4444; font-family: 'Consolas', 'Courier New', monospace;
                 display: flex; align-items: center; justify-content: center; height: 100vh;
                 flex-direction: column; -webkit-app-region: drag; }
          .title { font-size: 22px; font-weight: 900; letter-spacing: 0.25em; margin: 0; }
          .err { color: #ff4444; font-size: 11px; letter-spacing: 0.15em; margin-top: 16px; }
          p { color: #555; font-size: 11px; max-width: 400px; text-align: center; line-height: 1.8; letter-spacing: 0.05em; margin-top: 8px; }
        </style></head><body>
          <p class="title">RUNLOG.EXE</p>
          <p class="err">// BACKEND.ERROR</p>
          <p>Could not start the Python backend.<br>Run install.bat to prepare the private application runtime.</p>
        </body></html>
      `)}`)
    }
  }

  console.log('=== runlog.exe ===')
  console.log('  Background capture engine active')
  console.log('  Recording starts when deployment screen is detected')
}).catch(error => showFatalRendererError('STARTUP.FAILED', error.message))

app.on('will-quit', () => {
  // Explicit quit/relaunch paths await graceful finalization before reaching
  // here. This is only the crash/OS-shutdown fallback.
  if (backendManager) backendManager.stop(false)
})

app.on('window-all-closed', () => {})

app.on('activate', () => {
  if (!gotTheLock || quitForUpdate || isHiddenTest) return
  if (BrowserWindow.getAllWindows().length === 0) createWindow()
  else mainWindow.show()
})

// ── IPC ─────────────────────────────────────────────────────────────

function restrictNavigation(window, allowed) {
  window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
  window.webContents.on('will-navigate', (event, url) => {
    if (!allowed(url)) event.preventDefault()
  })
  window.webContents.on('will-redirect', (event, url) => {
    if (!allowed(url)) event.preventDefault()
  })
  window.webContents.on('will-attach-webview', event => event.preventDefault())
}

function onMainMessage(channel, handler) {
  ipcMain.on(channel, (event, ...args) => {
    if (!isTrustedMainFrame(event, mainWindow, rendererEntry, isDev)) {
      if (channel === 'get-api-base-url' || channel === 'get-api-token') event.returnValue = null
      return
    }
    try {
      const result = handler(event, ...args)
      if (result && typeof result.catch === 'function') {
        result.catch(error => console.error(`[ipc] ${channel}: ${error.message}`))
      }
    } catch (error) {
      console.error(`[ipc] ${channel}: ${error.message}`)
    }
  })
}

function handleMainMessage(channel, handler) {
  ipcMain.handle(channel, (event, ...args) => {
    if (!isTrustedMainFrame(event, mainWindow, rendererEntry, isDev)) throw new Error('Untrusted renderer request')
    return handler(event, ...args)
  })
}

onMainMessage('window-minimize', () => mainWindow?.minimize())
onMainMessage('window-maximize', () => {
  if (mainWindow?.isMaximized()) mainWindow.unmaximize()
  else mainWindow?.maximize()
})
onMainMessage('window-close', async () => {
  const activeCount = await checkProcessingActive()
  if (activeCount > 0 && mainWindow && !mainWindow.isDestroyed()) {
    const { response } = await dialog.showMessageBox(mainWindow, {
      type: 'question',
      buttons: ['Minimize to Tray', 'Close Anyway'],
      defaultId: 0,
      cancelId: 0,
      title: 'Processing Active',
      message: `${activeCount} video${activeCount > 1 ? 's are' : ' is'} still being processed.`,
      detail: 'Minimizing to tray will keep processing running in the background.',
    })
    if (response === 0) {
      mainWindow.hide()
    } else {
      app.isQuitting = true
      if (backendManager) await backendManager.stop()
      app.quit()
    }
  } else {
    mainWindow?.hide()
  }
})
onMainMessage('get-api-base-url', (event) => {
  event.returnValue = isDev ? '' : `http://127.0.0.1:${API_PORT}`
})
onMainMessage('get-api-token', (event) => {
  event.returnValue = backendManager?.apiToken || ''
})
onMainMessage('overlay-toggle', (_event, enabled) => {
  if (typeof enabled !== 'boolean') return
  const settings = loadOverlaySettings()
  settings.enabled = enabled
  saveOverlaySettings(settings)
  if (enabled) {
    createOverlay()
    updateOverlay('active', 'WATCHING')
  } else if (overlayWindow) {
    overlayWindow.close()
    overlayWindow = null
  }
})
onMainMessage('overlay-preview', () => {
  if (overlayWindow) {
    overlayPreviewUntil = 0
    overlayWindow.close()
    overlayWindow = null
  } else {
    overlayPreviewUntil = Date.now() + 5000
    createOverlay()
    updateOverlay('active', 'PREVIEW')
  }
})
onMainMessage('overlay-set-corner', (_event, corner) => {
  if (!['top-left', 'top-center', 'top-right', 'bottom-left', 'bottom-center', 'bottom-right'].includes(corner)) return
  const settings = loadOverlaySettings()
  settings.corner = corner
  delete settings.customX
  delete settings.customY
  saveOverlaySettings(settings)
  if (overlayWindow) {
    const pos = getOverlayPosition(corner)
    const dims = getOverlayDims()
    overlayWindow.setBounds({ x: pos.x, y: pos.y, width: OVERLAY_WIN_WIDTH, height: dims.height + 28 })
    setOverlayAlign(corner)
  }
})
onMainMessage('overlay-nudge', (_event, direction) => {
  if (!['up', 'down', 'left', 'right'].includes(direction)) return
  if (!overlayWindow) return
  const { screen } = require('electron')
  const display = screen.getPrimaryDisplay()
  const wa = display.workArea
  const bounds = overlayWindow.getBounds()
  const step = 10
  let { x, y } = bounds
  if (direction === 'up') y = Math.max(wa.y, y - step)
  if (direction === 'down') y = Math.min(wa.y + wa.height - bounds.height, y + step)
  if (direction === 'left') x = Math.max(wa.x, x - step)
  if (direction === 'right') x = Math.min(wa.x + wa.width - bounds.width, x + step)
  overlayWindow.setBounds({ x, y, width: bounds.width, height: bounds.height })
  // Auto-align based on position
  const xPct = (x - wa.x) / Math.max(1, wa.width - bounds.width) * 100
  const yPct = (y - wa.y) / Math.max(1, wa.height - bounds.height) * 100
  const autoCorner = (yPct < 50 ? 'top' : 'bottom') + '-' + (xPct > 66 ? 'right' : xPct > 33 ? 'center' : 'left')
  setOverlayAlign(autoCorner)
  // Save custom position
  const settings = loadOverlaySettings()
  settings.customX = Math.max(0, Math.min(100, xPct))
  settings.customY = Math.max(0, Math.min(100, yPct))
  settings.corner = 'custom'
  saveOverlaySettings(settings)
})
handleMainMessage('overlay-get-settings', () => loadOverlaySettings())

onMainMessage('overlay-set-opacity', (_event, opacity) => {
  if (typeof opacity !== 'number' || !Number.isFinite(opacity) || opacity < 0 || opacity > 100) return
  const settings = loadOverlaySettings()
  settings.opacity = opacity
  saveOverlaySettings(settings)
  if (overlayWindow) {
    overlayWindow.setOpacity(opacity / 100)
  }
})

onMainMessage('overlay-set-size', (_event, size) => {
  if (!Object.prototype.hasOwnProperty.call(OVERLAY_SIZES, size)) return
  const settings = loadOverlaySettings()
  settings.size = size
  saveOverlaySettings(settings)
  if (overlayWindow) {
    const dims = OVERLAY_SIZES[size] || OVERLAY_SIZES.medium
    const position = getOverlayPosition(settings.corner)
    const oh = dims.height + 28
    overlayWindow.setMinimumSize(100, oh)
    overlayWindow.setMaximumSize(600, oh)
    overlayWindow.setBounds({ x: position.x, y: position.y, width: OVERLAY_WIN_WIDTH, height: oh })
    overlayWindow.webContents.send('overlay-resize', dims.fontSize, dims.height)
  }
})

onMainMessage('overlay-set-close-when-done', (_event, enabled) => {
  if (typeof enabled !== 'boolean') return
  const settings = loadOverlaySettings()
  settings.closeWhenDone = Boolean(enabled)
  saveOverlaySettings(settings)
})

onMainMessage('overlay-set-auto-hide-main', (_event, enabled) => {
  if (typeof enabled !== 'boolean') return
  const settings = loadOverlaySettings()
  settings.autoHideMain = Boolean(enabled)
  saveOverlaySettings(settings)
})

let _overlayPosTimeout = null
onMainMessage('overlay-set-position', (_event, xPercent, yPercent) => {
  if (!Number.isFinite(xPercent) || !Number.isFinite(yPercent)) return
  xPercent = Math.max(0, Math.min(100, xPercent))
  yPercent = Math.max(0, Math.min(100, yPercent))
  // Move overlay window if it exists
  if (overlayWindow) {
    const { screen } = require('electron')
    const display = screen.getPrimaryDisplay()
    const wa = display.workArea
    const dims = getOverlayDims()
    const w = OVERLAY_WIN_WIDTH
    const h = dims.height + 28
    const x = wa.x + Math.max(0, Math.min(wa.width - w, Math.round(xPercent / 100 * (wa.width - w))))
    const y = wa.y + Math.max(0, Math.min(wa.height - h, Math.round(yPercent / 100 * (wa.height - h))))
    overlayWindow.setBounds({ x, y, width: w, height: h })
    // Auto-align content based on position
    const autoCorner = (yPercent < 50 ? 'top' : 'bottom') + '-' + (xPercent > 66 ? 'right' : xPercent > 33 ? 'center' : 'left')
    setOverlayAlign(autoCorner)
  }
  // Always save position — even if overlay isn't active
  if (_overlayPosTimeout) clearTimeout(_overlayPosTimeout)
  _overlayPosTimeout = setTimeout(() => {
    const settings = loadOverlaySettings()
    settings.customX = xPercent
    settings.customY = yPercent
    settings.corner = 'custom'
    saveOverlaySettings(settings)
  }, 500)
})

onMainMessage('open-file', async (_event, filePath) => {
  if (isHiddenTest) return
  const { shell } = require('electron')
  const current = loadDesktopSettings()
  const storageRoots = [
    path.join(app.getPath('userData'), 'marathon', 'data'),
    initialDesktopSettings.storage_path,
    current.storage_path,
  ].filter(root => typeof root === 'string' && path.isAbsolute(root))
  const mediaRoots = storageRoots.flatMap(root => ['clips', 'recordings', 'media_uploads'].map(folder => path.join(root, folder)))
  const owned = await ownedMediaPath(filePath, mediaRoots)
  if (!owned) return
  const error = await shell.openPath(owned)
  if (error) console.error(`[shell] ${error}`)
})

onMainMessage('open-url', (_event, url) => {
  if (isHiddenTest) return
  const { shell } = require('electron')
  const allowed = externalUrl(url)
  if (allowed) return shell.openExternal(allowed)
})

onMainMessage('app-relaunch', async () => {
  // Restart the app — used by SYS.CONFIG when a setting requires a process bounce
  // (P1/P2 worker counts and storage_path are set at engine startup).
  const canQuit = await confirmQuitIfProcessing()
  if (!canQuit) return
  app.isQuitting = true
  if (backendManager) await backendManager.stop()
  app.relaunch()
  app.quit()
})
