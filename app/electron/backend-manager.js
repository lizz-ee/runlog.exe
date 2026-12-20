/**
 * Backend Manager — Spawns and manages the Python FastAPI backend.
 *
 * Handles:
 * - Finding Python on the system
 * - Spawning the backend process
 * - Health check polling until ready
 * - Clean shutdown (Windows process tree kill)
 * - User data directory management
 */

const { spawn, execFileSync } = require('child_process')
const path = require('path')
const fs = require('fs')
const http = require('http')
const crypto = require('crypto')
const { app, safeStorage } = require('electron')

const isDev = !app.isPackaged

// Log to file for debugging packaged app issues — with rotation
const LOG_FILE = path.join(app.getPath('userData'), 'backend-manager.log')
const LOG_MAX_BYTES = 5 * 1024 * 1024 // 5MB max before rotation
const LOG_KEEP = 3 // keep 3 rotated files
const sensitiveTokens = new Set()

function _rotateLogIfNeeded() {
  try {
    if (!fs.existsSync(LOG_FILE)) return
    const stat = fs.statSync(LOG_FILE)
    if (stat.size < LOG_MAX_BYTES) return
    // Rotate: .log.2 -> .log.3, .log.1 -> .log.2, .log -> .log.1
    for (let i = LOG_KEEP - 1; i >= 1; i--) {
      const src = `${LOG_FILE}.${i}`
      const dst = `${LOG_FILE}.${i + 1}`
      if (fs.existsSync(src)) fs.renameSync(src, dst)
    }
    fs.renameSync(LOG_FILE, `${LOG_FILE}.1`)
    // Delete oldest if over limit
    const oldest = `${LOG_FILE}.${LOG_KEEP + 1}`
    if (fs.existsSync(oldest)) fs.unlinkSync(oldest)
  } catch {}
}
_rotateLogIfNeeded()

