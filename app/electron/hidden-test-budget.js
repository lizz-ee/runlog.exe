/** Apply desktop settings before app.ready; test rendering stays off the GPU. */
function hiddenTestEnvironment(environment) {
  return {
    ...environment,
    OMP_NUM_THREADS: '1',
    OMP_THREAD_LIMIT: '1',
    MKL_NUM_THREADS: '1',
    OPENBLAS_NUM_THREADS: '1',
    OPENCV_FOR_THREADS_NUM: '1',
    RAYON_NUM_THREADS: '1',
    UV_THREADPOOL_SIZE: '1',
  }
}

function applyHiddenProcessBudget(environment, hiddenTest) {
  if (hiddenTest) Object.assign(environment, hiddenTestEnvironment(environment))
}

function applyAppRenderingSettings(app, settings, hiddenTest) {
  if (hiddenTest || settings.hardware_acceleration === false) {
    app.disableHardwareAcceleration()
  }
}

/** Offscreen validation needs only a few frames per second. */
function applyHiddenWindowBudget(window, hiddenTest) {
  if (hiddenTest) window.webContents.setFrameRate(5)
}

function startDesktopStatusPolling(hiddenTest, schedule, refreshPower, reconcileOverlay) {
  if (hiddenTest) return
  schedule(refreshPower, 30000)
  refreshPower()
  schedule(reconcileOverlay, 2000)
  reconcileOverlay()
}

module.exports = { hiddenTestEnvironment, applyHiddenProcessBudget, applyAppRenderingSettings, applyHiddenWindowBudget, startDesktopStatusPolling }
