// Decides whether a top-level navigation stays inside the LocWarp UI.
// Dev serves the UI from Vite (any path on that origin is the app); the
// packaged app is one file:// page, so only that exact file is allowed.
function isAppEntryUrl(url, entryUrl) {
  let target
  let entry
  try {
    target = new URL(url)
    entry = new URL(entryUrl)
  } catch {
    return false
  }
  if (target.protocol !== entry.protocol) return false
  if (entry.protocol === 'file:') return target.pathname === entry.pathname
  return target.origin === entry.origin
}

module.exports = { isAppEntryUrl }
