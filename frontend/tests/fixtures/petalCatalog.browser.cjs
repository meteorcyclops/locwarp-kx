// Isolated UI acceptance: run after starting Vite on 127.0.0.1:5187.
// Uses a fresh headless Chrome profile; the fixture replaces every API fetch.
const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')

async function main() {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'petal-catalog-ui-'))
  const browser = spawn('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', [
    '--headless=new', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--disable-sync', '--disable-gpu', '--remote-debugging-port=0', `--user-data-dir=${directory}/profile`, 'about:blank',
  ], { stdio: ['ignore', 'ignore', 'pipe'] })
  let socket
  try {
    const endpoint = await new Promise((resolve, reject) => {
      let output = ''
      const timeout = setTimeout(() => reject(new Error('Chrome startup timed out')), 10000)
      browser.stderr.on('data', (data) => {
        output += data.toString()
        const match = output.match(/DevTools listening on (ws:\/\/[^\s]+)/)
        if (match) { clearTimeout(timeout); resolve(match[1]) }
      })
      browser.once('error', reject)
    })
    socket = new WebSocket(endpoint)
    await new Promise((resolve, reject) => { socket.addEventListener('open', resolve); socket.addEventListener('error', reject) })
    let sequence = 0
    const pending = new Map()
    socket.addEventListener('message', ({ data }) => {
      const message = JSON.parse(String(data))
      const job = pending.get(message.id)
      if (!job) return
      pending.delete(message.id)
      message.error ? job.reject(new Error(JSON.stringify(message.error))) : job.resolve(message.result)
    })
    const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
      const id = ++sequence
      pending.set(id, { resolve, reject })
      socket.send(JSON.stringify({ id, method, params, ...(sessionId ? { sessionId } : {}) }))
    })
    const { targetId } = await send('Target.createTarget', { url: 'about:blank' })
    const { sessionId } = await send('Target.attachToTarget', { targetId, flatten: true })
    const command = (method, params) => send(method, params, sessionId)
    const evaluate = async (expression) => {
      const result = await command('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })
      if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails))
      return result.result.value
    }
    const waitFor = async (expression) => {
      const deadline = Date.now() + 8000
      while (Date.now() < deadline) {
        if (await evaluate(expression)) return
        await new Promise((resolve) => setTimeout(resolve, 60))
      }
      throw new Error(`UI condition timed out: ${expression}`)
    }
    const clickAria = (label) => evaluate(`document.querySelector('[aria-label=${JSON.stringify(label)}]').click()`)
    const queueOrder = () => evaluate(`Array.from(document.querySelectorAll('.petal-queue-name strong'), el => el.textContent)`)
    const catalogButton = (name) => evaluate(`(() => { const row = Array.from(document.querySelectorAll('.petal-catalog-list > li')).find(el => el.querySelector('.petal-catalog-name strong')?.textContent === ${JSON.stringify(name)}); const button = row?.querySelector('button'); return { text: button?.textContent ?? null, disabled: button?.disabled ?? null, aria: button?.getAttribute('aria-label') ?? null }; })()`)
    const open = async (scenario = '') => {
      await command('Page.navigate', { url: `http://127.0.0.1:5187/tests/fixtures/petalCatalogPreview.html${scenario ? `?scenario=${scenario}` : ''}` })
      await waitFor(`document.querySelectorAll('.petal-queue-row').length === 4`)
    }
    const readinessText = () => evaluate(`document.querySelector('.petal-readiness')?.textContent ?? ''`)
    const currentSummary = () => evaluate(`document.querySelector('.petal-current-grid')?.textContent ?? ''`)
    const diagnosticsText = () => evaluate(`document.querySelector('.petal-all-diagnostics')?.textContent ?? ''`)
    await command('Page.enable')
    await command('Runtime.enable')
    await command('Emulation.setDeviceMetricsOverride', { width: 300, height: 950, deviceScaleFactor: 1, mobile: false })

    await open('low-stock-read-retry')
    assert.match(await readinessText(), /重讀|重新讀取/)
    assert.doesNotMatch(await readinessText(), /開啟|展開/)
    assert.match(await currentSummary(), /剩餘數量未辨識/)
    assert.doesNotMatch(await currentSummary(), /剩餘數量0/)
    assert.match(await diagnosticsText(), /低庫存讀值待確認|目前花種數量讀取不到/)

    await open('petals-exhausted-manual-start')
    assert.match(await readinessText(), /花瓣已是 0 片.*種花已停止.*手動選擇.*手動開始/)
    assert.match(await currentSummary(), /剩餘數量0/)
    assert.match(await readinessText(), /助手不會自動開始種花/)
    assert.doesNotMatch(await diagnosticsText(), /選單整理次數\s*2\/3/)
    assert.doesNotMatch(await diagnosticsText(), /下次辨識\s*2 秒/)
    assert.equal(await evaluate(`window.petalFixture.requests.some(x => x.method === 'POST')`), false)

    await open()
    assert.deepEqual(await queueOrder(), ['白色花瓣', '黃色花瓣', '紅色花瓣', '藍色花瓣'])
    const coverageText = await evaluate(`document.querySelector('.petal-catalog-coverage')?.textContent ?? ''`)
    assert.match(coverageText, /已觀察 14 個卡位.*已辨識 9 個.*空卡位 3 個/)
    assert.match(coverageText, /未解析／可能遮蔽 1 個卡位/)
    assert.equal(await evaluate(`document.querySelector('.petal-catalog-coverage')?.textContent.includes('%')`), false)
    assert.match(await evaluate(`document.querySelector('.petal-catalog-card')?.textContent ?? ''`), /到達頁尾不等於每個卡位都已辨識/)
    assert.deepEqual(await catalogButton('藍色花瓣'), { text: '已加入', disabled: true, aria: '藍色花瓣已在佇列' })
    const pendingEntry = await catalogButton('白色洋桔梗')
    assert.equal(pendingEntry.text, '待確認')
    assert.equal(pendingEntry.disabled, true)
    assert.match(pendingEntry.aria, /重新掃描確認|尚未完成驗證/)
    const staleEntry = await catalogButton('白色繡球花')
    assert.match(staleEntry.aria, /舊資料/)
    assert.equal(staleEntry.disabled, false)
    assert.equal(await evaluate(`Array.from(document.querySelectorAll('.petal-scan-button')).filter(el => el.textContent.includes('重新掃描確認')).length`), 1)
    await evaluate(`Array.from(document.querySelectorAll('.petal-add-button')).find(el => el.getAttribute('aria-label')?.startsWith('加入特殊花紅色扶桑花至佇列'))?.click()`)
    await waitFor(`document.querySelectorAll('.petal-queue-row').length === 5`)
    assert.equal((await queueOrder())[4], '紅色扶桑花')
    await clickAria('將白色花瓣下移')
    await waitFor(`document.querySelector('.petal-queue-name strong').textContent === '黃色花瓣'`)
    await evaluate(`document.querySelectorAll('.petal-drag-handle')[1].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', altKey: true, bubbles: true }))`)
    await waitFor(`document.querySelector('.petal-queue-name strong').textContent === '白色花瓣'`)
    await evaluate(`window.fixtureDrag = new DataTransfer(); document.querySelectorAll('.petal-drag-handle')[3].dispatchEvent(new DragEvent('dragstart', { dataTransfer: window.fixtureDrag, bubbles: true }))`)
    await evaluate(`document.querySelector('.petal-queue-row').dispatchEvent(new DragEvent('dragover', { dataTransfer: window.fixtureDrag, bubbles: true, cancelable: true }))`)
    await evaluate(`document.querySelector('.petal-queue-row').dispatchEvent(new DragEvent('drop', { dataTransfer: window.fixtureDrag, bubbles: true, cancelable: true }))`)
    await waitFor(`document.querySelector('.petal-queue-name strong').textContent === '藍色花瓣'`)
    await evaluate(`const field = document.querySelector('[aria-label="白色花瓣額外保留片數"]'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(field, '15'); field.dispatchEvent(new Event('input', { bubbles: true }));`)
    await waitFor(`document.querySelector('[aria-label="白色花瓣額外保留片數"]').closest('form').querySelector('button') !== null`)
    await evaluate(`document.querySelector('[aria-label="白色花瓣額外保留片數"]').closest('form').requestSubmit()`)
    assert.equal(await evaluate(`window.petalFixture.requests.filter(x => x.path.endsWith('/queue')).length`), 0)
    await evaluate(`Array.from(document.querySelectorAll('button')).find(el => el.textContent.includes('批次加入符合花種'))?.click()`)
    await waitFor(`document.querySelectorAll('.petal-queue-row').length === 6`)
    assert.ok((await queueOrder()).includes('黃色向日葵'))
    assert.equal(await evaluate(`window.petalFixture.requests.filter(x => x.path.endsWith('/queue')).length`), 0)
    await evaluate(`const input = document.querySelector('[aria-label="全部花種額外保留片數"]'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '12'); input.dispatchEvent(new Event('input', { bubbles: true }));`)
    await waitFor(`document.querySelector('[aria-label="全部花種額外保留片數"]').value === '12'`)
    await evaluate(`Array.from(document.querySelectorAll('.petal-queue-bulk-controls button')).find(el => el.textContent.includes('套用到全部'))?.click()`)
    await waitFor(`Array.from(document.querySelectorAll('.petal-queue-row input[type="number"]')).every(el => el.value === '12')`)
    await evaluate(`Array.from(document.querySelectorAll('.petal-queue-bulk-controls button')).find(el => el.textContent.includes('套用排序'))?.click()`)
    await waitFor(`document.querySelector('.petal-queue-name strong').textContent === '白色花瓣'`)
    assert.deepEqual(await queueOrder(), ['白色花瓣', '黃色花瓣', '紅色花瓣', '藍色花瓣', '紅色扶桑花', '黃色向日葵'])
    assert.equal(await evaluate(`window.petalFixture.requests.filter(x => x.path.endsWith('/queue')).length`), 0)
    await waitFor(`document.querySelector('.petal-save-queue-button')?.textContent.includes('儲存佇列')`)
    await evaluate(`document.querySelector('.petal-save-queue-button').click()`)
    await waitFor(`window.petalFixture.requests.some(x => x.path.endsWith('/queue') && x.body.entries.length === 6 && x.body.entries.every(e => e.reserve === 12))`)
    await waitFor(`!document.querySelector('.petal-repeat-toggle input').disabled`)
    await evaluate(`window.petalFixture.conflictNext = true; document.querySelector('.petal-repeat-toggle input').click(); document.querySelector('.petal-save-queue-button').click()`)
    await waitFor(`document.querySelector('.petal-queue-notice').textContent.includes('已載入最新佇列')`)
    assert.equal(await evaluate(`document.querySelector('.petal-repeat-toggle input').checked`), true)
    assert.equal(await evaluate(`window.petalFixture.requests.filter(x => x.path.endsWith('/queue')).length`), 2)
    await command('Emulation.setDeviceMetricsOverride', { width: 270, height: 950, deviceScaleFactor: 1, mobile: false })
    assert.equal(await evaluate(`document.documentElement.scrollWidth <= 270`), true)
    assert.deepEqual(await evaluate(`Array.from(document.querySelectorAll('button,input')).filter(el => { const r = el.getBoundingClientRect(); return r.width > 0 && (r.left < 0 || r.right > 270); }).map(el => el.getAttribute('aria-label') || el.textContent)`), [])
    const metrics = await command('Page.getLayoutMetrics')
    const screenshot = await command('Page.captureScreenshot', { format: 'png', captureBeyondViewport: true,
      clip: { x: 0, y: 0, width: 270, height: Math.min(metrics.cssContentSize.height, 4500), scale: 1 } })
    await fs.writeFile(path.join(directory, 'catalog-270px.png'), Buffer.from(screenshot.data, 'base64'))
    await open('stopping')
    const terminalProgress = await evaluate(`document.querySelector('.petal-queue-progress')?.textContent ?? ''`)
    assert.match(terminalProgress, /白色花瓣/)
    assert.match(terminalProgress, /1\/4/)
    assert.match(terminalProgress, /已停止/)
    assert.doesNotMatch(terminalProgress, /進行中/)
    assert.equal(await evaluate(`document.querySelector('.petal-action-primary').disabled`), true)
    assert.equal(await evaluate(`document.querySelector('.petal-action-stop').disabled`), false)
    await evaluate(`document.querySelector('.petal-action-stop').click()`)
    await waitFor(`!document.querySelector('.petal-action-primary').disabled`)
    assert.match(await evaluate(`document.querySelector('.petal-queue-progress')?.textContent ?? ''`), /已停止/)
    assert.match(await evaluate(`document.querySelector('.petal-catalog-card')?.textContent ?? ''`), /已保留 .* 筆可辨識結果/)
    assert.equal(await evaluate(`document.querySelector('.petal-scan-button').textContent.includes('重新掃描確認')`), true)
    assert.equal(await evaluate(`document.querySelector('.petal-scan-button').disabled`), false)
    await evaluate(`document.querySelector('.petal-scan-button').click()`)
    await waitFor(`document.querySelector('.petal-scan-button').textContent.includes('逐頁掃描')`)
    assert.match(await evaluate(`document.querySelector('.petal-scan-progress')?.textContent ?? ''`), /第 1 頁已穩定.*初次確認，最多重讀 3 次/)
    assert.equal(await evaluate(`document.querySelector('.petal-action-stop').disabled`), false)
    console.log(JSON.stringify({ passed: ['low-stock read retry copy and unknown count', 'exhausted 0-petal manual-start copy', 'stale retry telemetry hidden', 'unverified pending gate', 'queued pending remains已加入', 'single rescan confirmation action', 'special flower explicit add', 'button reorder', 'keyboard reorder', 'drag reorder', 'bulk add', 'bulk reserve', 'default menu sort', 'reserve save', '409 refresh without replay', '270px overflow check', 'terminal worker stop/restart', 'scan cancellation control'], screenshot: path.join(directory, 'catalog-270px.png') }, null, 2))
  } finally {
    socket?.close()
    browser.kill('SIGTERM')
  }
}
main().catch((error) => { console.error(error); process.exitCode = 1 })
