// Uses the existing offline fixture; every device API is mocked in the page.
const assert = require('node:assert/strict')
const { chromium } = require('playwright')
;(async () => {
  const origin = process.argv[2] || 'http://127.0.0.1:5177'
  const browser = await chromium.launch({ executablePath: process.env.LOCWARP_BROWSER_EXECUTABLE || '/usr/bin/chromium', headless: true, args: ['--no-sandbox'] })
  try {
    const context = await browser.newContext()
    await context.route('**/*', route => route.request().url().startsWith(origin) ? route.continue() : route.abort())
    const page = await context.newPage()
    const errors = []
    page.on('pageerror', error => errors.push(error.message))
    await page.goto(`${origin}/tests/fixtures/mushroomPreview.html?scenario=result-actions`)
    const revisit = page.getByRole('button', { name: '瞬移到觀測點' }).first()
    await revisit.waitFor()
    page.once('dialog', dialog => dialog.dismiss())
    await revisit.click()
    assert.equal(await page.evaluate(() => window.locwarpFixture.writes()), 0)
    await page.getByRole('button', { name: '模擬定位回應遺失' }).click()
    let confirmations = 0
    page.on('dialog', async dialog => {
      confirmations++
      assert.match(dialog.message(), /iPhone.*GPS/)
      assert.match(dialog.message(), /觀測.*未重新確認/)
      assert.match(dialog.message(), /不是蘑菇精確位置/)
      await dialog.accept()
    })
    await revisit.click()
    await page.getByText(/定位可能已生效，但尚未確認/).waitFor()
    assert.equal(await page.evaluate(() => window.locwarpFixture.writes()), 1)
    assert.equal(await revisit.isDisabled(), true)
    await page.reload()
    await page.getByRole('button', { name: '核驗定位回覆（不重送）' }).waitFor()
    assert.equal(await page.getByRole('button', { name: '瞬移到觀測點' }).first().isDisabled(), true)
    await page.getByRole('button', { name: '確認目前狀態', exact: true }).click()
    assert.equal(await page.getByRole('button', { name: '瞬移到觀測點' }).first().isDisabled(), true)
    await page.getByRole('button', { name: '核驗定位回覆（不重送）' }).click()
    await page.getByText(/重新啟動後缺少可核驗的原定位證據/).waitFor()
    assert.equal(await page.evaluate(() => window.locwarpFixture.writes()), 1)
    await page.evaluate(() => window.locwarpFixture.allowReconcile())
    await page.getByRole('button', { name: '核驗定位回覆（不重送）' }).click()
    await page.getByText(/只讀核驗取得定位回覆，沒有重送/).waitFor()
    assert.equal(await page.evaluate(() => localStorage.getItem('locwarp.mushroom.pending-revisit.v1')), null)
    assert.equal(await page.evaluate(() => window.locwarpFixture.writes()), 1)
    assert.equal(confirmations, 1)
    assert.deepEqual(errors, [])
    console.log('PASS Chromium: cancel=no GPS; lost reply → reload → status remains locked → rejected reconciliation → exact read-only reconciliation; GPS mock writes=1')
  } finally { await browser.close() }
})().catch(error => { console.error(error); process.exitCode = 1 })
