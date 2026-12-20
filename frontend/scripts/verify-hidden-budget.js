const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { applyHiddenProcessBudget, applyAppRenderingSettings, applyHiddenWindowBudget, startDesktopStatusPolling } = require('../electron/hidden-test-budget')
const { hiddenTestEnvironment } = require('./hidden-test-environment')

for (const [hidden, preference, expectedCalls] of [
  [false, undefined, 0], [false, true, 0], [false, false, 1],
  [true, undefined, 1], [true, true, 1], [true, false, 1],
]) {
  let calls = 0
  applyAppRenderingSettings({ disableHardwareAcceleration() { calls += 1 } }, { hardware_acceleration: preference }, hidden)
  assert.equal(calls, expectedCalls)
}
const frameRates = []
const window = { webContents: { setFrameRate(value) { frameRates.push(value) } } }
applyHiddenWindowBudget(window, false)
assert.deepEqual(frameRates, [])
applyHiddenWindowBudget(window, true)
assert.deepEqual(frameRates, [5])

const original = { PATH: 'preserved', OMP_NUM_THREADS: '16', CUSTOM_VALUE: 'untouched' }
const child = hiddenTestEnvironment(original)
for (const variable of ['OMP_NUM_THREADS', 'OMP_THREAD_LIMIT', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'OPENCV_FOR_THREADS_NUM', 'RAYON_NUM_THREADS', 'UV_THREADPOOL_SIZE']) {
  assert.equal(child[variable], '1')
}
assert.deepEqual(original, { PATH: 'preserved', OMP_NUM_THREADS: '16', CUSTOM_VALUE: 'untouched' })
assert.equal(child.PATH, original.PATH)
assert.equal(child.CUSTOM_VALUE, original.CUSTOM_VALUE)
const normalEnvironment = { OMP_NUM_THREADS: '16' }
applyHiddenProcessBudget(normalEnvironment, false)
assert.deepEqual(normalEnvironment, { OMP_NUM_THREADS: '16' })
applyHiddenProcessBudget(normalEnvironment, true)
assert.equal(normalEnvironment.OMP_NUM_THREADS, '1')

const timers = []
let overlayPolls = 0
let scheduledTick
const schedule = (callback, interval) => { scheduledTick = callback; timers.push(interval) }
const overlay = () => { overlayPolls += 1; return new Promise(() => {}) }
startDesktopStatusPolling(true, schedule, overlay)
assert.deepEqual(timers, [])
assert.equal(overlayPolls, 0)
startDesktopStatusPolling(false, schedule, overlay)
assert.deepEqual(timers, [2000])
scheduledTick() // No second status request while the first is outstanding.
assert.equal(overlayPolls, 1)

const mainSource = fs.readFileSync(path.join(__dirname, '../electron/main.js'), 'utf8')
for (const call of ['applyAppRenderingSettings(app, initialDesktopSettings, isHiddenTest)', 'applyHiddenProcessBudget(process.env, isHiddenTest)']) {
  const position = mainSource.indexOf(call)
  assert.ok(position >= 0 && position < mainSource.indexOf('app.whenReady()'))
}
assert.match(mainSource, /applyHiddenWindowBudget\(mainWindow, isHiddenTest\)/)
console.log('[verify-hidden-budget] OK: hidden software rendering/5 FPS, bounded child threads, and unchanged production preferences')
