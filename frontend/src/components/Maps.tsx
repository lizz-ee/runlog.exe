import { useEffect, useState, useRef, useCallback, useMemo } from 'react'
import { motion } from 'framer-motion'
import { getMapStats, getSpawnHeatmap } from '../lib/api'
import { useStore } from '../lib/store'
import { MAPS } from '../lib/map-data'
import { formatDuration } from '../lib/utils'
import type { SpawnRef } from '../lib/map-data'
import type { MapStats, SpawnHeatmap } from '../lib/types'
import { api } from '../lib/api'

import mapDireMarsh from '../assets/map-dire-marsh.webp'
import mapPerimeter from '../assets/map-perimeter.webp'
import mapOutpost from '../assets/map-outpost.webp'
import mapCryoArchive from '../assets/map-cryo-archive.webp'

const MAP_IMAGES: Record<string, string> = {
  'dire-marsh': mapDireMarsh,
  'perimeter': mapPerimeter,
  'outpost': mapOutpost,
  'cryo-archive': mapCryoArchive,
}

interface DragState {
  spawnId: string
  startMouseX: number
  startMouseY: number
  startX: number
  startY: number
}

export default function Maps({ selectedMap, variant }: { selectedMap: string; variant?: 'Day' | 'Night' }) {
  const [mapStats, setMapStats] = useState<MapStats[]>([])
  const [heatmap, setHeatmap] = useState<SpawnHeatmap[]>([])
  const [hoveredSpawn, setHoveredSpawn] = useState<string | null>(null)
  const [lockedSpawn, setLockedSpawn] = useState<string | null>(null)  // click-locked tooltip
  const [spawns, setSpawns] = useState<SpawnRef[]>([])
  const [dragState, setDragState] = useState<DragState | null>(null)
  const [dirty, setDirty] = useState<Set<string>>(new Set())
  const [saving, setSaving] = useState(false)
  const [spawnSort, setSpawnSort] = useState<'name' | 'surv' | 'loot' | 'streak'>('name')
  const [renamingSpawn, setRenamingSpawn] = useState<string | null>(null)  // spawn.id being renamed
  const [renameValue, setRenameValue] = useState('')
  const mapRef = useRef<HTMLDivElement>(null)
  const dirtyRef = useRef(dirty)
  const previousMap = useRef(selectedMap)
  dirtyRef.current = dirty

  const resourceMode = useStore(state => state.resourceMode)
  const lastRunId = useStore(state => state.captureStatus?.last_result?.run_id)
  const doneCount = useStore(state => state.captureStatus?.processing_items?.filter(i => i.status === 'done').length ?? 0)

  const mapData = MAPS[selectedMap]
  const currentStats = useMemo(() => mapStats.find((s) => s.map === selectedMap), [mapStats, selectedMap])
  const currentHeatmap = useMemo(() => heatmap.find((h) => h.map === selectedMap), [heatmap, selectedMap])
  const mapImage = mapData?.image ? MAP_IMAGES[mapData.image] : null

  // Load spawns: try DB first, fall back to map-data.ts
  useEffect(() => {
    let cancelled = false
    const md = MAPS[selectedMap]
    const fallback = md ? md.spawns.map(s => ({ ...s })) : []
    if (previousMap.current !== selectedMap) {
      previousMap.current = selectedMap
      dirtyRef.current = new Set()
      setDirty(new Set())
      setSpawns([])
      setLockedSpawn(null)
    }

    function applySpawns(next: SpawnRef[]) {
      if (cancelled) return
      setSpawns(current => next.map(spawn => {
        const draft = current.find(existing => existing.id === spawn.id)
        return draft && dirtyRef.current.has(spawn.id) ? draft : spawn
      }))
    }

    api.get(`/spawns`, { params: { map_name: selectedMap } })
      .then(({ data }) => {
        if (data.length > 0) {
          // Build SpawnRef objects from DB records
          const dbSpawns: SpawnRef[] = data.map((s: { id: number; spawn_location?: string; x?: number; y?: number; notes?: string; game_coord_x?: number; game_coord_y?: number }) => ({
            id: `spawn-${s.id}`,
            zone: s.spawn_location || 'Unknown',
            x: s.x ?? 50,
            y: s.y ?? 50,
            referenceImage: '',
            description: s.notes || '',
            dbId: s.id,
            gameCoords: (s.game_coord_x != null && s.game_coord_y != null)
              ? [s.game_coord_x, s.game_coord_y] as [number, number]
              : undefined,
          }))
          applySpawns(dbSpawns)
        } else {
          applySpawns(fallback)
        }
      })
      .catch(() => applySpawns(fallback))

    return () => { cancelled = true }
  }, [selectedMap, lastRunId, doneCount])

  useEffect(() => {
    let cancelled = false
    Promise.all([
      getMapStats(variant),
      getSpawnHeatmap(variant),
    ]).then(([stats, spawnData]) => {
      if (cancelled) return
      setMapStats(stats)
      setHeatmap(spawnData)
    }).catch((err) => {
      if (cancelled) return
      console.error('Failed to load map variant data:', err)
      setMapStats([])
      setHeatmap([])
    })
    return () => { cancelled = true }
  }, [selectedMap, variant, lastRunId, doneCount])

  const toPercent = useCallback((clientX: number, clientY: number) => {
    if (!mapRef.current) return { x: 0, y: 0 }
    const rect = mapRef.current.getBoundingClientRect()
    const x = Math.max(0, Math.min(100, ((clientX - rect.left) / rect.width) * 100))
    const y = Math.max(0, Math.min(100, ((clientY - rect.top) / rect.height) * 100))
    return { x: Math.round(x * 10) / 10, y: Math.round(y * 10) / 10 }
  }, [])

  const onMouseDown = useCallback((e: React.MouseEvent, spawn: SpawnRef) => {
    if (saving) return
    e.preventDefault()
    setDragState({
      spawnId: spawn.id,
      startMouseX: e.clientX,
      startMouseY: e.clientY,
      startX: spawn.x,
      startY: spawn.y,
    })
  }, [saving])

  const onMouseMove = useCallback((e: React.MouseEvent) => {
    if (!dragState || !mapRef.current) return
    const { x, y } = toPercent(e.clientX, e.clientY)
    setSpawns(prev => prev.map(s =>
      s.id === dragState.spawnId ? { ...s, x, y } : s
    ))
    setDirty(prev => new Set(prev).add(dragState.spawnId))
  }, [dragState, toPercent])

  const onMouseUp = useCallback(() => {
    setDragState(null)
  }, [])

  const saveToDb = async () => {
    setSaving(true)
    try {
      for (const spawn of spawns) {
        if (!dirty.has(spawn.id)) continue
        if (spawn.dbId) {
          // Save by DB ID — exact match, no name ambiguity
          await api.put(`/spawns/update-coords-by-id`, {
            id: spawn.dbId,
            x: spawn.x,
            y: spawn.y,
          })
        } else {
          await api.put(`/spawns/update-coords`, {
            map_name: selectedMap,
            spawn_location: spawn.zone,
            x: spawn.x,
            y: spawn.y,
          })
        }
      }
      setDirty(new Set())
    } catch (err) {
      console.error('Failed to save:', err)
    }
    setSaving(false)
  }

  return (
    <div className="max-w-7xl mx-auto space-y-4">
      {/* Header */}
      <div>
        <p className="label-tag text-m-green">
          MAPS // {selectedMap.toUpperCase().replace(/ /g, '.')}{variant ? ` // ${variant.toUpperCase()}` : ''}
        </p>
        <div className="flex items-baseline gap-3 mt-1">
          <h2 className="text-xl font-display font-black tracking-wider text-m-text">
            {selectedMap.toUpperCase()}
          </h2>
          {variant && (
            <span className={`label-tag ${variant === 'Night' ? 'text-m-cyan' : 'text-m-yellow'}`}>
              {variant.toUpperCase()} // ENVIRONMENT VARIANT
            </span>
          )}
          {!variant && selectedMap === 'Dire Marsh' && (
            <span className="label-tag text-m-green">
              ALL VARIANTS // COMBINED
            </span>
          )}
        </div>
      </div>

      {/* Hero Stats */}
      <div className="grid grid-cols-4 gap-[1px] bg-m-border">
        <StatBlock label="RUNS" value={String(currentStats?.runs ?? 0)} accent />
        <StatBlock label="SURVIVAL RATE" value={currentStats?.known_outcomes ? `${currentStats.survival_rate}%` : '—'}
          color={currentStats?.known_outcomes ? (currentStats.survival_rate >= 50 ? 'green' : 'red') : undefined} />
        <StatBlock label="K/D" value={currentStats?.known_kd_samples ? currentStats.kd.toFixed(2) : '—'}
          color={currentStats?.known_kd_samples ? (currentStats.kd >= 1 ? 'green' : 'red') : undefined} />
        <StatBlock label="TOTAL TIME" value={currentStats?.known_time ? formatDuration(currentStats.time) : '—'} color={currentStats?.known_time ? 'cyan' : undefined} />
      </div>

      {/* Map + Spawn sidebar — map defines height, sidebar is pinned alongside */}
      <div className="relative" style={{ marginRight: 196 }}>
      <div
        ref={mapRef}
        className="relative w-full select-none border border-m-green/10"
        style={{ aspectRatio: '1.414', cursor: dragState ? 'grabbing' : 'default' }}
        onMouseMove={onMouseMove}
        onMouseUp={onMouseUp}
        onMouseLeave={onMouseUp}
        onClick={(e) => {
          // Click on map background dismisses locked tooltip
          if (e.target === mapRef.current || (e.target as HTMLElement)?.tagName === 'IMG') {
            setLockedSpawn(null)
            setRenamingSpawn(null)
          }
        }}
      >
        {mapImage ? (
          <>
            <img
              src={mapImage}
              alt={selectedMap}
              className="absolute inset-0 w-full h-full pointer-events-none"
              draggable={false}
            />
            {/* CRT scanlines + vignette overlay */}
            <div className="absolute inset-0 pointer-events-none z-[1]"
              style={{ backgroundImage: 'repeating-linear-gradient(0deg, transparent, transparent 2px, rgba(200,255,0,0.025) 2px, rgba(200,255,0,0.025) 3px)' }}
            />
            <div className="absolute inset-0 pointer-events-none z-[1]"
              style={{ boxShadow: 'inset 0 0 60px rgba(0,0,0,0.5), inset 0 0 120px rgba(0,0,0,0.3)' }}
            />
          </>
        ) : (
          <div className="absolute inset-0 flex items-center justify-center">
            <p className="label-tag text-m-text-muted">NO MAP IMAGE</p>
          </div>
        )}

        {/* Uncharted spawns staging bracket — horizontal top row */}
        {(() => {
          const unchartedSpawns = spawns.filter(s => s.zone.startsWith('VCTR//') || s.zone.startsWith('//VCTR.RDCT//'))
          if (unchartedSpawns.length === 0) return null
          return (
            <div
              className="absolute z-30 pointer-events-none"
              style={{ left: '2%', top: '2%' }}
            >
              {/* Bracket — top-left + bottom-right corners hugging the dots */}
              <div className="relative flex items-center justify-center gap-[8px] px-2">
                {/* Top-left bracket */}
                <div className="absolute -top-2 -left-2 w-3 h-3 border-t-2 border-l-2 border-m-cyan/60" />
                {/* Bottom-right bracket */}
                <div className="absolute -bottom-2 -right-3.5 w-3 h-3 border-b-2 border-r-2 border-m-cyan/60" />
                {/* Invisible spacers — actual pins render via spawn system */}
                {unchartedSpawns.map((_, i) => (
                  <div key={i} className="w-4 h-4" />
                ))}
              </div>
              {/* Label — below bracket */}
              <div className="flex items-center justify-center mt-3">
                <span className="text-[7px] font-mono text-m-cyan/40 tracking-[0.2em]">
                  STAGING // {unchartedSpawns.length}
                </span>
              </div>
            </div>
          )
        })()}

        {/* Spawn point markers — draggable */}
        {spawns.map((spawn) => {
          const isHovered = hoveredSpawn === spawn.id
          const isDragging = dragState?.spawnId === spawn.id
          const isDirty = dirty.has(spawn.id)
          const isUncharted = spawn.zone.startsWith('VCTR//') || spawn.zone.startsWith('//VCTR.RDCT//')
          const pinColor = isDirty ? 'yellow' : isUncharted ? 'cyan' : 'green'
          const borderClass = pinColor === 'yellow' ? 'border-m-yellow/50' : pinColor === 'cyan' ? 'border-m-cyan/50' : 'border-m-green/30'
          const bgClass = pinColor === 'yellow' ? 'border-m-yellow bg-m-yellow/30' : pinColor === 'cyan' ? 'border-m-cyan bg-m-cyan/30' : 'border-m-green bg-m-green/15'
          const dotClass = pinColor === 'yellow' ? 'bg-m-yellow' : pinColor === 'cyan' ? 'bg-m-cyan' : 'bg-m-green'
          return (
            <div
              key={spawn.id}
              role="button"
              aria-label={`Spawn point: ${spawn.zone}`}
              className="absolute transform -translate-x-1/2 -translate-y-1/2"
              style={{
                left: `${spawn.x}%`,
                top: `${spawn.y}%`,
                cursor: isDragging ? 'grabbing' : 'grab',
                zIndex: isDragging ? 50 : (isHovered || lockedSpawn === spawn.id) ? 40 : 10,
              }}
              onMouseDown={(e) => onMouseDown(e, spawn)}
              onDoubleClick={(e) => {
                e.stopPropagation()
                setLockedSpawn(spawn.id)
                setRenameValue(spawn.zone)
                setRenamingSpawn(spawn.id)
              }}
              onMouseEnter={() => !dragState && setHoveredSpawn(spawn.id)}
              onMouseLeave={() => !dragState && !lockedSpawn && setHoveredSpawn(null)}
            >
              <motion.div
                className={`absolute rounded-full border ${borderClass}`}
                style={{ width: 28, height: 28, left: -14, top: -14 }}
                animate={resourceMode === 'low' ? { opacity: 0.3, scale: 1 } : { opacity: [0.3, 0.6, 0.3], scale: [1, 1.2, 1] }}
                transition={{ duration: resourceMode === 'low' ? 0 : 2.5, repeat: resourceMode === 'low' ? 0 : Infinity }}
              />
              <div className={`relative w-4 h-4 -ml-2 -mt-2 rounded-full border-2 flex items-center justify-center transition-all ${bgClass} ${isHovered || isDragging || lockedSpawn === spawn.id ? 'scale-150' : ''}`}>
                <div className={`w-1.5 h-1.5 rounded-full ${dotClass}`} />
              </div>

              {/* Tooltip */}
              {(isHovered || isDragging || lockedSpawn === spawn.id) && (() => {
                const loc = currentHeatmap?.locations.find(l => l.location === spawn.zone)
                const survRate = loc?.survival_rate
                return (
                  <div className={`absolute top-full left-1/2 -translate-x-1/2 mt-3 bg-m-black/95 border ${isUncharted ? 'border-m-cyan/40' : 'border-m-green/40'} px-3 py-2 min-w-[140px] z-[100] ${renamingSpawn === spawn.id ? '' : 'pointer-events-none'}`}>
                    {renamingSpawn === spawn.id ? (
                      <form
                        className="pointer-events-auto"
                        onSubmit={(e) => {
                          e.preventDefault()
                          if (!renameValue.trim() || !spawn.dbId) return
                          api.put(`/spawns/rename`, { id: spawn.dbId, spawn_location: renameValue.trim() })
                            .then(() => {
                              setSpawns(prev => prev.map(s => s.id === spawn.id ? { ...s, zone: renameValue.trim() } : s))
                              setRenamingSpawn(null)
                              setLockedSpawn(null)
                              // Refresh heatmap so stats follow the renamed spawn
                              getSpawnHeatmap(variant).then(setHeatmap).catch((e) => console.error('[Maps] refresh heatmap after rename failed:', e))
                            })
                        }}
                      >
                        <input
                          autoFocus
                          value={renameValue}
                          onChange={e => setRenameValue(e.target.value.toUpperCase())}
                          onBlur={() => setRenamingSpawn(null)}
                          onKeyDown={e => e.key === 'Escape' && setRenamingSpawn(null)}
                          className="w-full bg-m-black text-[10px] font-mono text-m-green tracking-[0.15em] font-bold uppercase border border-m-green/40 px-1 py-0.5 focus:outline-none focus:border-m-green"
                          placeholder="ENTER NAME..."
                        />
                      </form>
                    ) : (
                      <p
                        className={`text-[10px] tracking-[0.15em] font-bold uppercase cursor-pointer pointer-events-auto hover:underline ${isUncharted ? 'text-m-cyan' : 'text-m-green'}`}
                        onClick={(e) => {
                          e.stopPropagation()
                          setRenameValue(spawn.zone)
                          setRenamingSpawn(spawn.id)
                        }}
                      >
                        {spawn.zone}
                      </p>
                    )}
                    {spawn.gameCoords && (
                      <p className="text-[10px] font-mono mt-1 text-m-cyan tracking-wide">
                        {spawn.gameCoords[0].toFixed(2)}, {spawn.gameCoords[1].toFixed(2)}
                      </p>
                    )}
                    {isDragging && (
                      <p className="text-[10px] font-mono text-m-yellow mt-1">x: {spawn.x} &nbsp; y: {spawn.y}</p>
                    )}
                    {!isDragging && loc && loc.count > 0 && (() => {
                      const killedBy = loc.killed_by?.length > 0 ? loc.killed_by[loc.killed_by.length - 1] : null
                      return (
                        <div className="mt-1.5 space-y-0.5">
                          <TooltipStat label="SPAWNS" value={`${loc.count}x`} />
                          <TooltipStat label="SURVIVAL" value={survRate != null ? `${survRate}%` : '—'} color={survRate == null ? undefined : survRate >= 50 ? 'green' : 'red'} />
                          <TooltipStat label="WIN STREAK" value={String(survRate == null ? '—' : loc.current_streak ?? '—')}
                            color={(loc.current_streak ?? 0) > 0 ? 'green' : undefined} />
                          <div className="border-t border-m-border/30 my-1 pt-1" />
                          <TooltipStat label="AVG LOOT" value={loc.avg_loot != null ? `$${loc.avg_loot.toLocaleString()}` : '—'} color="yellow" />
                          <TooltipStat label="BEST LOOT" value={loc.best_loot != null ? `$${loc.best_loot.toLocaleString()}` : '—'} color="yellow" />
                          <TooltipStat label="WORST LOOT" value={loc.worst_loot != null ? `$${loc.worst_loot.toLocaleString()}` : '—'} color={loc.worst_loot != null && loc.worst_loot < 0 ? 'red' : undefined} />
                          <div className="border-t border-m-border/30 my-1 pt-1" />
                          <TooltipStat label="PVE KILLS" value={String(loc.pve_kills ?? 0)} color={loc.pve_kills ? 'green' : undefined} />
                          <TooltipStat label="RUNNER KILLS" value={String(loc.runner_kills ?? 0)} color={loc.runner_kills ? 'cyan' : undefined} />
                          <TooltipStat label="DEATHS" value={String(loc.total_deaths ?? 0)} color={loc.total_deaths ? 'red' : undefined} />
                          <TooltipStat label="REVIVES" value={String(loc.total_revives ?? 0)} color={loc.total_revives ? 'green' : undefined} />
                          <div className="border-t border-m-border/30 my-1 pt-1" />
                          <TooltipStat label="WEAPON" value={loc.fav_weapon ?? '—'} />
                          <TooltipStat label="SHELL" value={loc.fav_shell ?? '—'} />
                          {killedBy && (
                            <TooltipStat label="ENEMY" value={killedBy.name} color="red" />
                          )}
                        </div>
                      )
                    })()}
                    {!isDragging && !loc?.count && (
                      <p className="text-[9px] text-m-text-muted mt-1">NO RUN DATA</p>
                    )}
                    {isDirty && (
                      <p className="text-[8px] text-m-yellow mt-1 uppercase tracking-wider">unsaved</p>
                    )}
                  </div>
                )
              })()}
            </div>
          )
        })}

        {/* Save button overlay */}
        {dirty.size > 0 && (
          <div className="absolute bottom-4 left-1/2 -translate-x-1/2 z-50">
            <button
              onClick={saveToDb}
              disabled={saving}
              className="px-6 py-2 bg-m-yellow/20 border border-m-yellow text-m-yellow text-2xs font-bold uppercase tracking-[0.15em] hover:bg-m-yellow/30 transition-colors disabled:opacity-50 backdrop-blur-sm"
            >
              {saving ? 'SAVING...' : `SAVE ${dirty.size} CHANGE${dirty.size > 1 ? 'S' : ''}`}
            </button>
          </div>
        )}
      </div>

      {/* Spawn Points sidebar — absolutely positioned, locked to map height, scrollable */}
      <div className="absolute top-0 bottom-0 right-[-196px] w-[180px] bg-m-card flex flex-col overflow-hidden">
        <div className="px-3 py-2 border-b border-m-border shrink-0">
          <p className="label-tag text-m-green mb-2">SPAWN POINTS</p>
          <div className="border-t border-m-border pt-2 mt-2 -mx-3" />
          <div className="flex gap-[1px]">
            {([['name', 'AZ'], ['surv', 'SRV'], ['loot', 'LT'], ['streak', 'STRK']] as const).map(([key, label]) => (
              <button
                key={key}
                onClick={() => setSpawnSort(key)}
                className={`px-2 py-0.5 text-[8px] tracking-wider transition-all ${
                  spawnSort === key
                    ? 'bg-m-green/15 text-m-green'
                    : 'text-m-text-muted hover:text-m-text'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
        <div className="flex-1 overflow-y-auto min-h-0">
          {spawns.length > 0 ? (
            <div className="divide-y divide-m-border">
              {[...spawns].sort((a, b) => {
                const aLoc = currentHeatmap?.locations.find(l => l.location === a.zone)
                const bLoc = currentHeatmap?.locations.find(l => l.location === b.zone)
                const aStreak = aLoc?.survival_rate != null ? aLoc.current_streak ?? 0 : -1
                const bStreak = bLoc?.survival_rate != null ? bLoc.current_streak ?? 0 : -1
                switch (spawnSort) {
                  case 'name': return a.zone.localeCompare(b.zone)
                  case 'surv': return (bLoc?.survival_rate ?? -1) - (aLoc?.survival_rate ?? -1)
                  case 'loot': return (bLoc?.avg_loot ?? -Infinity) - (aLoc?.avg_loot ?? -Infinity)
                  case 'streak': return bStreak - aStreak
                  default: return 0
                }
              }).map((spawn) => {
                const loc = currentHeatmap?.locations.find(l => l.location === spawn.zone)
                const isUnchartedItem = spawn.zone.startsWith('VCTR//') || spawn.zone.startsWith('//VCTR.RDCT//')
                const survRate = loc?.survival_rate
                return (
                  <div
                    key={spawn.id}
                    className={`px-3 py-2.5 cursor-pointer transition-colors ${
                      hoveredSpawn === spawn.id ? 'bg-m-surface' : ''
                    }`}
                    onMouseEnter={() => setHoveredSpawn(spawn.id)}
                    onMouseLeave={() => setHoveredSpawn(null)}
                  >
                    <p className={`text-2xs uppercase tracking-wider font-bold mb-1.5 ${isUnchartedItem ? 'text-m-cyan' : 'text-m-text'}`}>{spawn.zone}</p>
                    {loc && loc.count > 0 && (() => {
                      const streak = survRate != null ? loc.current_streak : null
                      return (
                        <div className="ml-0 mt-1 space-y-0.5 text-[9px] font-mono">
                          <div className="flex justify-between">
                            <span className="text-m-text-muted">SURVIVE</span>
                            <span className={survRate == null ? 'text-m-text-muted' : survRate >= 50 ? 'text-m-green' : 'text-m-red'}>{survRate != null ? `${survRate}%` : '—'}</span>
                          </div>
                          <div className="flex justify-between">
                            <span className="text-m-text-muted">AVG LOOT</span>
                            <span className="text-m-yellow">{loc.avg_loot != null ? `$${loc.avg_loot.toLocaleString()}` : '—'}</span>
                          </div>
                          <div className="flex justify-between">
                            <span className="text-m-text-muted">STREAK</span>
                            <span className={(streak ?? 0) > 0 ? 'text-m-green' : 'text-m-text-muted'}>{streak ?? '—'}</span>
                          </div>
                        </div>
                      )
                    })()}
                  </div>
                )
              })}
            </div>
          ) : (
            <div className="px-3 py-4">
              <p className="text-2xs text-m-text-muted">NO SPAWNS RECORDED</p>
            </div>
          )}
        </div>
      </div>
      </div>

      {/* Detail Columns — below map */}
      {(
        <div className="grid grid-cols-4 gap-[1px] bg-m-border">
          {/* Favorites */}
          <div className="bg-m-card">
            <div className="px-4 py-2 border-b border-m-border">
              <p className="label-tag text-m-green">FAVORITES</p>
            </div>
            <div className="divide-y divide-m-border">
              <ColStat label="SHELL" value={currentStats?.favorite_shell ?? '—'} />
              <ColStat label="WEAPON" value={currentStats?.favorite_weapon ?? '—'} />
              <ColStat label="BEST SPAWN" value={(() => {
                if (!currentHeatmap?.locations.length) return '—'
                const best = [...currentHeatmap.locations]
                  .filter(l => l.avg_loot != null)
                  .sort((a, b) => b.avg_loot! - a.avg_loot!)[0]
                return best?.location ?? '—'
              })()} />
              <ColStat label="SQUAD MATE" value={currentStats?.favorite_squad_mate ?? '—'} />
            </div>
          </div>

          {/* Economy */}
          <div className="bg-m-card">
            <div className="px-4 py-2 border-b border-m-border">
              <p className="label-tag text-m-green">ECONOMY</p>
            </div>
            <div className="divide-y divide-m-border">
              <ColStat label="TOTAL LOOT" value={currentStats?.known_loot ? `$${currentStats.loot.toLocaleString()}` : '—'} color="yellow" />
              <ColStat label="AVG LOOT/RUN" value={currentStats?.known_loot ? `$${currentStats.avg_loot.toLocaleString()}` : '—'} color="yellow" />
              <ColStat label="BEST RUN" value={currentStats?.best_loot != null ? `$${currentStats.best_loot.toLocaleString()}` : '—'} color="yellow" />
              <ColStat label="WORST RUN" value={currentStats?.worst_loot != null ? `$${currentStats.worst_loot.toLocaleString()}` : '—'} color="red" />
            </div>
          </div>

          {/* Combat */}
          <div className="bg-m-card">
            <div className="px-4 py-2 border-b border-m-border">
              <p className="label-tag text-m-green">COMBAT</p>
            </div>
            <div className="divide-y divide-m-border">
              <ColStat label="PVE KILLS" value={currentStats?.known_pve_kills ? String(currentStats.pve_kills) : '—'} color="green" />
              <ColStat label="RUNNER KILLS" value={currentStats?.known_runner_kills ? String(currentStats.pvp_kills) : '—'} color="cyan" />
              <ColStat label="DEATHS" value={currentStats?.known_deaths ? String(currentStats.deaths) : '—'} color={(currentStats?.deaths ?? 0) > 0 ? 'red' : undefined} />
              <ColStat label="REVIVES" value={currentStats?.known_revives ? String(currentStats.total_revives) : '—'} color="green" />
            </div>
          </div>

          {/* Time */}
          <div className="bg-m-card">
            <div className="px-4 py-2 border-b border-m-border">
              <p className="label-tag text-m-green">TIME</p>
            </div>
            <div className="divide-y divide-m-border">
              <ColStat label="TOTAL TIME" value={currentStats?.known_time ? formatDuration(currentStats.time) : '—'} color="cyan" />
              <ColStat label="AVG TIME" value={currentStats?.known_time ? formatDuration(currentStats.avg_time) : '—'} color="cyan" />
              <ColStat label="LONGEST RUN" value={currentStats?.longest_run != null ? formatDuration(currentStats.longest_run) : '—'} color="cyan" />
              <ColStat label="SHORTEST RUN" value={currentStats?.shortest_run != null ? formatDuration(currentStats.shortest_run) : '—'} />
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

function StatBlock({ label, value, color, accent: _accent }: { label: string; value: string; color?: 'green' | 'red' | 'yellow' | 'cyan'; accent?: boolean }) {
  const c = { green: 'text-m-green', red: 'text-m-red', yellow: 'text-m-yellow', cyan: 'text-m-cyan' }[color as string] ?? 'text-m-text'
  return (
    <div className="bg-m-card p-5">
      <p className="label-tag text-m-text-muted">{label}</p>
      <p className={`text-2xl font-mono font-bold mt-1 ${c}`}>{value}</p>
    </div>
  )
}

function ColStat({ label, value, color }: { label: string; value: string; color?: 'green' | 'red' | 'yellow' | 'cyan' }) {
  const c = color ? { green: 'text-m-green', red: 'text-m-red', yellow: 'text-m-yellow', cyan: 'text-m-cyan' }[color] : 'text-m-text'
  return (
    <div className="flex justify-between items-center px-4 py-2.5">
      <span className="label-tag text-m-text-muted">{label}</span>
      <span className={`text-xs font-mono font-bold ${c}`}>{value}</span>
    </div>
  )
}

function TooltipStat({ label, value, color }: { label: string; value: string; color?: 'green' | 'red' | 'yellow' | 'cyan' }) {
  const c = color === 'green' ? 'text-m-green' : color === 'red' ? 'text-m-red' : color === 'yellow' ? 'text-m-yellow' : color === 'cyan' ? 'text-m-cyan' : 'text-m-text'
  return (
    <div className="flex justify-between gap-4">
      <span className="text-[9px] text-m-text-muted">{label}</span>
      <span className={`text-[9px] font-mono ${c}`}>{value}</span>
    </div>
  )
}
