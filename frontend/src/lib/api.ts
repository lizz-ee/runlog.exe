import axios from 'axios'
import { getApiBaseUrl, getApiToken } from './electron'
import type {
  Run, PaginatedRuns, Runner, Loadout, Weapon, ShellStats,
  OverviewStats, MapStats, TrendData, Session, SpawnHeatmap,
  CaptureStatus, CaptureProfile, Clip,
} from './types'

const apiBase = getApiBaseUrl()
export const api = axios.create({ baseURL: `${apiBase}/api` })
api.interceptors.request.use(config => {
  const token = getApiToken()
  if (token) config.headers.set('X-Runlog-Token', token)
  return config
})
api.interceptors.response.use(response => response, error => {
  // Axios error objects include request headers. Keep credentials out of UI
  // diagnostics while preserving the status/detail callers use for feedback.
  const token = getApiToken()
  const redact = (value: string) => token ? value.split(token).join('[REDACTED]') : value
  const detail = typeof error.response?.data?.detail === 'string'
    ? redact(error.response.data.detail) : undefined
  const safeError = new Error(detail || redact(String(error.message || 'RunLog request failed')))
  if (error.response) Object.assign(safeError, { response: { status: error.response.status, data: { detail } } })
  return Promise.reject(safeError)
})

export function apiAuthHeaders(): Record<string, string> {
  const token = getApiToken()
  return token ? { 'X-Runlog-Token': token } : {}
}

/** Credential query strings are restricted to local media and EventSource URLs. */
export function authenticatedMediaUrl(path: string): string {
  if (!/^\/api\/(?:sse\/events$|capture\/(?:frame$|clips\/|thumbnail\/)|runs\/\d+\/evidence\/)/.test(path)) {
    throw new Error('Unsupported media path')
  }
  const token = getApiToken()
  return `${apiBase}${path}${token ? `${path.includes('?') ? '&' : '?'}token=${encodeURIComponent(token)}` : ''}`
}

function mediaFilePath(filename: string): string {
  return filename.split(/[\\/]/).map(encodeURIComponent).join('/')
}

export { apiBase }

// Runs
export async function getRuns(params?: Record<string, any>): Promise<PaginatedRuns> {
  const { data } = await api.get<PaginatedRuns>('/runs', { params })
  return data
}

export async function getVaultValues(): Promise<{ value: number }[]> {
  const { data } = await api.get<{ value: number }[]>('/runs/vault-values')
  return data
}

export async function getRecentRuns(limit = 10): Promise<Run[]> {
  const { data } = await api.get<Run[]>('/runs/recent', { params: { limit } })
  return data
}

export async function createRun(run: Partial<Run>): Promise<Run> {
  const { data } = await api.post<Run>('/runs', run)
  return data
}

export async function updateRun(id: number, run: Partial<Run>): Promise<Run> {
  const { data } = await api.put<Run>(`/runs/${id}`, run)
  return data
}

export async function getUnviewedCount(): Promise<number> {
  const { data } = await api.get('/runs/unviewed/count')
  return data.count
}

export async function markRunViewed(id: number): Promise<void> {
  await api.post(`/runs/${id}/viewed`)
}

export async function markAllRunsViewed(): Promise<void> {
  await api.post('/runs/viewed/all')
}

export async function toggleFavorite(id: number): Promise<{ is_favorite: boolean }> {
  const { data } = await api.post(`/runs/${id}/favorite`)
  return data
}

export async function cutClip(source: string, inPoint: number, outPoint: number, name: string): Promise<{ status: string; filename: string; duration: number }> {
  const { data } = await api.post('/capture/clip/cut', { source, in_point: inPoint, out_point: outPoint, name })
  return data
}

