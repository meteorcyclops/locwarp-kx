const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const test = require('node:test')

const moduleUnderTest = import(pathToFileURL(path.join(__dirname, '../src/utils/coordinateDetector.ts')))
const helperSource = fs.readFileSync(path.join(__dirname, '../../macos/locwarp-ocr-helper/main.swift'), 'utf8')
const mainSource = fs.readFileSync(path.join(__dirname, '../electron/main.js'), 'utf8')
const controlSource = fs.readFileSync(path.join(__dirname, '../src/components/GpsWatchControl.tsx'), 'utf8')
const typesSource = fs.readFileSync(path.join(__dirname, '../src/types/electron.d.ts'), 'utf8')

test('GPS Watch computes staged P50/P95 from bounded, mergeable samples', async () => {
  const {
    createGpsWatchTelemetry,
    getGpsWatchTelemetryMetrics,
    recordGpsWatchTelemetry,
  } = await moduleUnderTest

  let telemetry = createGpsWatchTelemetry(0)
  telemetry = recordGpsWatchTelemetry(telemetry, {
    atMs: 0,
    capturedFrameCount: 1,
    processedFrameCount: 1,
    latency: {
      sampleId: 'frame:1',
      captureToOcrMs: 40,
      ocrDurationMs: 100,
      parseMs: 2,
    },
  })
  telemetry = recordGpsWatchTelemetry(telemetry, {
    atMs: 20,
    latency: {
      sampleId: 'frame:1',
      deliveryMs: 20,
      endToEndMs: 160,
    },
  })
  for (let index = 2; index <= 4; index += 1) {
    telemetry = recordGpsWatchTelemetry(telemetry, {
      atMs: index * 100,
      capturedFrameCount: index,
      processedFrameCount: index,
      latency: {
        sampleId: `frame:${index}`,
        ocrDurationMs: index * 100,
        parseMs: index,
        deliveryMs: index * 10,
        endToEndMs: index * 100,
      },
    })
  }
  const metrics = getGpsWatchTelemetryMetrics(telemetry)
  assert.equal(metrics.latencySampleCount, 4)
  assert.equal(metrics.ocrLatencyP50Ms, 250)
  assert.equal(metrics.ocrLatencyP95Ms, 385)
  assert.equal(metrics.endToEndLatencyP50Ms, 250)
  assert.equal(metrics.endToEndLatencyP95Ms, 385)

  for (let index = 5; index <= 200; index += 1) {
    telemetry = recordGpsWatchTelemetry(telemetry, {
      atMs: index * 100,
      latency: { sampleId: `frame:${index}`, parseMs: index },
    })
  }
  assert.equal(telemetry.latencySamples.length, 128)
})

test('telemetry rejects invalid latency and preserves unknown values', async () => {
  const { createGpsWatchTelemetry, getGpsWatchTelemetryMetrics, recordGpsWatchTelemetry } = await moduleUnderTest
  let telemetry = createGpsWatchTelemetry(0)
  telemetry = recordGpsWatchTelemetry(telemetry, {
    atMs: 1,
    capturedFrameCount: 3,
    processedFrameCount: 0,
    staleFrameCount: 4,
    latency: {
      sampleId: 'invalid',
      ocrDurationMs: -1,
      deliveryMs: Number.NaN,
    },
  })
  const metrics = getGpsWatchTelemetryMetrics(telemetry)
  assert.equal(metrics.staleFrameCount, 4)
  assert.equal(metrics.ocrLatencyP50Ms, undefined)
  assert.equal(metrics.deliveryLatencyP95Ms, undefined)
})

test('latency percentiles remain unknown until three valid observations exist', async () => {
  const { createGpsWatchTelemetry, getGpsWatchTelemetryMetrics, recordGpsWatchTelemetry } = await moduleUnderTest
  let telemetry = createGpsWatchTelemetry(0)
  for (let index = 1; index <= 2; index += 1) {
    telemetry = recordGpsWatchTelemetry(telemetry, {
      atMs: index,
      latency: { sampleId: `short:${index}`, ocrDurationMs: index * 10 },
    })
  }
  let metrics = getGpsWatchTelemetryMetrics(telemetry)
  assert.equal(metrics.latencySampleCount, 2)
  assert.equal(metrics.ocrLatencyP50Ms, undefined)
  assert.equal(metrics.ocrLatencyP95Ms, undefined)
  telemetry = recordGpsWatchTelemetry(telemetry, {
    atMs: 3,
    latency: { sampleId: 'short:3', ocrDurationMs: 30 },
  })
  metrics = getGpsWatchTelemetryMetrics(telemetry)
  assert.equal(metrics.ocrLatencyP50Ms, 20)
  assert.equal(metrics.ocrLatencyP95Ms, 29)
})

test('helper reports stale-frame, queue and stage timing evidence', () => {
  assert.match(helperSource, /capturedAtUptimeMs/)
  assert.match(helperSource, /staleFrameThresholdMs = 1_500/)
  assert.match(helperSource, /staleFrameCount/)
  assert.match(helperSource, /captureToOcrMs/)
  assert.match(helperSource, /ocrDurationMs/)
  assert.match(helperSource, /captureToResultMs/)
  assert.match(helperSource, /lastCaptureAgeMs/)
  assert.match(helperSource, /lastOcrAgeMs/)
  assert.match(helperSource, /staleFrameSelfTest/)
  assert.match(helperSource, /"staleFrame": staleFramePassed/)
})

test('Electron polls helper health while watching and tears the timer down', () => {
  assert.match(mainSource, /let gpsWatchHealthTimer = null/)
  assert.match(mainSource, /gpsWatchHealthTimer = setInterval/)
  assert.match(mainSource, /writeGpsWatchCommand\(child, \{ command: 'status' \}\)/)
  assert.match(mainSource, /clearInterval\(gpsWatchHealthTimer\)/)
})

test('GPS Watch UI exposes stage percentiles, stale frames and delivery scope', () => {
  assert.match(controlSource, /延 OCR/)
  assert.match(controlSource, /延解析/)
  assert.match(controlSource, /延送/)
  assert.match(controlSource, /延總/)
  assert.match(controlSource, /舊幀/)
  assert.match(controlSource, /P50\/P95/)
  assert.match(controlSource, /formatLatencyPercentiles/)
  assert.match(typesSource, /export interface GpsWatchLatencyTelemetry/)
  assert.match(typesSource, /staleFrameCount\?: number/)
})