function _sanitizeLogLine(msg) {
  // Redact player gamertags from OCR output (pattern: word#1234)
  let sanitized = msg.replace(/\b\w+#\d{4,}\b/g, '[REDACTED]')
    .replace(/([?&]token=)[^\s&"']+/gi, '$1[REDACTED]')
    .replace(/(X-Runlog-Token["']?\s*[:=]\s*["']?)[A-Za-z0-9_-]+/gi, '$1[REDACTED]')
    .replace(/(RUNLOG_API_TOKEN["']?\s*[:=]\s*["']?)[A-Za-z0-9_-]+/gi, '$1[REDACTED]')
  for (const token of sensitiveTokens) sanitized = sanitized.split(token).join('[REDACTED]')
  return sanitized
}

function logToFile(msg) {
  const sanitized = _sanitizeLogLine(msg)
  const line = `[${new Date().toISOString()}] ${sanitized}\n`
  // Do not block Electron's main thread on every backend/OCR log chunk while
  // the game is running. Diagnostic logging is intentionally best-effort.
  fs.appendFile(LOG_FILE, line, () => {})
  console.log(sanitized)
}
// Port is configurable via settings.json "api_port" field, defaults to 8000
function _getApiPort() {
  try {
    const settingsPath = path.join(app.getPath('userData'), 'settings.json')
    if (fs.existsSync(settingsPath)) {
      const cfg = JSON.parse(fs.readFileSync(settingsPath, 'utf-8'))
      if (cfg.api_port && Number.isInteger(cfg.api_port) && cfg.api_port > 0 && cfg.api_port < 65536) {
        return cfg.api_port
      }
    }
  } catch {}
  return 8000
}
const API_PORT = _getApiPort()
const HEALTH_URL = `http://127.0.0.1:${API_PORT}/`
const HEALTH_TIMEOUT = 120000 // 120s max wait (slow systems, antivirus scanning)
const HEALTH_INTERVAL = 1000 // poll every 1s

class BackendManager {
  constructor(onStatus) {
    this.onStatus = onStatus || (() => {})
    this.process = null
    this.pythonPath = null
    this.backendPath = null
    this.userDataPath = null
    this._reusedBackend = false
    this.apiToken = isDev ? process.env.RUNLOG_API_TOKEN || '' : ''
    this._health = null
    this._spawnFailed = false
    this._ownedRecoveredProcess = null
    this._recordHash = null
  }

  /**
   * Start the Python backend. Returns a promise that resolves when healthy.
   */
  async start() {
    this._pidFile = path.join(app.getPath('userData'), 'backend.pid')

    // A responding RunLog backend must never be killed by another launch.
    const alreadyUp = await this._healthCheck()
    if (alreadyUp) {
      return this._reuseBackend('Backend already running')
    }

    if (isDev) {
      this.onStatus('error', 'Backend not running — start it manually with: cd backend && python run.py')
      return false
    }

    if (!this._cleanupStaleBackend()) {
      this.onStatus('error', 'A previous backend is still running or could not be verified. Capture has been left untouched; try again when it responds.')
      return false
    }

    // Find Python
    this.pythonPath = this._findPython()
    if (!this.pythonPath) {
      this.onStatus('error', 'A supported Python 3.12/3.13 runtime was not found. Run install.bat to prepare the private runtime.')
      return false
    }
    this.onStatus('starting', `Found Python: ${this.pythonPath}`)

    // Resolve paths
    this.backendPath = path.join(process.resourcesPath, 'backend')
    this.userDataPath = path.join(app.getPath('userData'), 'marathon', 'data')

    // Ensure user data directory exists
    fs.mkdirSync(this.userDataPath, { recursive: true })
    fs.mkdirSync(path.join(this.userDataPath, 'media_uploads'), { recursive: true })

    // Check if port is already in use
    const alreadyRunning = await this._healthCheck()
    if (alreadyRunning) {
      return this._reuseBackend('Backend already running on port ' + API_PORT)
    }

    // Spawn Python backend
    // The credential is unique to this owned launch. It never appears in a
    // command line, and the recovery record is protected by Windows DPAPI.
    this.apiToken = crypto.randomBytes(32).toString('base64url')
    sensitiveTokens.add(this.apiToken)
    const env = {
      ...process.env,
      DATABASE_URL: `sqlite:///${path.join(this.userDataPath, 'runlog.db').replace(/\\/g, '/')}`,
      MEDIA_UPLOAD_DIR: path.join(this.userDataPath, 'media_uploads'),
      RUNLOG_PORT: String(API_PORT),
      RUNLOG_API_TOKEN: this.apiToken,
      RUNLOG_BACKEND_LOG_FILE: path.join(app.getPath('userData'), 'backend-output.log'),
      PYTHONUNBUFFERED: '1',
      PYTHONUTF8: '1',
      PYTHONNOUSERSITE: '1',
      PYTHONDONTWRITEBYTECODE: '1',
      EASYOCR_MODULE_PATH: path.join(process.resourcesPath, 'ocr-models'),
      PATH: [path.join(process.resourcesPath, 'media-tools'), path.join(process.resourcesPath, 'python'), process.env.PATH || ''].join(path.delimiter),
    }
    delete env.PYTHONHOME
    if (process.env.RUNLOG_TEST_HIDDEN !== '1') delete env.PYTHONPATH

    logToFile(`[backend] isDev: ${isDev}`)
    logToFile(`[backend] app.isPackaged: ${app.isPackaged}`)
    logToFile(`[backend] resourcesPath: ${process.resourcesPath}`)
    logToFile(`[backend] Backend path: ${this.backendPath}`)
    logToFile(`[backend] User data path: ${this.userDataPath}`)
    logToFile(`[backend] Python: ${this.pythonPath}`)
    logToFile(`[backend] run.py exists: ${fs.existsSync(path.join(this.backendPath, 'run.py'))}`)

    this.onStatus('starting', 'Spawning backend process...')
    this._spawnFailed = false
    const scriptPath = path.resolve(this.backendPath, 'run.py')
    this.process = spawn(this.pythonPath, [scriptPath], {
      cwd: this.backendPath,
      env,
      // A verified healthy backend may outlive a renderer/main-process crash.
      // Its rotating sanitized log is owned by Python, never a parent pipe.
      stdio: ['ignore', 'ignore', 'ignore'],
      detached: true,
      windowsHide: true,
    })

    // Save PID for stale process cleanup on next launch
    try {
      const protectedToken = await this._protectToken(this.apiToken)
      const processIdentity = this._getProcessIdentity(this.process.pid, scriptPath)
      if (!processIdentity) throw new Error('Backend process identity could not be verified')
      this._writePidRecord({ pid: this.process.pid, scriptPath, port: API_PORT, processIdentity, ...protectedToken })
    } catch (error) {
      logToFile(`[backend] Recovery credential could not be saved: ${error.message}`)
    }

    this.process.unref()

    this.process.on('exit', (code) => {
      this._spawnFailed = true
      logToFile(`[backend] Process exited with code ${code}`)
      if (code !== 0 && code !== null) {
        this.onStatus('error', `Backend exited with code ${code}`)
      }
      this.process = null
    })

    this.process.on('error', (err) => {
      this._spawnFailed = true
      logToFile(`[backend] Process error: ${err.message}`)
      this.onStatus('error', `Failed to start backend: ${err.message}`)
      this.process = null
    })

    // Wait for health check
    this.onStatus('starting', 'Waiting for backend to be ready...')
    const healthy = await this._waitForHealth()
    if (healthy) {
      this.onStatus('ready', 'Backend is ready')
      return true
    } else {
      this.onStatus('error', 'Backend failed to start within timeout')
      void this.stop(false)
      return false
    }
  }

  /**
   * Stop the backend process and all children.
   */
  async stop(graceful = true, requireFinalization = false) {
    if (!this.process) {
      if (this._ownedRecoveredProcess) {
        const owner = this._ownedRecoveredProcess
        if (graceful) {
          const finalized = await this._requestCaptureStop()
          if (!finalized && requireFinalization) {
            this.onStatus('error', 'Capture could not be finalized; the existing backend and package have been preserved')
            return false
          }
          if (!finalized) logToFile('[backend] Explicit owned shutdown: capture drain failed/timed out; verifying the saved process before termination')
        }
        const details = this._processDetails(owner.pid)
        const current = this._identityFromDetails(details, owner.scriptPath)
        if (details && current !== owner.identity) {
          this.onStatus('error', 'The recovered backend process changed; it has been left running')
          return false
        }
        if (current) execFileSync('taskkill.exe', ['/PID', String(owner.pid), '/T', '/F'], { timeout: 5000, windowsHide: true })
        this._removeOwnPidRecord()
        this._ownedRecoveredProcess = null
        this._reusedBackend = false
        this.onStatus('stopped', 'Recovered owned backend stopped')
        return true
      }
      if (this._reusedBackend && graceful) {
        if (requireFinalization) {
          this.onStatus('error', 'The unmanaged backend must be closed by its owner before updating')
          return false
        }
        const stopped = await this._requestCaptureStop()
        this.onStatus(stopped ? 'stopped' : 'error', stopped
          ? 'Capture stopped; existing backend server remains available'
          : 'Could not stop capture in the existing backend')
      }
      this._reusedBackend = false
      return true
    }

    const ownedProcess = this.process
    const pid = ownedProcess.pid
    logToFile(`[backend] Stopping process tree (PID: ${pid})`)

    if (graceful) {
      const finalized = await this._requestCaptureStop()
      if (!finalized && requireFinalization) {
        this.onStatus('error', 'Capture could not be finalized; the existing backend and package have been preserved')
        return false
      }
      logToFile(
        finalized
          ? '[backend] Capture engine stopped and recordings finalized'
          : '[backend] Graceful capture stop timed out; using process-tree fallback',
      )
    }

    try {
      // Windows: kill entire process tree
      if (this.process !== ownedProcess || ownedProcess.exitCode !== null) {
        // A graceful stop may already have exited the child. Never reuse its
        // old PID to terminate a different process.
      } else if (process.platform === 'win32') {
        execFileSync('taskkill.exe', ['/PID', String(pid), '/T', '/F'], { timeout: 5000, windowsHide: true })
      } else {
        this.process.kill('SIGTERM')
      }
    } catch (err) {
      logToFile(`[backend] Kill error: ${err.message}`)
    }

    this.process = null
    this._reusedBackend = false
    this._removeOwnPidRecord()
    this.onStatus('stopped', 'Backend stopped')
    return true
  }

  _requestCaptureStop() {
    return this._requestCaptureAction('stop')
  }

  async _reuseBackend(message) {
    this.apiToken = ''
    this._ownedRecoveredProcess = null
    let owner = null
    if (this._health?.api_auth_required === true) {
      if (this._health.auth_protocol !== 'runlog-token-v1') {
        this.onStatus('error', 'The running backend uses an unsupported authentication protocol. Close its RunLog application and relaunch.')
        return false
      }
      try {
        owner = await this._loadRecoveryOwner(this._health)
      } catch (error) {
        logToFile(`[backend] Owned backend recovery rejected: ${error.message}`)
        this.onStatus('error', 'The running backend belongs to another session. Close its RunLog application and relaunch; it has been left running.')
        return false
      }
    }
    this._reusedBackend = !this.process
    if (!await this._requestCaptureAction('start')) {
      this.onStatus('error', 'The existing backend could not start capture')
      return false
    }
    this._ownedRecoveredProcess = owner
    this.onStatus('ready', message)
    return true
  }

  async stopExisting() {
    // Updater/orphan cleanup path: never starts capture or spawns a backend.
    this._pidFile = path.join(app.getPath('userData'), 'backend.pid')
    const healthy = await this._healthCheck()
    if (!healthy && this._cleanupStaleBackend()) return true
    try {
      if (healthy && (this._health.api_auth_required !== true || this._health.auth_protocol !== 'runlog-token-v1')) throw new Error('Existing backend ownership cannot be authenticated')
      this._ownedRecoveredProcess = await this._loadRecoveryOwner(healthy ? this._health : null)
      return await this.stop(true, true)
    } catch (error) {
      logToFile(`[backend] Existing backend shutdown refused: ${error.message}`)
      this.onStatus('error', 'Could not verify and stop the existing backend; it has been left running')
      return false
    }
  }

  async _loadRecoveryOwner(health) {
    const saved = JSON.parse(fs.readFileSync(this._pidFile, 'utf8'))
    const scriptPath = path.resolve(process.resourcesPath, 'backend', 'run.py')
    if (!Number.isInteger(saved.pid) || saved.pid <= 0 || saved.port !== API_PORT
      || typeof saved.scriptPath !== 'string' || path.resolve(saved.scriptPath).toLowerCase() !== scriptPath.toLowerCase()
      || typeof saved.encryptedToken !== 'string' || (health && saved.pid !== health.backend_pid)) throw new Error('Unverified recovery record')
    const identity = this._getProcessIdentity(saved.pid, scriptPath)
    if (!identity || (saved.processIdentity && saved.processIdentity !== identity) || (!health && !saved.processIdentity)) throw new Error('Saved process identity does not match')
    const { token, migrate } = await this._unprotectToken(saved)
    if (!/^[A-Za-z0-9_-]{43}$/.test(token)) throw new Error('Invalid recovery credential')
    this.apiToken = token
    sensitiveTokens.add(token)
    if (migrate || !saved.processIdentity) this._writePidRecord({ ...saved, processIdentity: identity, ...await this._protectToken(token) })
    else this._recordHash = crypto.createHash('sha256').update(fs.readFileSync(this._pidFile)).digest('hex')
    return { pid: saved.pid, scriptPath, identity }
  }

  _writePidRecord(record) {
    const text = JSON.stringify(record)
    fs.writeFileSync(this._pidFile + '.tmp', text, { mode: 0o600 })
    fs.renameSync(this._pidFile + '.tmp', this._pidFile)
    this._recordHash = crypto.createHash('sha256').update(text).digest('hex')
  }

  _removeOwnPidRecord() {
    try {
      if (this._recordHash && crypto.createHash('sha256').update(fs.readFileSync(this._pidFile)).digest('hex') === this._recordHash) fs.unlinkSync(this._pidFile)
    } catch {}
  }

  _requestCaptureAction(action) {
    return new Promise((resolve) => {
      const req = http.request(
        {
          hostname: '127.0.0.1',
          port: API_PORT,
          path: `/api/capture/${action}`,
          method: 'POST',
          headers: this.getAuthHeaders(),
          timeout: 45000,
        },
        (res) => {
          res.resume()
          res.on('end', () => resolve(res.statusCode >= 200 && res.statusCode < 300))
        },
      )
      req.on('error', () => resolve(false))
      req.on('timeout', () => {
        req.destroy()
        resolve(false)
      })
      req.end()
    })
  }

  isRunning() {
    return this.process !== null && this.process.exitCode === null
  }

  getAuthHeaders() {
    return this.apiToken ? { 'X-Runlog-Token': this.apiToken } : {}
  }

  _credentialHelper(action, input) {
    const executable = path.join(process.resourcesPath, 'python', 'python.exe')
    const helper = path.join(process.resourcesPath, 'backend', 'app', 'runtime_credentials.py')
    const env = { ...process.env, PYTHONNOUSERSITE: '1', PYTHONDONTWRITEBYTECODE: '1', PYTHONUTF8: '1' }
    delete env.PYTHONHOME
    delete env.PYTHONPATH
    delete env.RUNLOG_BACKEND_LOG_FILE
    return execFileSync(executable, ['-B', '-s', helper, action], {
      input, encoding: 'utf8', timeout: 5000, maxBuffer: 4096, windowsHide: true, env,
    }).trim()
  }

  async _protectToken(token) {
    if (process.platform === 'win32') {
      return { tokenProtection: 'dpapi-user-v1', encryptedToken: this._credentialHelper('protect', token) }
    }
    if (!await safeStorage.isAsyncEncryptionAvailable()) throw new Error('Credential encryption is unavailable')
    return { tokenProtection: 'safe-storage-async-v1', encryptedToken: (await safeStorage.encryptStringAsync(token)).toString('base64') }
  }

  async _unprotectToken(record) {
    if (record.tokenProtection === 'dpapi-user-v1' && process.platform === 'win32') {
      return { token: this._credentialHelper('unprotect', record.encryptedToken), migrate: false }
    }
    if (record.tokenProtection && record.tokenProtection !== 'safe-storage-async-v1') throw new Error('Unsupported credential protection')
    if (!await safeStorage.isAsyncEncryptionAvailable()) throw new Error('Credential encryption is unavailable')
    const decrypted = await safeStorage.decryptStringAsync(Buffer.from(record.encryptedToken, 'base64'))
    return { token: decrypted.result, migrate: process.platform === 'win32' || decrypted.shouldReEncrypt === true }
  }

  _processDetails(pid) {
    if (!Number.isInteger(pid) || pid <= 0 || process.platform !== 'win32') throw new Error('Unsupported process identity query')
    const query = `Get-CimInstance Win32_Process -Filter 'ProcessId = ${pid}' | Select-Object ExecutablePath,CommandLine,@{Name='Creation';Expression={$_.CreationDate.ToUniversalTime().ToString('O')}} | ConvertTo-Json -Compress`
    const output = execFileSync('powershell.exe', ['-NoProfile', '-NonInteractive', '-Command', query], {
      encoding: 'utf8', timeout: 5000, windowsHide: true,
    }).trim()
    return output ? JSON.parse(output) : null
  }

  _identityFromDetails(details, expectedScript) {
    if (!details) return null
    const arguments_ = [...String(details.CommandLine || '').matchAll(/"([^"]*)"|(\S+)/g)]
      .map(match => match[1] ?? match[2])
    if (!/^python[\d.w-]*\.exe$/i.test(path.basename(details.ExecutablePath || ''))
      || !arguments_.some(argument => argument.toLowerCase() === expectedScript.toLowerCase()) || !details.Creation) return null
    return crypto.createHash('sha256').update(JSON.stringify([details.ExecutablePath, details.CommandLine, details.Creation])).digest('hex')
  }

  _getProcessIdentity(pid, expectedScript) {
    return this._identityFromDetails(this._processDetails(pid), expectedScript)
  }

  _verifiedProcess(pid, expectedScript) {
    return Boolean(this._getProcessIdentity(pid, expectedScript))
  }

  _cleanupStaleBackend() {
    if (!fs.existsSync(this._pidFile)) return true
    try {
      const saved = JSON.parse(fs.readFileSync(this._pidFile, 'utf8'))
      const expectedScript = path.resolve(process.resourcesPath, 'backend', 'run.py')
      if (
        !saved || !Number.isInteger(saved.pid) || saved.pid <= 0
        || typeof saved.scriptPath !== 'string'
        || path.resolve(saved.scriptPath).toLowerCase() !== expectedScript.toLowerCase()
      ) {
        logToFile('[backend] Skipping previous PID file without verified process ownership')
        return false
      }

      const details = this._processDetails(saved.pid)
      if (details && (!details.ExecutablePath || !details.CommandLine || !details.Creation)) {
        logToFile('[backend] Previous PID exists but its ownership details are unavailable')
        return false
      }
      if (!details || !this._identityFromDetails(details, expectedScript)) {
        // Dead PID or proven PID reuse by a foreign executable: metadata only.
        fs.unlinkSync(this._pidFile)
        return true
      }
      logToFile(`[backend] Previous backend PID ${saved.pid} is alive; health failure must not terminate capture`)
      return false
    } catch (error) {
      logToFile(`[backend] Previous backend ownership could not be verified: ${error.message}`)
      return false
    }
  }

  /**
   * Find a working Python installation.
   */
  _findPython() {
    const executable = path.join(process.resourcesPath, 'python', 'python.exe')
    const verifier = path.join(process.resourcesPath, 'python', 'verify-runlog-runtime.py')
    const requirements = path.join(process.resourcesPath, 'backend', 'requirements.txt')
    try {
      execFileSync(executable, ['-B', '-s', verifier, '--requirements', requirements], {
        timeout: 15000, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
        env: { ...process.env, PYTHONNOUSERSITE: '1', PYTHONPATH: '', PYTHONHOME: '' },
      })
      return executable
    } catch (error) {
      logToFile(`[backend] The private Python runtime could not be validated: ${error.message}`)
      return null
    }
  }

  /**
   * Single health check — returns true if backend responds.
   */
  _healthCheck() {
    return new Promise((resolve) => {
      const req = http.get(HEALTH_URL, { timeout: 2000 }, (res) => {
        let body = ''
        res.on('data', chunk => {
          body += chunk
          if (body.length > 65536) { res.destroy(); resolve(false) }
        })
        res.on('end', () => {
          try {
            const health = JSON.parse(body)
            const valid = res.statusCode === 200 && health.app === 'Marathon RunLog' && health.status === 'running'
            this._health = valid ? health : null
            resolve(valid)
          } catch {
            resolve(false)
          }
        })
        res.on('error', () => resolve(false))
      })
      req.on('error', (err) => {
        logToFile(`[health] Error: ${err.message}`)
        resolve(false)
      })
      req.on('timeout', () => {
        logToFile('[health] Timeout')
        req.destroy()
        resolve(false)
      })
    })
  }

  /**
   * Poll health check until success or timeout.
   */
  _waitForHealth() {
    return new Promise((resolve) => {
      const start = Date.now()
      const check = async () => {
        if (this._spawnFailed || Date.now() - start > HEALTH_TIMEOUT) {
          resolve(false)
          return
        }
        const alive = await this._healthCheck()
        if (alive && (!this.process || (
          this._health.backend_pid === this.process.pid
          && this._health.api_auth_required === true
          && this._health.auth_protocol === 'runlog-token-v1'
        ))) {
          resolve(true)
        } else {
          setTimeout(check, HEALTH_INTERVAL)
        }
      }
      check()
    })
  }
}

module.exports = { BackendManager, API_PORT, sanitizeLogLine: _sanitizeLogLine }
