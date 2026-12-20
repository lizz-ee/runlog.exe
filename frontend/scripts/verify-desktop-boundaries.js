const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { isRendererUrl, isTrustedMainFrame, externalUrl, ownedMediaPath } = require('../electron/bridge-security')

async function verify() {
  const entry = path.resolve(__dirname, '../dist/index.html')
  const url = pathToFileURL(entry).href
  assert.equal(isRendererUrl(url, entry, false), true)
  assert.equal(isRendererUrl('https://example.com/index.html', entry, false), false)
  assert.equal(isRendererUrl('data:text/html,untrusted', entry, false), false)
  assert.equal(isRendererUrl(pathToFileURL(path.resolve(__dirname, 'other.html')).href, entry, false), false)
  assert.equal(isRendererUrl('http://localhost:5173/', entry, true), true)
  assert.equal(isRendererUrl('http://localhost:5174/', entry, true), false)

  const frame = { url }
  const window = { isDestroyed: () => false, webContents: { mainFrame: frame } }
  assert.equal(isTrustedMainFrame({ sender: window.webContents, senderFrame: frame }, window, entry, false), true)
  assert.equal(isTrustedMainFrame({ sender: window.webContents, senderFrame: { url } }, window, entry, false), false)
  assert.equal(isTrustedMainFrame({ sender: {}, senderFrame: frame }, window, entry, false), false)
  assert.equal(externalUrl('https://example.com/docs'), 'https://example.com/docs')
  for (const value of ['javascript:alert(1)', 'file:///C:/test.exe', 'mailto:person@example.com', 'https://user:password@example.com']) {
    assert.equal(externalUrl(value), null)
  }

  const temporaryRoot = path.resolve(os.tmpdir())
  const directory = await fs.mkdtemp(path.join(temporaryRoot, 'runlog-bridge-'))
  try {
    const media = path.join(directory, 'clips')
    const outside = path.join(directory, 'other')
    await fs.mkdir(media)
    await fs.mkdir(outside)
    const image = path.join(media, 'evidence.JPG')
    const executable = path.join(media, 'untrusted.exe')
    const outsideImage = path.join(outside, 'outside.jpg')
    await fs.writeFile(image, '')
    await fs.writeFile(executable, '')
    await fs.writeFile(outsideImage, '')
    assert.equal(await ownedMediaPath(image, [media]), await fs.realpath(image))
    assert.equal(await ownedMediaPath(media, [media]), await fs.realpath(media))
    assert.equal(await ownedMediaPath(executable, [media]), null)
    assert.equal(await ownedMediaPath(outsideImage, [media]), null)
    assert.equal(await ownedMediaPath('evidence.JPG', [media]), null)
    const link = path.join(media, 'linked-folder')
    await fs.symlink(outside, link, process.platform === 'win32' ? 'junction' : 'dir')
    assert.equal(await ownedMediaPath(path.join(link, 'outside.jpg'), [media]), null)
  } finally {
    if (path.dirname(directory) !== temporaryRoot || !path.basename(directory).startsWith('runlog-bridge-')) {
      throw new Error('Refusing to clean an unexpected test directory')
    }
    await fs.rm(directory, { recursive: true, force: true })
  }
  console.log('[verify-desktop] OK: main-frame trust, navigation origins, URL schemes, media containment, and junction escape')
}

verify().catch(error => { console.error(error); process.exitCode = 1 })
