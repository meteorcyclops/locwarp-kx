const assert = require('node:assert/strict')
const test = require('node:test')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')
const { stripTypeScriptTypes } = require('node:module')

const root = path.join(__dirname, '..')
const source = fs.readFileSync(path.join(root, 'src/services/mushroomQuickStart.ts'), 'utf8')

function load() {
  const context = { AbortController, AbortSignal, console, setTimeout, clearTimeout }
  const transformed = stripTypeScriptTypes(source, { mode: 'transform' })
    .replace(/^import .*$/mg, '')
    .replace(/export /g, '')
  vm.runInNewContext(`${transformed}; this.quickStart = quickStart; this.parseSearchOrigin = parseSearchOrigin; this.originBounds = originBounds`, context)
  return context
}

function status({ running = false, operation_busy = false, calibrated = ['PHONE-A'], live = true, plan = null } = {}) {
  return {
    state: running ? 'starting' : 'idle', reason: 'fixture', running, operation_busy,
    session_id: null, device_udid: null, dry_run: false, results: [], plan,
    visited_count: 0, found_count: 0, unknown_count: 0, current_point: null,
    capabilities: {
      offline_ocr: true, phone_observation: true, live_traversal_enabled: live,
      calibrated_devices: calibrated,
    },
  }
}

function makeApi({
  initial = status(),
  final,
  cities = [],
  previewPlan = { plan_id: 'plan-1' },
  startResult = status({ plan: previewPlan }),
  onCities,
  onPreview,
  onStart,
} = {}) {
  if (final === undefined) final = status({ plan: previewPlan })
  const calls = { status: [], cities: [], preview: [], start: [] }
  let statusCount = 0
  return {
    calls,
    api: {
      status: async (signal) => {
        calls.status.push(signal)
        statusCount += 1
        return statusCount === 1 ? initial : final
      },
      cities: async (bounds) => {
        calls.cities.push(bounds)
        if (onCities) return onCities(bounds)
        return { cities }
      },
      preview: async (seeds, options) => {
        calls.preview.push({ seeds, options })
        if (onPreview) return onPreview(seeds, options)
        return previewPlan
      },
      start: async (body) => {
        calls.start.push(body)
        if (onStart) return onStart(body)
        return startResult
      },
    },
  }
}

test('parseSearchOrigin accepts comma, full-width comma, and whitespace delimiters', () => {
  const c = load()
  assert.deepEqual({ ...c.parseSearchOrigin('25.03,121.56') }, { lat: 25.03, lng: 121.56 })
  assert.deepEqual({ ...c.parseSearchOrigin(' 25.03， 121.56 ') }, { lat: 25.03, lng: 121.56 })
  assert.deepEqual({ ...c.parseSearchOrigin('+25.03\t+121.56') }, { lat: 25.03, lng: 121.56 })
})

for (const text of ['', '25.03', '25.03,121.56,1', '25.03,,121.56', ',25.03,121.56', '25.03,121.56,', '25.03, ,121.56', '25.03,NaN', '25.03,Infinity', '0x19,121.56', '1e1,121.56', '91,121.56', '25.03,181']) {
  test(`parseSearchOrigin rejects ${JSON.stringify(text)}`, () => {
    assert.throws(() => load().parseSearchOrigin(text), /origin_(?:format|range)_invalid/)
  })
}

test('originBounds stays inside a non-wrapping backend box', () => {
  const c = load()
  const bounds = c.originBounds({ lat: 25.03, lng: 121.56 })
  assert.ok(bounds.south < 25.03 && bounds.north > 25.03)
  assert.ok(bounds.west < 121.56 && bounds.east > 121.56)
  assert.ok(bounds.south >= -90 && bounds.north <= 90)
  assert.ok(bounds.west >= -180 && bounds.east <= 180)
  assert.throws(() => c.originBounds({ lat: 25, lng: 179.99 }), /bounds_(?:wrap|too_large)_invalid|bounds_wrap_invalid/)
  assert.throws(() => c.originBounds({ lat: 89.99, lng: 0 }, 10), /bounds_(?:wrap|pole)_invalid|bounds_wrap_invalid/)
  assert.throws(() => c.originBounds({ lat: 25, lng: 121 }, 101), /radius_invalid/)
})

test('confirmation is a single gate and false does not call the injected API', async () => {
  const c = load()
  const fixture = makeApi()
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: false }), /confirmation_required/)
  assert.deepEqual(fixture.calls, { status: [], cities: [], preview: [], start: [] })
})