// Settings
export interface AppSettings {
  player_gamertag: string
  capture_mode: 'video' | 'stats'
  resource_mode: 'balanced' | 'low'
  low_decode_adapter: 'windows' | 'integrated'
  has_api_key: boolean
  api_key_masked: string
  api_key_source: string
  cli_available: boolean
  encoder: string
  bitrate: number
  fps: number
  resolution: string
  audio_capture: boolean
  p1_workers: number
  p2_workers: number
  auto_p1: boolean
  auto_p2: boolean
  processing_guard_mode: 'recording' | 'game' | 'off'
  pause_processing_while_game_running: boolean
  hardware_acceleration: boolean
  processor_mode: string
  cli_downscale_uploads?: boolean
  auth_mode: string
  model: string
  uplink_model?: string
  storage_path: string
  storage_path_active: string
  storage_path_default: string
}

export async function getSettings(): Promise<AppSettings> {
  const { data } = await api.get('/settings')
  return data
}

export async function setApiKey(apiKey: string): Promise<void> {
  await api.post('/settings/api-key', { api_key: apiKey })
}

export async function testApiKey(apiKey: string): Promise<{ status: string; response: string }> {
  const { data } = await api.post('/settings/api-key/test', { api_key: apiKey })
  return data
}

export async function removeApiKey(): Promise<void> {
  await api.delete('/settings/api-key')
}

export async function updateConfig(key: string, value: string | number | boolean): Promise<void> {
  await api.post('/settings/config', { key, value })
}

export interface MigrateResult {
  status: string
  moved_runs: number
  moved_recordings: number
  db_paths_updated: number
  errors: string[] | null
  note: string
}

export async function migrateStorage(newPath: string): Promise<MigrateResult> {
  const { data } = await api.post('/settings/migrate-storage', { new_path: newPath })
  return data
}

export async function browseFolder(): Promise<string | null> {
  const { data } = await api.get('/settings/browse-folder', { timeout: 120000 })
  return data.path
}

export async function getCliStatus(): Promise<{ installed: boolean; authenticated: boolean; path: string | null; version: string | null }> {
  const { data } = await api.get('/settings/cli-status')
  return data
}

export async function cliLogout(): Promise<{ status: string }> {
  const { data } = await api.post('/settings/cli-logout')
  return data
}

export async function cliLogin(): Promise<{ status: string }> {
  const { data } = await api.post('/settings/cli-login')
  return data
}

export async function getCliLatestVersion(): Promise<{ latest: string | null; available: boolean }> {
  const { data } = await api.get('/settings/cli-latest-version')
  return data
}

export async function cliUpdate(): Promise<{ status: string; version: string | null }> {
  const { data } = await api.post('/settings/cli-update')
  return data
}

// Squad
export async function getSquadStats(limit = 7): Promise<any[]> {
  const { data } = await api.get('/squad/stats', { params: { limit } })
  return data
}

// Runners
export async function getRunners(): Promise<Runner[]> {
  const { data } = await api.get<Runner[]>('/runners')
  return data
}

export async function createRunner(runner: Partial<Runner>): Promise<Runner> {
  const { data } = await api.post<Runner>('/runners', runner)
  return data
}

// Loadouts
export async function getLoadouts(): Promise<Loadout[]> {
  const { data } = await api.get<Loadout[]>('/loadouts')
  return data
}

export async function createLoadout(loadout: Partial<Loadout>): Promise<Loadout> {
  const { data } = await api.post<Loadout>('/loadouts', loadout)
  return data
}

// Weapons
export async function getWeapons(): Promise<Weapon[]> {
  const { data } = await api.get<Weapon[]>('/weapons')
  return data
}

// Stats
export async function getOverviewStats(): Promise<OverviewStats> {
  const { data } = await api.get<OverviewStats>('/stats/overview')
  return data
}

export async function getMapStats(mapVariant?: 'Day' | 'Night'): Promise<MapStats[]> {
  const { data } = await api.get<MapStats[]>('/stats/by-map', {
    params: mapVariant ? { map_variant: mapVariant } : undefined,
  })
  return data
}

export async function getShellStats(): Promise<ShellStats[]> {
  const { data } = await api.get<ShellStats[]>('/stats/by-runner')
  return data
}

export async function getTrends(): Promise<TrendData[]> {
  const { data } = await api.get<TrendData[]>('/stats/trends')
  return data
}

