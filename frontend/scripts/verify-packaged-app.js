const fs = require('fs')
const path = require('path')
const asar = require('@electron/asar')
const crypto = require('crypto')
const { spawnSync } = require('child_process')
const { hiddenTestEnvironment } = require('./hidden-test-environment')

const releaseArgument = process.argv.indexOf('--release-dir')
const releaseDir = releaseArgument >= 0
  ? path.resolve(process.argv[releaseArgument + 1] || '')
  : path.resolve(__dirname, '..', '..', 'release', 'win-unpacked')
const executablePath = path.join(releaseDir, 'runlog.exe')
const asarPath = path.join(releaseDir, 'resources', 'app.asar')
const recorderPath = path.join(releaseDir, 'resources', 'backend', 'runlog-recorder.exe')

function fail(message) {
  console.error(`[verify-package] ${message}`)
  process.exit(1)
}

const pythonPath = path.join(releaseDir, 'resources', 'python', 'python.exe')
const runtimeManifest = path.join(releaseDir, 'resources', 'python', 'runlog-runtime.json')
const toolsDir = path.join(releaseDir, 'resources', 'media-tools')
const runtimeVerifier = path.join(releaseDir, 'resources', 'python', 'verify-runlog-runtime.py')
for (const requiredFile of [executablePath, asarPath, recorderPath, pythonPath, runtimeManifest, runtimeVerifier, path.join(toolsDir, 'ffmpeg.exe'), path.join(toolsDir, 'ffprobe.exe')]) {
  if (!fs.existsSync(requiredFile)) {
    fail(`Missing packaged file: ${requiredFile}`)
  }
}

function sha256(file) { return crypto.createHash('sha256').update(fs.readFileSync(file)).digest('hex') }
const mediaTools = JSON.parse(fs.readFileSync(path.join(__dirname, '../runtime/media-tools.json'), 'utf8'))
for (const [filename, hash] of Object.entries(mediaTools.files)) {
  if (sha256(path.join(toolsDir, filename)) !== hash) fail(`Corrupt or outdated media tool: ${filename}`)
}
const requirements = path.join(releaseDir, 'resources', 'backend', 'requirements.txt')
const manifest = JSON.parse(fs.readFileSync(runtimeManifest, 'utf8').replace(/^\uFEFF/, ''))
const startupFile = path.join(releaseDir, 'resources', 'python', 'Lib', 'site-packages', 'sitecustomize.py')
const startupSource = path.join(__dirname, '../runtime/sitecustomize.py')
if (manifest.runtime_revision < 3 || !fs.existsSync(startupFile)
  || manifest.startup_sha256?.toLowerCase() !== sha256(startupSource)
  || sha256(startupFile) !== sha256(startupSource)) {
  fail('The private runtime is missing the current long-path startup customization')
}
const lockHash = sha256(path.join(__dirname, '../runtime/requirements-win-py313.lock'))
if (manifest.lock_sha256.toLowerCase() !== lockHash || manifest.requirements_sha256.toLowerCase() !== sha256(requirements)) {
  fail('The packaged Python runtime does not match the pinned lockfile and current backend requirements')
}
const ocrRoot = path.join(releaseDir, 'resources', 'ocr-models')
const models = JSON.parse(fs.readFileSync(path.join(__dirname, '../runtime/ocr-models.json'), 'utf8'))
for (const model of models.models) {
  const file = path.join(ocrRoot, 'model', model.filename)
  if (!fs.existsSync(file) || sha256(file) !== model.sha256) fail(`Missing or corrupt offline OCR model: ${model.filename}`)
}
const runtimeCheck = spawnSync(pythonPath, ['-s', runtimeVerifier, '--requirements', requirements, '--full', '--offline-ocr'], {
  encoding: 'utf8', timeout: 120000, windowsHide: true,
  env: { ...hiddenTestEnvironment(process.env), PYTHONNOUSERSITE: '1', PYTHONDONTWRITEBYTECODE: '1', PYTHONPATH: '', PYTHONHOME: '', EASYOCR_MODULE_PATH: ocrRoot },
})
if (runtimeCheck.status !== 0) fail(`The packaged private runtime failed validation: ${runtimeCheck.stderr || runtimeCheck.error || runtimeCheck.stdout}`)

for (const relativePath of ['app/profiles/marathon.json', 'app/game_profiles.py', 'app/run_evidence.py', 'app/runtime_output.py', 'app/runtime_credentials.py']) {
  if (!fs.existsSync(path.join(releaseDir, 'resources', 'backend', relativePath))) {
    fail(`Missing packaged backend file: ${relativePath}`)
  }
}

const entries = new Set(
  asar.listPackage(asarPath).map((entry) => entry.replaceAll('\\', '/').replace(/^\/+/, '')),
)

for (const requiredEntry of ['electron/main.js', 'electron/preload.js', 'electron/bridge-security.js', 'electron/hidden-test-budget.js', 'dist/index.html']) {
  if (!entries.has(requiredEntry)) {
    fail(`app.asar is missing ${requiredEntry}`)
  }
}

const indexHtml = asar.extractFile(asarPath, 'dist/index.html').toString('utf8')
const assetRefs = [...indexHtml.matchAll(/(?:src|href)="\.\/([^"]+)"/g)].map((match) => match[1])

if (assetRefs.length === 0) {
  fail('packaged dist/index.html contains no renderer assets')
}

for (const assetRef of assetRefs) {
  if (!entries.has(`dist/${assetRef}`)) {
    fail(`app.asar is missing renderer asset dist/${assetRef}`)
  }
}

console.log(`[verify-package] OK: executable, locked private Python/FFmpeg, offline OCR, recorder, renderer, and ${assetRefs.length} entry asset(s)`)
