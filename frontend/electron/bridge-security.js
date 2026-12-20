const fs = require('fs')
const path = require('path')
const { fileURLToPath } = require('url')

const MEDIA_EXTENSIONS = new Set([
  '.mp4', '.mkv', '.mov', '.webm', '.avi', '.jpg', '.jpeg', '.png', '.webp',
  '.wav', '.mp3', '.m4a', '.aac', '.flac', '.ogg',
])

function isRendererUrl(value, entryFile, isDev) {
  try {
    const url = new URL(value)
    if (isDev) return ['http://localhost:5173', 'http://127.0.0.1:5173'].includes(url.origin)
    return url.protocol === 'file:'
      && path.resolve(fileURLToPath(url)).toLowerCase() === path.resolve(entryFile).toLowerCase()
  } catch {
    return false
  }
}

function isTrustedMainFrame(event, window, entryFile, isDev) {
  if (!window || window.isDestroyed()) return false
  try {
    return event.sender === window.webContents
      && event.senderFrame === window.webContents.mainFrame
      && isRendererUrl(event.senderFrame.url, entryFile, isDev)
  } catch {
    return false
  }
}

function externalUrl(value) {
  if (typeof value !== 'string') return null
  try {
    const url = new URL(value)
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password
      ? url.href
      : null
  } catch {
    return null
  }
}

async function ownedMediaPath(value, roots) {
  if (typeof value !== 'string' || !path.isAbsolute(value)) return null
  try {
    const candidate = await fs.promises.realpath(value)
    if (candidate.slice(path.parse(candidate).root.length).includes(':')) return null
    const info = await fs.promises.stat(candidate)
    if (!info.isDirectory() && (!info.isFile() || !MEDIA_EXTENSIONS.has(path.extname(candidate).toLowerCase()))) return null
    for (const root of roots) {
      let resolvedRoot
      try { resolvedRoot = await fs.promises.realpath(root) } catch { continue }
      const relative = path.relative(resolvedRoot, candidate)
      if (relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative)) return candidate
    }
  } catch {}
  return null
}

module.exports = { isRendererUrl, isTrustedMainFrame, externalUrl, ownedMediaPath }
