const { contextBridge, ipcRenderer } = require('electron')

// A player may mount or remount after a recording transition.
let matchRecording = false
const matchListeners = new Set()
ipcRenderer.on('match-recording', (_event, recording) => {
  if (typeof recording !== 'boolean') return
  matchRecording = recording
  for (const callback of matchListeners) callback(recording)
})

function subscribe(channel, callback) {
  if (typeof callback !== 'function') throw new TypeError('A listener callback is required')
  const listener = (_event, data) => callback(data)
  ipcRenderer.on(channel, listener)
  return () => ipcRenderer.removeListener(channel, listener)
}

contextBridge.exposeInMainWorld('runlog', {
  // Listen for auto-captured screenshots from hotkeys
  onScreenshotParsed: callback => subscribe('screenshot-parsed', callback),

  // Listen for auto-capture events
  onAutoCaptureEvent: callback => subscribe('auto-capture-event', callback),
  onMatchRecording: callback => {
    if (typeof callback !== 'function') throw new TypeError('A listener callback is required')
    matchListeners.add(callback)
    callback(matchRecording)
    return () => { matchListeners.delete(callback) }
  },

  // Get API base URL (empty in dev for Vite proxy, http://127.0.0.1:8000 in production)
  // sendSync is acceptable here — called once at startup, value is needed synchronously
  getApiBaseUrl: () => ipcRenderer.sendSync('get-api-base-url'),
  getApiToken: () => ipcRenderer.sendSync('get-api-token'),

  // Window controls
  windowMinimize: () => ipcRenderer.send('window-minimize'),
  windowMaximize: () => ipcRenderer.send('window-maximize'),
  windowClose: () => ipcRenderer.send('window-close'),

  // Overlay
  toggleOverlay: (enabled) => ipcRenderer.send('overlay-toggle', enabled),
  setOverlayCorner: (corner) => ipcRenderer.send('overlay-set-corner', corner),
  nudgeOverlay: (direction) => ipcRenderer.send('overlay-nudge', direction),
  getOverlaySettings: () => ipcRenderer.invoke('overlay-get-settings'),
  setOverlayOpacity: (opacity) => ipcRenderer.send('overlay-set-opacity', opacity),
  setOverlaySize: (size) => ipcRenderer.send('overlay-set-size', size),
  setOverlayCloseWhenDone: (enabled) => ipcRenderer.send('overlay-set-close-when-done', enabled),
  setOverlayAutoHideMain: (enabled) => ipcRenderer.send('overlay-set-auto-hide-main', enabled),
  setOverlayPosition: (xPct, yPct) => ipcRenderer.send('overlay-set-position', xPct, yPct),
  previewOverlay: () => ipcRenderer.send('overlay-preview'),

  // Open a file in system default application
  openFile: (filePath) => ipcRenderer.send('open-file', filePath),

  // Open a URL in the default browser
  openUrl: (url) => ipcRenderer.send('open-url', url),

  // Restart the app (used by Settings when a restart-required toggle is changed)
  relaunchApp: () => ipcRenderer.send('app-relaunch'),
})