// Spawns
export async function getSpawnHeatmap(mapVariant?: 'Day' | 'Night'): Promise<SpawnHeatmap[]> {
  const { data } = await api.get<SpawnHeatmap[]>('/spawns/heatmap', {
    params: mapVariant ? { map_variant: mapVariant } : undefined,
  })
  return data
}

// Sessions
export async function getSessions(): Promise<Session[]> {
  const { data } = await api.get<Session[]>('/sessions')
  return data
}

export async function createSession(notes?: string): Promise<Session> {
  const { data } = await api.post<Session>('/sessions', { notes })
  return data
}

// Capture
export async function getCaptureStatus(signal?: AbortSignal): Promise<CaptureStatus> {
  const { data } = await api.get<CaptureStatus>('/capture/status', { signal })
  return data
}

export async function getCaptureProfile(): Promise<CaptureProfile> {
  const { data } = await api.get<CaptureProfile>('/capture/profile')
  return data
}

export async function importCaptureProfile(profile: Record<string, unknown>): Promise<CaptureProfile> {
  const { data } = await api.put<CaptureProfile>('/capture/profile', profile)
  return data
}

export async function rollbackCaptureProfile(): Promise<CaptureProfile> {
  const { data } = await api.post<CaptureProfile>('/capture/profile/rollback')
  return data
}

export function getRunEvidenceUrl(runId: number, field: string, observation?: number): string {
  const query = observation === undefined ? '' : `?observation=${observation}`
  return authenticatedMediaUrl(`/api/runs/${runId}/evidence/${encodeURIComponent(field)}${query}`)
}

export async function reprocessRunEvidence(runId: number): Promise<{ status: string; run_id: number }> {
  const { data } = await api.post(`/runs/${runId}/reprocess`)
  return data
}

export async function getClips(): Promise<Clip[]> {
  const { data } = await api.get<{ clips: Clip[] }>('/capture/clips')
  return data.clips
}

export interface RecordingAssets {
  thumbnail: string | null
  sprite: string | null
  sprite_cols: number | null
  sprite_rows: number | null
  sprite_frames: number | null
}

export async function getRecordingAssets(filepath: string, signal?: AbortSignal): Promise<RecordingAssets> {
  const encodedPath = filepath.split('/').map(encodeURIComponent).join('/')
  const { data } = await api.get<RecordingAssets>(`/capture/recording/assets/${encodedPath}`, { signal })
  return data
}

export async function deleteClip(filename: string): Promise<void> {
  await api.post('/capture/clip/delete', { filename })
}

export interface RecordingDeletionResult {
  run_id: number
  status: 'deleted' | 'cleanup_pending'
  retryable?: boolean
  warning?: string
}

export async function deleteKeptRecording(runId: number): Promise<RecordingDeletionResult> {
  const { data } = await api.post<RecordingDeletionResult>('/capture/recording/delete-kept', { run_id: runId })
  return data
}

export async function getPendingRecordingCleanups(): Promise<number[]> {
  const { data } = await api.get<{ run_ids: number[] }>('/capture/recording/cleanup-pending')
  return data.run_ids
}

export async function dismissRecording(filename: string): Promise<void> {
  await api.post('/capture/recording/dismiss', { filename })
}

export async function dismissAllFailed(): Promise<void> {
  await api.post('/capture/recording/dismiss-failed', {})
}

export async function setAutoPhase(phase: 1 | 2, enabled: boolean): Promise<void> {
  await api.post('/capture/auto-phase', { phase, enabled })
}

export function getClipUrl(filename: string): string {
  return authenticatedMediaUrl(`/api/capture/clips/${mediaFilePath(filename)}`)
}

export function getFrameUrl(cacheKey?: number): string {
  const url = authenticatedMediaUrl('/api/capture/frame')
  return cacheKey === undefined ? url : `${url}${url.includes('?') ? '&' : '?'}t=${cacheKey}`
}

export function getThumbnailUrl(filename: string): string {
  return authenticatedMediaUrl(`/api/capture/thumbnail/${mediaFilePath(filename)}`)
}
