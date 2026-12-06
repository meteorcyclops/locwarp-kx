// Features the player can hide from the navigation.  The mushroom finder is
// hidden by default since 2026-11-03 (unused for weeks); its code and data
// stay in place, and Settings can show it again.

const MUSHROOM_KEY = 'locwarp.settings.showMushroomFinder'
const CHANGED_EVENT = 'locwarp:feature-visibility'

export function isMushroomFinderVisible(): boolean {
  try {
    return localStorage.getItem(MUSHROOM_KEY) === 'true'
  } catch {
    return false
  }
}

export function setMushroomFinderVisible(visible: boolean): void {
  try {
    localStorage.setItem(MUSHROOM_KEY, String(visible))
  } catch { /* storage blocked: the choice lasts for this session only */ }
  window.dispatchEvent(new Event(CHANGED_EVENT))
}

export function onFeatureVisibilityChanged(callback: () => void): () => void {
  window.addEventListener(CHANGED_EVENT, callback)
  return () => window.removeEventListener(CHANGED_EVENT, callback)
}
