const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const test = require('node:test');
const moduleUnderTest = import(pathToFileURL(path.join(__dirname, '../src/utils/idleAnimations.ts')));

function fakeTarget() {
  const listeners = new Map();
  return {
    listeners,
    addEventListener(type, fn) { listeners.set(type, [...(listeners.get(type) || []), fn]); },
    removeEventListener(type, fn) { listeners.set(type, (listeners.get(type) || []).filter((x) => x !== fn)); },
    fire(type) { for (const fn of listeners.get(type) || []) fn(); },
  };
}

function fakeDocument({ hidden = false, focused = true } = {}) {
  const classes = new Set();
  const doc = Object.assign(fakeTarget(), {
    hidden,
    focused,
    hasFocus() { return this.focused; },
    documentElement: {
      classList: {
        toggle(token, force) { force ? classes.add(token) : classes.delete(token); return force; },
      },
    },
  });
  return { doc, classes };
}

test('focused visible window keeps animations running', async () => {
  const { installIdleAnimationPause, IDLE_CLASS } = await moduleUnderTest;
  const { doc, classes } = fakeDocument();
  installIdleAnimationPause(doc, fakeTarget());
  assert.equal(classes.has(IDLE_CLASS), false);
});

test('blur, refocus and hide toggle the idle class', async () => {
  const { installIdleAnimationPause, IDLE_CLASS } = await moduleUnderTest;
  const { doc, classes } = fakeDocument();
  const win = fakeTarget();
  installIdleAnimationPause(doc, win);

  doc.focused = false;
  win.fire('blur');
  assert.equal(classes.has(IDLE_CLASS), true, 'behind another app or on a second screen');

  doc.focused = true;
  win.fire('focus');
  assert.equal(classes.has(IDLE_CLASS), false);

  doc.hidden = true;
  doc.fire('visibilitychange');
  assert.equal(classes.has(IDLE_CLASS), true, 'minimized or hidden');
});

test('a window that starts unfocused is idle at once', async () => {
  const { installIdleAnimationPause, IDLE_CLASS } = await moduleUnderTest;
  const { doc, classes } = fakeDocument({ focused: false });
  installIdleAnimationPause(doc, fakeTarget());
  assert.equal(classes.has(IDLE_CLASS), true);
});

test('cleanup removes listeners and the idle class', async () => {
  const { installIdleAnimationPause, IDLE_CLASS } = await moduleUnderTest;
  const { doc, classes } = fakeDocument({ focused: false });
  const win = fakeTarget();
  const uninstall = installIdleAnimationPause(doc, win);
  uninstall();
  assert.equal(classes.has(IDLE_CLASS), false);
  for (const list of [...win.listeners.values(), ...doc.listeners.values()]) {
    assert.equal(list.length, 0);
  }
});

test('stylesheet pauses every animation, including SVG route arrows, while idle', () => {
  const css = fs.readFileSync(path.join(__dirname, '../src/styles.css'), 'utf8');
  const rule = css.match(/\.app-idle \*,[^{]*\{[^}]*\}/);
  assert.ok(rule, 'idle rule present');
  assert.match(rule[0], /\.app-idle \*::before/);
  assert.match(rule[0], /\.app-idle \*::after/);
  assert.match(rule[0], /animation-play-state:\s*paused\s*!important/);
});

test('entry point installs the pause before rendering', () => {
  const main = fs.readFileSync(path.join(__dirname, '../src/main.tsx'), 'utf8');
  const install = main.indexOf('installIdleAnimationPause()');
  const render = main.indexOf('.render(');
  assert.ok(install > 0 && install < render);
});
