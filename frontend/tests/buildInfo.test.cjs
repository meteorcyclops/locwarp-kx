const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const test = require('node:test');
const moduleUnderTest = import(pathToFileURL(path.join(__dirname, '../src/config/buildInfo.ts')));

test('unstamped dev and test runs say dev', async () => {
  const { BUILD_INFO, formatBuildStamp, formatBuildDetail } = await moduleUnderTest;
  assert.deepEqual(BUILD_INFO, { commit: null, dirty: false, builtAt: null });
  assert.equal(formatBuildStamp(BUILD_INFO), 'dev');
  assert.equal(formatBuildDetail(BUILD_INFO), 'dev');
});

test('status bar stamp is the short build time', async () => {
  const { formatBuildStamp } = await moduleUnderTest;
  const info = { commit: '9539bf6', dirty: false, builtAt: '2026-10-09 22:20' };
  assert.equal(formatBuildStamp(info), '10/09 22:20');
  assert.equal(formatBuildStamp({ ...info, dirty: true }), '10/09 22:20*');
});

test('detail names the commit, uncommitted changes and full time', async () => {
  const { formatBuildDetail } = await moduleUnderTest;
  const info = { commit: '9539bf6', dirty: false, builtAt: '2026-10-09 22:20' };
  assert.equal(formatBuildDetail(info), '9539bf6 · 2026-10-09 22:20');
  assert.equal(formatBuildDetail({ ...info, dirty: true }),
    '9539bf6 (uncommitted changes) · 2026-10-09 22:20');
  assert.equal(formatBuildDetail({ ...info, builtAt: null }), '9539bf6');
});
