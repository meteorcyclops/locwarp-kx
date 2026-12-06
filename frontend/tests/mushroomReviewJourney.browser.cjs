// Isolated headless Chrome + in-page mock APIs. No production app/device APIs.
const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const { mkdtemp } = require('node:fs/promises')
const { tmpdir } = require('node:os')
const { join } = require('node:path')
;(async () => {
  const origin = process.argv[2] || 'http://127.0.0.1:5177'
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
  const profile = await mkdtemp(join(tmpdir(),'locwarp-review-browser-'))
  const child = spawn(process.env.LOCWARP_BROWSER_EXECUTABLE || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    ['--headless=new','--remote-debugging-port=0',`--user-data-dir=${profile}`,
      '--disable-background-networking','--disable-sync','--disable-component-update','--no-first-run','about:blank'],
    { stdio:['ignore','ignore','pipe'] })
  let ws, session, counter=0
  const pending = new Map(), errors=[]
  const endpoint = await new Promise((resolve,reject) => {
    const timeout=setTimeout(()=>reject(new Error('headless Chrome did not become ready')),15000)
    child.once('exit',code=>{clearTimeout(timeout);reject(new Error(`headless Chrome exited ${code}`))})
    child.stderr.on('data',chunk=>{const match=String(chunk).match(/DevTools listening on (ws:\/\/[^\s]+)/)
      if(match){clearTimeout(timeout);resolve(match[1])}})
  }).catch(error=>{child.kill('SIGTERM');throw error})
  function call(method,params={},sessionId=session) {
    const id=++counter
    return new Promise((resolve,reject)=>{
      const timeout=setTimeout(()=>{pending.delete(id);reject(new Error(`CDP timeout: ${method}`))},20000)
      pending.set(id,{resolve:result=>{clearTimeout(timeout);resolve(result)},reject:error=>{clearTimeout(timeout);reject(error)}})
      ws.send(JSON.stringify({id,method,params,...(sessionId?{sessionId}:{})}))
    })
  }
  async function evaluate(expression) {
    const response=await call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true})
    if(response.exceptionDetails) throw new Error(response.exceptionDetails.text)
    return response.result.value
  }
  async function waitFor(expression) {
    const deadline=Date.now()+15000
    do { if(await evaluate(expression)) return
      await new Promise(resolve=>setTimeout(resolve,100))
    } while(Date.now()<deadline)
    throw new Error(`browser assertion timeout: ${expression}`)
  }
  try {
    ws=new WebSocket(endpoint)
    await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',reject,{once:true})})
    ws.addEventListener('message',async event=>{
      const message=JSON.parse(String(event.data)), request=pending.get(message.id)
      if(request){pending.delete(message.id);message.error?request.reject(new Error(message.error.message)):request.resolve(message.result)}
      else if(message.method==='Runtime.exceptionThrown') errors.push(message.params.exceptionDetails.text)
      else if(message.method==='Fetch.requestPaused') {
        const {requestId,request}=message.params
        const allowed=request.url.startsWith(origin+'/') || /^(data|blob):/.test(request.url)
        try {await call(allowed?'Fetch.continueRequest':'Fetch.failRequest',allowed?{requestId}:{requestId,errorReason:'BlockedByClient'},message.sessionId)} catch(error){errors.push(error.message)}
      }
    })
    const target=await call('Target.createTarget',{url:'about:blank'},null)
    session=(await call('Target.attachToTarget',{targetId:target.targetId,flatten:true},null)).sessionId
    await call('Runtime.enable');await call('Page.enable');await call('Fetch.enable',{patterns:[{urlPattern:'*'}]})
    await call('Page.navigate',{url:`${origin}/tests/fixtures/mushroomPreview.html?scenario=radar-review`})
    await waitFor('Boolean(document.querySelector(".mushroom-review-group"))')
    assert.equal(await evaluate('document.querySelector(".mushroom-review-group").open'),true)
    assert.equal(await evaluate('document.querySelectorAll(".mushroom-result-group-confirmed,.mushroom-result-group-worth").length'),0)
    await evaluate('[...document.querySelectorAll("button")].find(b=>b.textContent==="查看框選觀測圖").click()')
    await waitFor('document.querySelector(".mushroom-review-image img")?.naturalWidth===320')
    assert.equal(await evaluate('document.querySelectorAll(".mushroom-review-image svg rect").length'),1)
    assert.equal(await evaluate('getComputedStyle(document.querySelector(".mushroom-review-image svg")).pointerEvents'),'none')
    assert.equal(await evaluate('window.locwarpFixture.notices().length'),0)
    assert.equal(await evaluate('window.locwarpFixture.toasts().length'),0)
    assert.equal(await evaluate('window.locwarpFixture.writes()'),0)
    assert.equal(await evaluate('window.locwarpFixture.starts()'),0)
    assert.equal(await evaluate('window.locwarpFixture.evidence()[0]'),'d'.repeat(32))
    await evaluate('window.locwarpFixture.invalidateReview()')
    await waitFor('!document.querySelector(".mushroom-review-group")')
    assert.deepEqual(errors,[])
    console.log('PASS isolated Chrome: review visible/open, saved image and one inert box, no typed hit/notice/toast/GPS/start, invalid observation removes review; zero runtime errors')
  } finally {
    if(ws?.readyState===WebSocket.OPEN) {try{await call('Browser.close',{},null)}catch{};ws.close()}
    if(child.exitCode===null) child.kill('SIGTERM')
  }
})().catch(error=>{console.error(error);process.exitCode=1})
