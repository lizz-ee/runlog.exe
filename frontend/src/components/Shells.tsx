import { useEffect, useState } from 'react'
import { getShellStats } from '../lib/api'
import { scheduledReleaseLabel, useShellCatalog } from '../lib/shellCatalog'
import { useStore } from '../lib/store'
import { formatTime, formatDuration } from '../lib/utils'
import type { ShellStats } from '../lib/types'
import Squad from './Squad'

import triageImg from '../assets/shells/triage.png'
import vandalImg from '../assets/shells/vandal.png'
import reconImg from '../assets/shells/recon.png'
import thiefImg from '../assets/shells/thief.png'
import destroyerImg from '../assets/shells/destroyer.png'
import assassinImg from '../assets/shells/assassin.png'
import sentinelImg from '../assets/shells/sentinel.png'
import rookImg from '../assets/shells/rook.webp'

const SHELL_IMAGES: Record<string, string> = {
  triage: triageImg,
  vandal: vandalImg,
  recon: reconImg,
  thief: thiefImg,
  destroyer: destroyerImg,
  assassin: assassinImg,
  sentinel: sentinelImg,
  rook: rookImg,
}

export default function Shells() {
  const [shells, setShells] = useState<ShellStats[] | null>(null)
  const [statsError, setStatsError] = useState(false)
  const [statsAttempt, setStatsAttempt] = useState(0)
  const [selected, setSelected] = useState<string | null>(null)
  const { profile, error: profileError, retry: retryProfile } = useShellCatalog()

  const lastRunId = useStore(state => state.captureStatus?.last_result?.run_id)
  const doneCount = useStore(state => state.captureStatus?.processing_items?.filter(i => i.status === 'done').length ?? 0)

  useEffect(() => {
    let current = true
    setStatsError(false)
    getShellStats().then((data) => {
      if (current) setShells(data)
    }).catch(() => {
      if (current) setStatsError(true)
    })
    return () => { current = false }
  }, [lastRunId, doneCount, statsAttempt])

  // The backend returns recorded shells in score order, including historical names.
  const shellMap = new Map((shells ?? []).map(shell => [shell.runner_name.toLowerCase(), shell]))
  const profileNames = new Map((profile?.shells ?? []).map(name => [name.toLowerCase(), name]))
  const orderedNames = [...new Set([...shellMap.keys(), ...profileNames.keys()])]
  const activeName = selected && orderedNames.includes(selected) ? selected : orderedNames[0]
  const selectedShell = shellMap.get(activeName)

  return (
    <div className="max-w-7xl mx-auto space-y-4">
      {/* Header */}
      <div>
        <p className="label-tag text-m-green">SYSTEM // NEURAL.LINK</p>
        <h2 className="text-xl font-display font-black tracking-wider text-m-text mt-1">
          SHELLS
        </h2>
      </div>

      {/* Shell cards */}
      {profileError && <button onClick={retryProfile} className="text-xs text-m-cyan">Could not load the shell catalog. Retry</button>}
      {statsError && <button onClick={() => setStatsAttempt(value => value + 1)} className="text-xs text-m-cyan">Could not load shell statistics. Retry</button>}
      {!profile && !profileError && <p role="status" className="text-xs text-m-text-muted">Loading shell catalog…</p>}
      <div className="grid grid-cols-[repeat(auto-fill,minmax(7rem,1fr))] gap-3">
        {orderedNames.map((key, index) => {
          const shell = shellMap.get(key)
          const name = profileNames.get(key) ?? shell?.runner_name ?? key

          return (
            <ShellCard
              key={key}
              name={name}
              img={SHELL_IMAGES[key] ?? null}
              runs={shell?.runs ?? (shells ? 0 : null)}
              survivalRate={shell?.known_outcomes ? shell.survival_rate : null}
              release={scheduledReleaseLabel(profile?.shell_release_dates?.[name])}
              isSelected={activeName === key}
              rank={shell ? index + 1 : 0}
              onClick={() => setSelected(key)}
            />
          )
        })}
      </div>

      {/* Selected shell stats */}
      {shells && activeName && !selectedShell && <p className="text-xs text-m-text-muted">No runs recorded with {profileNames.get(activeName)}.</p>}
      {selectedShell && (
        <>
          {/* Hero stats */}
          <div className="grid grid-cols-5 gap-[1px] bg-m-border">
            <StatBlock label="RUNS" value={String(selectedShell.runs)} accent />
            <StatBlock
              label="SURVIVAL RATE"
              value={selectedShell.known_outcomes ? `${selectedShell.survival_rate}%` : '—'}
              color={selectedShell.known_outcomes ? (selectedShell.survival_rate >= 50 ? 'green' : 'red') : undefined}
            />
            <StatBlock
              label="K/D"
              value={selectedShell.known_kd_samples ? selectedShell.kd.toFixed(2) : '—'}
              color={selectedShell.known_kd_samples ? (selectedShell.kd >= 1 ? 'green' : 'red') : undefined}
            />
            <StatBlock
              label="AVG LOOT"
              value={selectedShell.known_loot ? `$${selectedShell.avg_loot.toLocaleString()}` : '—'}
              color={selectedShell.known_loot ? 'yellow' : undefined}
            />
            <StatBlock
              label="TOTAL TIME"
              value={selectedShell.known_time ? formatDuration(selectedShell.time) : '—'}
              color={selectedShell.known_time ? 'cyan' : undefined}
            />
          </div>

          {/* Detail columns */}
          <div className="grid grid-cols-3 gap-[1px] bg-m-border">
            {/* Combat */}
            <div className="bg-m-card">
              <div className="px-4 py-2 border-b border-m-border">
                <p className="label-tag text-m-green">COMBAT</p>
              </div>
              <div className="divide-y divide-m-border">
                <ColStat label="PVE KILLS" value={selectedShell.known_pve_kills ? String(selectedShell.pve_kills) : '—'} color={selectedShell.pve_kills > 0 ? 'green' : undefined} />
                <ColStat label="RUNNER KILLS" value={selectedShell.known_runner_kills ? String(selectedShell.pvp_kills) : '—'} color={selectedShell.pvp_kills > 0 ? 'cyan' : undefined} />
                <ColStat label="DEATHS" value={selectedShell.known_deaths ? String(selectedShell.deaths) : '—'} color={selectedShell.deaths > 0 ? 'red' : undefined} />
                <ColStat label="REVIVES" value={selectedShell.known_revives ? String(selectedShell.revives) : '—'} color={selectedShell.revives > 0 ? 'green' : undefined} />
              </div>
            </div>

            {/* Economy */}
            <div className="bg-m-card">
              <div className="px-4 py-2 border-b border-m-border">
                <p className="label-tag text-m-green">ECONOMY</p>
              </div>
              <div className="divide-y divide-m-border">
                <ColStat label="TOTAL LOOT" value={selectedShell.known_loot ? `$${selectedShell.loot.toLocaleString()}` : '—'} color={selectedShell.loot > 0 ? 'yellow' : undefined} />
                <ColStat label="AVG LOOT/RUN" value={selectedShell.known_loot ? `$${selectedShell.avg_loot.toLocaleString()}` : '—'} color={selectedShell.avg_loot > 0 ? 'yellow' : undefined} />
                <ColStat label="EXFILTRATED" value={selectedShell.known_outcomes ? String(selectedShell.survived) : '—'} color={selectedShell.survived > 0 ? 'green' : undefined} />
              </div>
            </div>

            {/* Info */}
            <div className="bg-m-card">
              <div className="px-4 py-2 border-b border-m-border">
                <p className="label-tag text-m-green">OPERATIONS</p>
              </div>
              <div className="divide-y divide-m-border">
                <ColStat label="FAVORITE WEAPON" value={selectedShell.favorite_weapon ?? '—'} />
                <ColStat label="AVG RUN TIME" value={selectedShell.known_time ? formatTime(selectedShell.avg_time) : '—'} color={selectedShell.avg_time > 0 ? 'cyan' : undefined} />
                <ColStat label="TOTAL TIME" value={selectedShell.known_time ? formatDuration(selectedShell.time) : '—'} color={selectedShell.time > 0 ? 'cyan' : undefined} />
              </div>
            </div>
          </div>
        </>
      )}

      {/* Runners section */}
      <div className="mt-4">
        <Squad />
      </div>
    </div>
  )
}

