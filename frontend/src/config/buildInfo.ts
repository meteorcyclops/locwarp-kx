// Per-build stamp, so two packages that share the hand-edited version
// (e.g. several builds all labelled kx.26.41) can still be told apart.
// vite.config.ts injects __LOCWARP_BUILD__ at build time from the git
// commit and the build clock; `vite dev` and node tests have no stamp.

export interface BuildInfo {
  commit: string | null
  dirty: boolean
  builtAt: string | null // local time, "YYYY-MM-DD HH:mm"
}

declare const __LOCWARP_BUILD__: BuildInfo | undefined

export const BUILD_INFO: BuildInfo = Object.freeze(
  typeof __LOCWARP_BUILD__ !== 'undefined' && __LOCWARP_BUILD__
    ? __LOCWARP_BUILD__
    : { commit: null, dirty: false, builtAt: null },
)

function shortTime(builtAt: string): string {
  const m = /^\d{4}-(\d{2})-(\d{2})[ T](\d{2}:\d{2})/.exec(builtAt)
  return m ? `${m[1]}/${m[2]} ${m[3]}` : builtAt
}

/** Compact stamp for the status bar, e.g. "10/09 22:20". */
export function formatBuildStamp(info: BuildInfo): string {
  if (!info.builtAt) return 'dev'
  return shortTime(info.builtAt) + (info.dirty ? '*' : '')
}

/** Full stamp for tooltips and diagnostics, e.g. "9539bf6 · 2026-10-09 22:20". */
export function formatBuildDetail(info: BuildInfo): string {
  if (!info.commit && !info.builtAt) return 'dev'
  const commit = info.commit ? info.commit + (info.dirty ? ' (uncommitted changes)' : '') : 'unknown commit'
  return info.builtAt ? `${commit} · ${info.builtAt}` : commit
}
