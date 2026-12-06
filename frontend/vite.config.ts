import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { fileURLToPath } from 'node:url'
import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'

const frontendDir = fileURLToPath(new URL('.', import.meta.url))

function git(...args: string[]): string | null {
  try {
    return execFileSync('git', args, { cwd: frontendDir, stdio: ['ignore', 'pipe', 'ignore'] })
      .toString().trim()
  } catch {
    return null
  }
}

function localStamp(date: Date): string {
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

// scripts/build-macos.sh passes one commit/time for the whole package so the
// UI stamp matches Info.plist; a bare `npm run build` falls back to git/now.
function buildInfo() {
  const status = git('status', '--porcelain')
  return {
    commit: process.env.LOCWARP_BUILD_COMMIT || git('rev-parse', '--short', 'HEAD'),
    dirty: process.env.LOCWARP_BUILD_DIRTY
      ? process.env.LOCWARP_BUILD_DIRTY === '1'
      : Boolean(status),
    builtAt: process.env.LOCWARP_BUILD_TIME || localStamp(new Date()),
  }
}

// Packaged-UI Content-Security-Policy. Script execution is the part that
// matters: only bundled files plus the exact inline boot script (by hash) may
// run, so injected markup cannot execute code with the preload bridge. Map
// tiles, geocoding and weather stay on https:, the backend on loopback.
// Build-only: the Vite dev server relies on inline HMR scripts.
const BACKEND_HOST = '127.0.0.1:8777'

export function buildContentSecurityPolicy(html: string): string {
  const inlineScripts = [...html.matchAll(/<script\b(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/g)]
  const hashes = inlineScripts.map(
    (match) => `'sha256-${createHash('sha256').update(match[1]).digest('base64')}'`,
  )
  return [
    "default-src 'self'",
    ["script-src 'self'", ...hashes].join(' '),
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' data: https://fonts.gstatic.com",
    `img-src 'self' data: blob: https: http://${BACKEND_HOST}`,
    `connect-src 'self' data: blob: https: http://${BACKEND_HOST} ws://${BACKEND_HOST}`,
    "worker-src 'self' blob:",
    "child-src 'self' blob:",
    "media-src 'self' data: blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'none'",
  ].join('; ')
}

function contentSecurityPolicy(): Plugin {
  return {
    name: 'locwarp-content-security-policy',
    apply: 'build',
    transformIndexHtml: {
      order: 'post',
      handler(html) {
        const meta = `<meta http-equiv="Content-Security-Policy" content="${buildContentSecurityPolicy(html)}" />`
        return html.replace(/<head>/i, `<head>\n    ${meta}`)
      },
    },
  }
}

export default defineConfig(({ command }) => ({
  plugins: [react(), contentSecurityPolicy()],
  base: './',
  server: { port: 5173 },
  define: {
    __LOCWARP_BUILD__: JSON.stringify(
      command === 'build' ? buildInfo() : { commit: null, dirty: false, builtAt: null },
    ),
  },
}))