test('busy, unavailable, and uncalibrated status fail before city discovery', async () => {
  const c = load()
  for (const [label, first, expected] of [
    ['running', status({ running: true }), /mushroom_busy/],
    ['operation busy', status({ operation_busy: true }), /mushroom_busy/],
    ['not calibrated', status({ calibrated: ['OTHER'] }), /device_not_calibrated/],
    ['live traversal disabled', status({ live: false }), /live_traversal_unavailable/],
  ]) {
    await test.test(label, async () => {
      const fixture = makeApi({ initial: first })
      await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, searchMode: label === 'running' || label === 'operation busy' ? 'radar' : 'verified', confirmed: true }), expected)
      assert.equal(fixture.calls.cities.length, 0)
      assert.equal(fixture.calls.preview.length, 0)
      assert.equal(fixture.calls.start.length, 0)
    })
  }
})

test('radar mode skips calibration but still requires its read-only channel contract', async () => {
  const c = load()
  const initial = status({ calibrated: [], live: false })
  initial.capabilities.managed_controller = true
  initial.capabilities.live_channel_available = true
  const final = status({ calibrated: [], live: false, plan: { plan_id: 'plan-1' } })
  final.capabilities.managed_controller = true
  final.capabilities.live_channel_available = true
  const fixture = makeApi({ initial, final })
  await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, searchMode: 'radar', confirmed: true })
  assert.equal(fixture.calls.start.length, 1)
  assert.equal(fixture.calls.start[0].search_mode, 'radar')
})

test('radar mode fails closed when an explicit read-only capability is unavailable', async () => {
  const c = load()
  for (const [field, expected] of [
    ['phone_observation', /phone_observation_unavailable/],
    ['offline_ocr', /ocr_unavailable/],
    ['managed_controller', /managed_controller_unavailable/],
    ['live_channel_available', /live_channel_unavailable/],
  ]) {
    const initial = status({ calibrated: [], live: false })
    initial.capabilities.managed_controller = true
    initial.capabilities.live_channel_available = true
    initial.capabilities[field] = false
    const fixture = makeApi({ initial })
    await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, searchMode: 'radar', confirmed: true }), expected)
    assert.equal(fixture.calls.cities.length, 0)
    assert.equal(fixture.calls.start.length, 0)
  }
})

test('invalid search mode is rejected before status or any discovery request', async () => {
  const c = load()
  const fixture = makeApi()
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, searchMode: 'legacy', confirmed: true }), /search_mode_invalid/)
  assert.deepEqual(fixture.calls, { status: [], cities: [], preview: [], start: [] })
})

test('a status without an explicit running boolean is not treated as idle', async () => {
  const c = load()
  const incomplete = status()
  delete incomplete.running
  const fixture = makeApi({ initial: incomplete })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true }), /status_invalid/)
  assert.equal(fixture.calls.cities.length, 0)
})

test('calibration target matching is exact but case-insensitive', async () => {
  const c = load()
  const pass = makeApi({ initial: status({ calibrated: ['phone-a'] }) })
  await c.quickStart({ api: pass.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, searchMode: 'verified', confirmed: true })
  assert.equal(pass.calls.start.length, 1)

  const fail = makeApi({ initial: status({ calibrated: ['phone-ab'] }) })
  await assert.rejects(c.quickStart({ api: fail.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, searchMode: 'verified', confirmed: true }), /device_not_calibrated/)
  assert.equal(fail.calls.cities.length, 0)
})

test('cities are deduplicated, sorted by distance, and origin is first', async () => {
  const c = load()
  const fixture = makeApi({
    cities: [
      { name: 'far', lat: 25.08, lng: 121 },
      { name: 'outside-radius', lat: 25.2, lng: 121 },
      { name: 'near', lat: 25.01, lng: 121 },
      { name: 'duplicate-coordinate', lat: 25.01, lng: 121 },
      { name: 'origin-copy', lat: 25, lng: 121 },
      { name: 'middle', lat: 25.03, lng: 121 },
    ],
  })
  await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true })
  const seeds = fixture.calls.preview[0].seeds
  assert.deepEqual(JSON.parse(JSON.stringify(seeds.map((item) => item.name))), ['搜尋起點', 'near', 'middle', 'far'])
  assert.deepEqual(JSON.parse(JSON.stringify(seeds.map((item) => [item.lat, item.lng]))), [[25, 121], [25.01, 121], [25.03, 121], [25.08, 121]])
})

