const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const vm = require('node:vm')
const { EventEmitter } = require('node:events')

async function verify() {
  const temporaryRoot = path.resolve(os.tmpdir())
  const directory = fs.mkdtempSync(path.join(temporaryRoot, 'runlog-auth-'))
  const resourcesPath = path.join(directory, 'resources')
  const scriptPath = path.join(resourcesPath, 'backend', 'run.py')
  const pidFile = path.join(directory, 'backend.pid')
  const requests = []
  const launches = []
  const executions = []
  const logs = []
  const token = 'a'.repeat(43)
  let creation = 'fixed-creation'
  let actionStatus = 200
  const storage = {
    isAsyncEncryptionAvailable: async () => true,
    encryptStringAsync: async value => Buffer.from(`protected:${value}`),
    decryptStringAsync: async value => ({ result: value.toString().replace(/^protected:/, ''), shouldReEncrypt: false }),
  }
  const childProcesses = {
    execSync: () => { throw new Error('Unexpected process termination') },
    execFileSync: (command, arguments_, options) => {
      executions.push({ command, arguments: arguments_ })
      if (command === 'taskkill.exe') return ''
      if (command === path.join(resourcesPath, 'python', 'python.exe')) {
        return arguments_.at(-1) === 'protect'
          ? Buffer.from(`dpapi:${options.input}`).toString('base64')
          : Buffer.from(options.input, 'base64').toString().replace(/^dpapi:/, '')
      }
      assert.equal(command, 'powershell.exe')
      return JSON.stringify({ ExecutablePath: path.join(resourcesPath, 'python', 'python.exe'), CommandLine: `python.exe "${scriptPath}"`, Creation: creation })
    },
    spawn: (_executable, _arguments, options) => {
      launches.push(options)
      return Object.assign(new EventEmitter(), { pid: 42, unref() { options.unreferenced = true }, exitCode: null })
    },
  }
  const http = {
    request(options, callback) {
      requests.push(options)
      const request = new EventEmitter()
      request.end = () => {
        const response = Object.assign(new EventEmitter(), { statusCode: actionStatus, resume() {} })
        callback(response)
        response.emit('end')
      }
      return request
    },
  }
  const context = vm.createContext({
    require(name) {
      if (name === 'electron') return { app: { isPackaged: true, getPath: () => directory }, safeStorage: storage }
      if (name === 'child_process') return childProcesses
      if (name === 'http') return http
      return require(name)
    },
    module: { exports: {} }, Buffer, URL, setTimeout,
    process: { platform: 'win32', resourcesPath, env: {} },
    console: { log: message => logs.push(message) },
  })
  try {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../electron/backend-manager.js'), 'utf8'), context)
    const { BackendManager, sanitizeLogLine } = context.module.exports
    const record = { pid: 42, scriptPath, port: 8000, encryptedToken: (await storage.encryptStringAsync(token)).toString('base64') }
    fs.writeFileSync(pidFile, JSON.stringify(record))
    const manager = new BackendManager()
    manager._pidFile = pidFile
    manager._health = { api_auth_required: true, auth_protocol: 'runlog-token-v1', backend_pid: 42 }
    assert.equal(await manager._reuseBackend('Recovered'), true)
    assert.equal(requests.at(-1).headers['X-Runlog-Token'], token)

    const count = requests.length
    manager._health.backend_pid = 43
    assert.equal(await manager._reuseBackend('Wrong owner'), false)
    assert.equal(requests.length, count)
    assert.equal(manager.apiToken, '')
    manager._health.backend_pid = 42
    manager._health.auth_protocol = 'unsupported'
    assert.equal(await manager._reuseBackend('Unsupported'), false)
    assert.equal(requests.length, count)

    manager._health = { api_auth_required: false }
    assert.equal(await manager._reuseBackend('Legacy'), true)
    assert.equal(Object.keys(requests.at(-1).headers).length, 0)
    assert.equal(await manager.stop(true, true), false)

    const executionCount = executions.length
    const active = new BackendManager()
    active._healthCheck = async () => false
    active._findPython = () => { throw new Error('Must not find/spawn Python while the owned backend is alive') }
    assert.equal(await active.start(), false)
    assert.equal(launches.length, 0)
    assert.ok(!executions.slice(executionCount).some(item => item.command === 'taskkill.exe'))

    const recoveredOwner = new BackendManager()
    recoveredOwner._pidFile = pidFile
    recoveredOwner._health = { api_auth_required: true, auth_protocol: 'runlog-token-v1', backend_pid: 42 }
    assert.equal(await recoveredOwner._reuseBackend('Recovered owned'), true)
    actionStatus = 503
    const beforeFailedDrain = executions.length
    assert.equal(await recoveredOwner.stop(true, true), false)
    assert.equal(fs.existsSync(pidFile), true)
    assert.ok(!executions.slice(beforeFailedDrain).some(item => item.command === 'taskkill.exe'))
    actionStatus = 200
    assert.equal(await recoveredOwner.stop(), true)
    assert.equal(fs.existsSync(pidFile), false)
    assert.equal(executions.at(-1).command, 'taskkill.exe')

    const owned = new BackendManager()
    owned._healthCheck = async () => false
    owned._waitForHealth = async () => true
    owned._findPython = () => path.join(resourcesPath, 'python', 'python.exe')
    assert.equal(await owned.start(), true)
    assert.match(launches.at(-1).env.RUNLOG_API_TOKEN, /^[A-Za-z0-9_-]{43}$/)
    assert.notEqual(launches.at(-1).env.RUNLOG_API_TOKEN, token)
    assert.equal(launches.at(-1).detached, true)
    assert.equal(launches.at(-1).stdio.join(','), 'ignore,ignore,ignore')
    assert.equal(launches.at(-1).env.RUNLOG_BACKEND_LOG_FILE, path.join(directory, 'backend-output.log'))
    assert.equal(launches.at(-1).unreferenced, true)
    actionStatus = 503
    const beforeOwnedFailedDrain = executions.length
    assert.equal(await owned.stop(true, true), false)
    assert.equal(fs.existsSync(pidFile), true)
    assert.ok(!executions.slice(beforeOwnedFailedDrain).some(item => item.command === 'taskkill.exe'))
    actionStatus = 200
    const saved = fs.readFileSync(pidFile, 'utf8')
    assert.ok(!saved.includes(owned.apiToken))
    assert.equal(JSON.parse(saved).tokenProtection, 'dpapi-user-v1')
    assert.equal(Buffer.from(JSON.parse(saved).encryptedToken, 'base64').toString().replace(/^dpapi:/, ''), owned.apiToken)
    assert.ok(!logs.some(line => line.includes(owned.apiToken)))
    assert.equal(sanitizeLogLine(`GET /api/capture/frame?token=${token}&t=1`), 'GET /api/capture/frame?token=[REDACTED]&t=1')
    assert.equal(sanitizeLogLine(`X-Runlog-Token: ${token}`), 'X-Runlog-Token: [REDACTED]')

    const changedOwner = new BackendManager()
    changedOwner._pidFile = pidFile
    changedOwner._health = { api_auth_required: true, auth_protocol: 'runlog-token-v1', backend_pid: 42 }
    assert.equal(await changedOwner._reuseBackend('Recovered owned'), true)
    creation = 'different-process-creation'
    const beforeForeignStop = executions.length
    assert.equal(await changedOwner.stop(), false)
    assert.ok(!executions.slice(beforeForeignStop).some(item => item.command === 'taskkill.exe'))
    creation = 'fixed-creation'
    const orphan = new BackendManager()
    orphan._healthCheck = async () => false
    const beforeOrphanStop = launches.length
    assert.equal(await orphan.stopExisting(), true)
    assert.equal(launches.length, beforeOrphanStop)
    assert.equal(fs.existsSync(pidFile), false)
    console.log('[verify-auth] OK: owned token launch, encrypted recovery, PID/protocol rejection, legacy reuse, authenticated helpers, and redaction')
  } finally {
    if (path.dirname(directory) !== temporaryRoot || !path.basename(directory).startsWith('runlog-auth-')) throw new Error('Unexpected test directory')
    // appendFile log writes are asynchronous; allow their handles to close.
    await new Promise(resolve => setTimeout(resolve, 50))
    fs.rmSync(directory, { recursive: true, force: true })
  }
}
verify().catch(error => { console.error(error); process.exitCode = 1 })
