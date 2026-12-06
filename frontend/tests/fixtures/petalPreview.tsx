import React from 'react'
import { createRoot } from 'react-dom/client'

const order = ['白色花瓣', '黃色花瓣', '紅色花瓣', '藍色花瓣']
let status: Record<string, unknown> = {
  available: true, unavailable_reason: null, device_udid: '00008000-0000000000000001',
  device_name: 'My iPhone', state: 'off', enabled: false, reason: 'off',
  current_flower: null, remaining: null, inventory: Object.fromEntries(order.map(x => [x, null])),
  observed_at: null, last_switch_at: null, switch_count: 0, events: [], threshold: 5, order, session_id: null,
}
const scenario = new URLSearchParams(window.location.search).get('scenario')
if (scenario === 'controller-failed' || scenario === 'controller-starting') {
  status = { ...status, state: scenario === 'controller-failed' ? 'needs_attention' : 'starting',
    enabled: scenario === 'controller-starting',
    reason: scenario === 'controller-failed' ? 'controller_wda_ready_failed' : 'checking_controller',
    diagnostics: { controller_stage:'wda_ready', controller_transport:'native_rsd',
      controller_error: scenario === 'controller-failed' ? 'device_not_found' : null,
      controller_elapsed_seconds: 25.8, updated_at: Date.now()/1000 },
  }
}
if (scenario === 'recovery' || scenario === 'terminal') {
  status = { ...status, state: scenario === 'terminal' ? 'needs_attention' : 'waiting',
    enabled: scenario !== 'terminal', reason: 'inventory_or_screen_unverified',
    current_flower: order[0], remaining: 65, observed_at: Date.now()/1000,
    diagnostics: { updated_at: Date.now()/1000, issues: [{code:'source_header_mismatch',flower:order[0]}],
      skipped:[{code:'label_outside_safe_area',flower:order[3]}], planting:true, header_remaining:64,
      wait_elapsed_seconds:32, retry_in_seconds:8, recovery_attempt:1,max_recovery_attempts:3 },
  }
}
if (scenario === 'posttap') {
  status = { ...status, state:'verifying', enabled:true, reason:'post_tap_waiting_for_screen',
    current_flower:null, remaining:null, observed_at:Date.now()/1000-7,
    inventory:Object.fromEntries(order.map((x,i)=>[x,[4,null,0,395][i]])),
    diagnostics:{ updated_at:Date.now()/1000, issues:[{code:'selected_flower_unknown'}],
      skipped:[{code:'label_outside_safe_area',flower:order[3]}], planting:true,
      observation_only:true, needs_manual_check:true, wait_elapsed_seconds:190,
      retry_in_seconds:30, recovery_attempt:0,max_recovery_attempts:3,
      source:order[0],target:order[1],action:'switch',action_stage:'unconfirmed',ack_at:Date.now()/1000-190 },
  }
}
// Fixture-only fetch surface: no request is sent to the real desktop backend.
window.fetch = async (input, options) => {
  const url = String(input)
  if (!url.includes('/api/petals/')) throw new Error('fixture disallows external requests')
  if (options?.method === 'POST') {
    if (url.endsWith('/start')) status = { ...status, state: 'watching', enabled: true, reason: 'planting',
      current_flower: order[0], remaining: 76, inventory: Object.fromEntries(order.map((x, i) => [x, [76, 88, 0, 77][i]])),
      observed_at: Date.now()/1000, session_id: 'fixture-only', events: [{at:Date.now()/1000, reason:'planting'}] }
    if (url.endsWith('/stop')) status = { ...status, state: 'off', enabled: false, reason: 'stopped_actions_only', session_id: null }
  }
  if (status.enabled && scenario !== 'posttap' && scenario !== 'controller-starting') status.observed_at = Date.now()/1000
  return new Response(JSON.stringify(status), { status: 200, headers: {'Content-Type':'application/json'} })
}
const { default: PetalAssistantPanel } = await import('../../src/components/PetalAssistantPanel')
createRoot(document.getElementById('root')!).render(<PetalAssistantPanel />)