/* ── Shell Card with cyberpunk treatment ── */

function ShellCard({ name, img, runs, survivalRate, release, isSelected, rank, onClick }: {
  name: string; img: string | null; runs: number | null; survivalRate: number | null
  release?: string; isSelected: boolean; rank: number; onClick: () => void
}) {
  const [hovered, setHovered] = useState(false)
  const active = isSelected || hovered
  const hasData = runs !== null && runs > 0

  return (
    <button
      type="button"
      aria-pressed={isSelected}
      onClick={onClick}
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
      className="relative aspect-[3/4] group focus-visible:outline focus-visible:outline-2 focus-visible:outline-m-green overflow-hidden"
    >
      {/* Shell image */}
      <div aria-hidden="true" className="absolute inset-0">
        {img ? (
          <img src={img} alt="" className={`w-full h-full object-cover transition-all duration-300 ${
            isSelected ? 'brightness-110' : hasData ? 'brightness-[0.6] group-hover:brightness-90' : 'brightness-[0.3] grayscale-[50%] group-hover:brightness-[0.4] group-hover:grayscale-0'
          }`} />
        ) : (
          <div className="h-full bg-gradient-to-br from-[#364637] via-m-card to-black" />
        )}
      </div>

      {/* Gradient overlay */}
      <div className="absolute inset-0 bg-gradient-to-t from-black/95 via-black/40 to-black/10 z-[1]" />

      {/* Corner brackets */}
      <div className={`absolute top-1.5 left-1.5 w-3 h-3 border-l border-t z-[3] transition-colors duration-300 ${
        active ? 'border-[#c8ff00]/60' : 'border-[#c8ff00]/10'
      }`} />
      <div className={`absolute top-1.5 right-1.5 w-3 h-3 border-r border-t z-[3] transition-colors duration-300 ${
        active ? 'border-[#c8ff00]/60' : 'border-[#c8ff00]/10'
      }`} />
      <div className={`absolute bottom-1.5 left-1.5 w-3 h-3 border-l border-b z-[3] transition-colors duration-300 ${
        active ? 'border-[#c8ff00]/60' : 'border-[#c8ff00]/10'
      }`} />
      <div className={`absolute bottom-1.5 right-1.5 w-3 h-3 border-r border-b z-[3] transition-colors duration-300 ${
        active ? 'border-[#c8ff00]/60' : 'border-[#c8ff00]/10'
      }`} />

      {/* Selected top bar with glow */}
      {isSelected && (
        <div className="absolute top-0 left-0 right-0 h-[2px] bg-[#c8ff00] shadow-[0_0_8px_rgba(200,255,0,0.5)] z-[4]" />
      )}

      {/* Rank badge */}
      {rank > 0 && !release && (
        <span className={`absolute top-2.5 right-3 text-lg font-display font-black z-[3] transition-colors duration-300 ${
          isSelected ? 'text-[#c8ff00]/25' : 'text-m-text-muted/10'
        }`}>
          {String(rank).padStart(2, '0')}
        </span>
      )}

      {/* Content overlay */}
      <div className="absolute inset-0 z-[3] flex flex-col p-3">
        {/* Status dot */}
        <div className="flex items-center gap-1.5">
          <div className={`w-1 h-1 rounded-full transition-all duration-300 ${
            isSelected
              ? 'bg-[#c8ff00] shadow-[0_0_6px_rgba(200,255,0,0.8)]'
              : survivalRate !== null ? (survivalRate >= 50 ? 'bg-[#c8ff00]/30' : 'bg-red-500/30') : 'bg-m-text-muted/20'
          }`} />
          {release && <span className="text-[10px] leading-tight font-mono text-m-text">{release}</span>}
        </div>

        <div className="flex-1 min-h-0 grid place-items-center overflow-hidden">
          {!img && <span aria-hidden="true" className="font-display text-4xl leading-none font-black text-m-green/60">{name[0]?.toUpperCase()}</span>}
        </div>

        {/* Divider */}
        <div className={`w-full h-px mb-2 transition-all duration-300 ${
          active
            ? 'bg-gradient-to-r from-transparent via-[#c8ff00]/40 to-transparent'
            : 'bg-gradient-to-r from-transparent via-[#c8ff00]/10 to-transparent'
        }`} />

        {/* Name */}
        <p className={`text-xs tracking-[0.15em] font-bold uppercase transition-all duration-300 ${
          isSelected
            ? 'text-[#c8ff00] drop-shadow-[0_0_8px_rgba(200,255,0,0.3)] animate-rgb-split'
            : 'text-m-text group-hover:text-[#c8ff00]/80'
        }`}>
          {name}
        </p>

        {/* Stats */}
        <div className="flex gap-3 mt-1">
          <span className="text-[8px] font-mono text-m-text-muted">
            {runs === null ? '—' : runs} RUNS
          </span>
          {survivalRate !== null && (
            <span className={`text-[8px] font-mono ${
              survivalRate >= 50 ? 'text-[#c8ff00]' : 'text-red-400'
            }`}>
              {survivalRate}%
            </span>
          )}
        </div>

        {/* Survival micro bar */}
        <div className="w-full h-[3px] bg-[#ffffff05] rounded-full overflow-hidden mt-1.5">
          <div
            className={`h-full rounded-full transition-all duration-500 ${
              survivalRate !== null && survivalRate < 50 ? 'bg-red-400/40' : 'bg-[#c8ff00]/40'
            }`}
            style={{ width: `${survivalRate ?? 0}%` }}
          />
        </div>
      </div>

      {/* Outer border */}
      <div className={`absolute inset-0 border z-[4] transition-all duration-300 pointer-events-none ${
        isSelected
          ? 'border-[#c8ff00]/30'
          : 'border-m-border/30 group-hover:border-[#c8ff00]/20'
      }`} />
    </button>
  )
}

/* ── Shared stat components ── */

function StatBlock({ label, value, color, accent: _accent }: {
  label: string; value: string; color?: 'green' | 'red' | 'yellow' | 'cyan'; accent?: boolean
}) {
  const colorClass = { green: 'text-m-green', red: 'text-m-red', yellow: 'text-m-yellow', cyan: 'text-m-cyan' }[color as string] ?? 'text-m-text'
  return (
    <div className="bg-m-card p-5">
      <p className="label-tag text-m-text-muted">{label}</p>
      <p className={`text-2xl font-mono font-bold mt-1 ${colorClass}`}>{value}</p>
    </div>
  )
}

function ColStat({ label, value, color }: {
  label: string; value: string; color?: 'green' | 'red' | 'yellow' | 'cyan'
}) {
  const c = color ? { green: 'text-m-green', red: 'text-m-red', yellow: 'text-m-yellow', cyan: 'text-m-cyan' }[color] : 'text-m-text'
  return (
    <div className="flex justify-between items-center px-4 py-2.5">
      <span className="label-tag text-m-text-muted">{label}</span>
      <span className={`text-xs font-mono font-bold ${c}`}>{value}</span>
    </div>
  )
}