test('OSM built-up prior is preferred deterministically and stripped before backend preview', async () => {
  const c = load()
  const fixture = makeApi({
    cities: [
      { name: 'near rural', lat: 25.005, lng: 121, urban_prior_score: 0 },
      { name: 'far urban', lat: 25.05, lng: 121, urban_prior_score: 80 },
      { name: 'near urban', lat: 25.01, lng: 121, urban_prior_score: 80 },
    ],
  })
  await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true })
  const seeds = fixture.calls.preview[0].seeds
  assert.deepEqual(JSON.parse(JSON.stringify(seeds.map((item) => item.name))), [
    '搜尋起點', 'near urban', 'far urban', 'near rural',
  ])
  assert.ok(seeds.every((item) => Object.keys(item).sort().join(',') === 'lat,lng,name'))
})

test('spatial dedupe removes a 4m origin copy, keeps the 250m boundary, and compares seeds with each other', async () => {
  const c = load()
  const origin = { lat: 45.208268, lng: 11.651859 }
  const dueNorth = (metres) => ({ lat: origin.lat + (metres / 1000 / 6371.0088) * 180 / Math.PI, lng: origin.lng })
  const seedA = dueNorth(600)
  const seedOverlap = { lat: seedA.lat + (4 / 1000 / 6371.0088) * 180 / Math.PI, lng: seedA.lng }
  const boundary = dueNorth(250)
  const normal = dueNorth(1200)
  const fixture = makeApi({ cities: [
    { name: '4m OSM copy', lat: 45.208231, lng: 11.651869 },
    { name: 'seed A', ...seedA },
    { name: 'overlaps seed A', ...seedOverlap },
    { name: '250m boundary', ...boundary },
    { name: 'normal distance', ...normal },
  ] })

  await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin, confirmed: true })
  const seeds = fixture.calls.preview[0].seeds
  assert.deepEqual(JSON.parse(JSON.stringify(seeds.map((item) => item.name))), [
    '搜尋起點', '250m boundary', 'seed A', 'normal distance',
  ])
  assert.equal(seeds[0].lat, origin.lat)
  assert.equal(seeds[0].lng, origin.lng)
})

test('an empty city response still previews the origin seed and reports the stage', async () => {
  const c = load()
  const stages = []
  const fixture = makeApi({ cities: [] })
  await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true, onStage: (value) => stages.push(value) })
  assert.deepEqual(JSON.parse(JSON.stringify(fixture.calls.preview[0].seeds)), [{ name: '搜尋起點', lat: 25, lng: 121 }])
  assert.ok(stages.includes('cities-empty-use-origin'))
})

test('an oversized city response is bounded before preview', async () => {
  const c = load()
  const fixture = makeApi({ cities: Array.from({ length: 101 }, (_, index) => ({ name: `city-${index}`, lat: 25, lng: 121 + index / 10000 })) })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true }), /cities_response_too_large/)
  assert.equal(fixture.calls.preview.length, 0)
  assert.equal(fixture.calls.start.length, 0)
})

test('quickStart starts exactly once with the closed live request body', async () => {
  const c = load()
  const fixture = makeApi({ final: status({ plan: { plan_id: 'plan-1' } }) })
  const result = await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, maxPoints: 7, minutes: 4, confirmed: true })
  assert.equal(fixture.calls.start.length, 1)
  assert.deepEqual({ ...fixture.calls.start[0] }, {
    plan_id: 'plan-1', udid: 'PHONE-A', dry_run: false, confirmed: true,
    acknowledge_gps_risk: true, settle_seconds: 5, max_unknown_streak: 8,
    search_mode: 'radar',
  })
  assert.equal(result.plan.plan_id, 'plan-1')
  assert.equal(fixture.calls.preview[0].options.max_points, 7)
  assert.equal(fixture.calls.preview[0].options.max_duration_seconds, 240)
})

test('pre-start failures and cancellation do not report a dispatched device start', async () => {
  const c = load()
  for (const fixture of [
    makeApi({ initial: null }),
    makeApi({ onCities: () => { throw Error('HTTP 503') } }),
    makeApi({ onPreview: () => { throw Error('TimeoutError') } }),
    makeApi({ final: status({ running: true }) }),
  ]) {
    let dispatched = 0
    await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true, onStartDispatched: () => dispatched++ }))
    assert.equal(dispatched, 0)
    assert.equal(fixture.calls.start.length, 0)
  }
  const controller = new AbortController()
  const fixture = makeApi()
  let dispatched = 0
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true, signal: controller.signal,
    onStage: value => { if (value === 'start') controller.abort() }, onStartDispatched: () => dispatched++ }))
  assert.equal(dispatched, 0)
  assert.equal(fixture.calls.start.length, 0)
})

