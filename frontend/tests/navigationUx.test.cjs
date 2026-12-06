const test = require('node:test');
const assert = require('node:assert/strict');
const { pathToFileURL } = require('node:url');
const path = require('node:path');
const util = import(pathToFileURL(path.join(__dirname, '../src/utils/navigationUx.ts')));

test('all movement start modes need a connected target', async () => {
  const { navigationStartBlock } = await util;
  for (const mode of ['loop', 'multistop', 'joystick', 'randomwalk', 'goldditto']) {
    assert.equal(navigationStartBlock(mode, 0, true, 10), 'ux.start_disconnected');
  }
});
test('route start requires two points, independent of a stored starting position', async () => {
  const { navigationStartBlock: block } = await util;
  for (const mode of ['loop', 'multistop']) {
    assert.equal(block(mode, 1, true, 1), 'ux.start_waypoints');
    assert.equal(block(mode, 1, false, 2), null);
  }
});
test('relative movement requires a starting position without blocking configured routes', async () => {
  const { navigationStartBlock: block } = await util;
  for (const mode of ['joystick', 'randomwalk']) {
    assert.equal(block(mode, 1, false, 5), 'ux.start_position');
    assert.equal(block(mode, 1, true, 0), null);
  }
  assert.equal(block('goldditto', 1, false, 0), null);
});

test('single-pass walking needs a start, while closed loops and jump routes remain available', async () => {
  const { navigationStartBlock: block } = await util;
  for (const mode of ['loop', 'multistop']) {
    assert.equal(block(mode, 1, false, 2, true), 'ux.start_position');
    assert.equal(block(mode, 1, true, 2, true), null);
    assert.equal(block(mode, 1, false, 2, false), null);
    assert.equal(block(mode, 1, false, 1, false), 'ux.start_waypoints');
  }
});
