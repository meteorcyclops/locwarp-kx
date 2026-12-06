// Pause decorative CSS animations while the window is unfocused or hidden.
//
// The route's flowing arrows (stroke-dashoffset) and the position pulse rings
// run forever, so Chromium repaints and re-composites the map at the display
// rate for as long as a route is shown; a long loop kept the GPU process and
// renderer near one full core between them. Chromium only throttles a
// minimized or fully hidden window, not one that is merely behind another app
// or on a second screen, so the app marks itself idle on blur as well.
// Position, progress and text keep updating; only the decoration freezes.

export const IDLE_CLASS = 'app-idle'

interface IdleDocument {
  hidden: boolean
  hasFocus(): boolean
  documentElement: { classList: { toggle(token: string, force?: boolean): boolean } }
  addEventListener(type: string, listener: () => void): void
  removeEventListener(type: string, listener: () => void): void
}

interface IdleWindow {
  addEventListener(type: string, listener: () => void): void
  removeEventListener(type: string, listener: () => void): void
}

export function isAppIdle(doc: Pick<IdleDocument, 'hidden' | 'hasFocus'>): boolean {
  return doc.hidden || !doc.hasFocus()
}

export function installIdleAnimationPause(
  doc: IdleDocument = document,
  win: IdleWindow = window,
): () => void {
  const update = () => {
    doc.documentElement.classList.toggle(IDLE_CLASS, isAppIdle(doc))
  }
  win.addEventListener('focus', update)
  win.addEventListener('blur', update)
  doc.addEventListener('visibilitychange', update)
  update()
  return () => {
    win.removeEventListener('focus', update)
    win.removeEventListener('blur', update)
    doc.removeEventListener('visibilitychange', update)
    doc.documentElement.classList.toggle(IDLE_CLASS, false)
  }
}