test('uncertain start reports dispatch exactly once and never retries', async () => {
  const c = load()
  let dispatched = 0
  const fixture = makeApi({ onStart: () => { assert.equal(dispatched, 1); throw Error('delivery uncertain') } })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true, onStartDispatched: () => dispatched++ }), /delivery uncertain/)
  assert.equal(dispatched, 1)
  assert.equal(fixture.calls.start.length, 1)
})

test('quickStart defaults to the 30-minute, 100-point, 100-city bounded search', async () => {
  const c = load()
  const fixture = makeApi()
  await c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true })
  assert.equal(fixture.calls.preview[0].options.max_cities, 100)
  assert.equal(fixture.calls.preview[0].options.max_points, 100)
  assert.equal(fixture.calls.preview[0].options.max_duration_seconds, 30 * 60)
})

test('city failure is surfaced without fallback preview or start', async () => {
  const c = load()
  const fixture = makeApi({ onCities: async () => { throw new Error('city_provider_unavailable') } })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true }), /city_provider_unavailable/)
  assert.equal(fixture.calls.preview.length, 0)
  assert.equal(fixture.calls.start.length, 0)
})

test('cancellation after discovery prevents preview and start', async () => {
  const c = load()
  const controller = new AbortController()
  const fixture = makeApi({ onCities: async () => { controller.abort(); return { cities: [] } } })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true, signal: controller.signal }), /Abort|取消/)
  assert.equal(fixture.calls.preview.length, 0)
  assert.equal(fixture.calls.start.length, 0)
})

test('cancellation from a stage callback prevents that stage request', async () => {
  const c = load()
  const controller = new AbortController()
  const fixture = makeApi()
  await assert.rejects(c.quickStart({
    api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true,
    signal: controller.signal, onStage: (value) => { if (value === 'cities') controller.abort() },
  }), /Abort|取消/)
  assert.equal(fixture.calls.status.length, 1)
  assert.equal(fixture.calls.cities.length, 0)
  assert.equal(fixture.calls.preview.length, 0)
  assert.equal(fixture.calls.start.length, 0)
})

test('an error in preview never retries or starts', async () => {
  const c = load()
  const fixture = makeApi({ onPreview: async () => { throw new Error('plan_preview_failed') } })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true }), /plan_preview_failed/)
  assert.equal(fixture.calls.preview.length, 1)
  assert.equal(fixture.calls.start.length, 0)
})

test('a replaced preview plan is rejected before start', async () => {
  const c = load()
  const fixture = makeApi({ final: status({ plan: { plan_id: 'plan-replaced' } }) })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true }), /plan_changed/)
  assert.equal(fixture.calls.status.length, 2)
  assert.equal(fixture.calls.start.length, 0)
})

test('a preview whose first point is no longer the origin is rejected before start', async () => {
  const c = load()
  const fixture = makeApi({ previewPlan: { plan_id: 'plan-1', points: [{ id: 'wrong', lat: 25.1, lng: 121 }] } })
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true }), /plan_changed/)
  assert.equal(fixture.calls.start.length, 0)
})

test('invalid numeric limits are closed before any status call', async () => {
  const c = load()
  for (const options of [
    { maxPoints: 0 }, { maxPoints: 1.5 }, { maxPoints: Infinity },
    { minutes: 0 }, { minutes: 1.5 }, { minutes: NaN }, { radiusKm: 0 },
  ]) {
    const fixture = makeApi()
    await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 }, confirmed: true, ...options }))
    assert.equal(fixture.calls.status.length, 0)
  }
})

test('selection changed during preparation never dispatches the confirmed old phone', async () => {
  const c = load(), fixture = makeApi()
  let selected = true, dispatched = 0
  await assert.rejects(c.quickStart({ api: fixture.api, udid: 'PHONE-A', origin: { lat: 25, lng: 121 },
    confirmed: true, stillSelected: () => selected,
    onStage: stage => { if (stage === 'status-recheck') selected = false },
    onStartDispatched: () => dispatched++ }), /selected_device_changed/)
  assert.equal(fixture.calls.start.length, 0)
  assert.equal(dispatched, 0)
})
