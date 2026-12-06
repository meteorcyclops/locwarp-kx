import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  getPetalRunner,
  getPetalStatus,
  PETAL_DEVICE_NAME,
  PETAL_DEVICE_UDID,
  PETAL_THRESHOLD,
  petalErrorMessage,
  petalControlAvailability,
  petalFlowerMatches,
  movePetalQueueEntry,
  PetalApiError,
  renewPetalRunner,
  scanPetalCatalog,
  startPetalAssistant,
  stopPetalAssistant,
  updatePetalQueue,
  type PetalCatalog,
  type PetalQueue,
  type PetalQueueEntry,
  type PetalQueueProgress,
  type PetalQueueProgressEntry,
  type PetalPlantingRate,
  type PetalRunnerInfo,
  type PetalRunnerRenewal,
  PETAL_COUNT_TTL_SECONDS,
  type PetalDiagnosticEntry,
  type PetalDiagnostics,
  type PetalControllerError,
  type PetalControllerCleanupError,
  type PetalControllerStage,
  type PetalControllerTransport,
  type PetalControllerWaitReason,
  type PetalState,
  type PetalStatus,
} from '../services/petalApi'
import { sendStopNotice } from '../services/stopNotification'
import './PetalAssistantPanel.css'

const POLL_INTERVAL_MS = 2_000
const STALE_AFTER_SECONDS = 25
const BULK_ADD_DEFAULT_MINIMUM = 30
const BULK_ADD_LOW_STOCK_MARGIN = 15
const PETALS_PER_MINUTE = 6

const CONTROLLER_STAGE_LABELS: Record<PetalControllerStage, string> = {
  native_tunnel: '原生通道',
  identity: '裝置身分',
  controller_probe: '檢查手機控制服務',
  runner_config: '控制程序設定',
  runner_start: '控制程序啟動',
  runner_wait: '等待 WDA 就緒',
  wda_ready: 'WDA 就緒',
  foreground: '遊戲前景',
  session: '工作階段',
  screen: '手機畫面',
  ready: '控制器就緒',
  cleanup: '清理控制工作階段',
}

const CONTROLLER_ERROR_LABELS: Record<PetalControllerError, string> = {
  timeout: '逾時',
  device_not_found: '找不到裝置',
  runner_missing: '找不到控制程序',
  runner_exited: '控制程序已結束',
  connection_refused: '連線被拒絕',
  connection_lost: '連線中斷',
  permission_denied: '權限被拒絕',
  invalid_response: '回應格式無效',
  empty_response: '手機控制服務沒有回覆',
  relay_unavailable: 'Wi-Fi 控制連線尚未就緒',
  testmanagerd_unavailable: 'iOS testmanagerd 控制服務無法使用',
    runner_signature_invalid: '控制助手簽章失效或尚未信任，請更新助手',
  unknown: '未知原因',
}

const CONTROLLER_TRANSPORT_LABELS: Record<PetalControllerTransport, string> = {
  native_rsd: '已配對原生通道（USB／Wi-Fi）',
  wifi_worker_rsd: '共用 iPhone GPS Wi-Fi 通道',
}

const CONTROLLER_CLEANUP_ERROR_LABELS: Record<PetalControllerCleanupError, string> = {
  cleanup_unverified: '清理結果未驗證',
}

const CONTROLLER_WAIT_LABELS: Record<PetalControllerWaitReason, string> = {
  waiting_for_game_foreground: '等待遊戲前景',
  waiting_for_device_unlock: '等待手機解鎖',
}

const CONTROLLER_FAILURE_REASON = /^controller_(native_tunnel|identity|controller_probe|runner_config|runner_start|runner_wait|wda_ready|foreground|session|screen|ready|cleanup)_failed$/

/** Closed-label helpers intentionally return 未驗證 for future/unknown enums. */
export function petalControllerStageLabel(value: string | null | undefined): string {
  if (typeof value !== 'string') return '未驗證'
  return Object.prototype.hasOwnProperty.call(CONTROLLER_STAGE_LABELS, value)
    ? CONTROLLER_STAGE_LABELS[value as PetalControllerStage]
    : '未驗證'
}

export function petalControllerErrorLabel(value: string | null | undefined): string {
  if (typeof value !== 'string') return '未驗證'
  return Object.prototype.hasOwnProperty.call(CONTROLLER_ERROR_LABELS, value)
    ? CONTROLLER_ERROR_LABELS[value as PetalControllerError]
    : '未驗證'
}

export function petalControllerTransportLabel(value: string | null | undefined): string {
  if (typeof value !== 'string') return '未驗證'
  return Object.prototype.hasOwnProperty.call(CONTROLLER_TRANSPORT_LABELS, value)
    ? CONTROLLER_TRANSPORT_LABELS[value as PetalControllerTransport]
    : '未驗證'
}

export function petalControllerCleanupErrorLabel(value: string | null | undefined): string {
  if (typeof value !== 'string') return '未驗證'
  return Object.prototype.hasOwnProperty.call(CONTROLLER_CLEANUP_ERROR_LABELS, value)
    ? CONTROLLER_CLEANUP_ERROR_LABELS[value as PetalControllerCleanupError]
    : '未驗證'
}

function controllerFailureStage(reason: string | null | undefined): PetalControllerStage | null {
  if (typeof reason !== 'string') return null
  const match = CONTROLLER_FAILURE_REASON.exec(reason.trim())
  return match ? match[1] as PetalControllerStage : null
}

export function petalControllerFailureLabel(reason: string | null | undefined): string {
  const stage = controllerFailureStage(reason)
  return stage ? `手機控制通道：${petalControllerStageLabel(stage)}失敗。` : ''
}

export function petalControllerWaitingReason(status: PetalStatus | null): PetalControllerWaitReason | null {
  if (!status || !['starting', 'waiting'].includes(status.state)
    || controllerFailureStage(status.reason) !== null || status.diagnostics.controller_cleanup_error !== null) return null
  const reason = status.diagnostics.controller_wait_reason ?? status.reason
  return Object.prototype.hasOwnProperty.call(CONTROLLER_WAIT_LABELS, reason)
    ? reason as PetalControllerWaitReason : null
}

export function petalControllerWaitTimeoutLabel(status: PetalStatus | null): string {
  if (!status || status.state !== 'needs_attention'
    || status.diagnostics.controller_stage !== 'foreground'
    || status.diagnostics.controller_error !== 'timeout'
    || status.diagnostics.controller_cleanup_error !== null) return ''
  const reason = status.diagnostics.controller_wait_reason
  if (reason === 'waiting_for_game_foreground') return '等待遊戲回到前景逾時，這次檢查已結束。請開啟 Pikmin Bloom 花瓣選單，再按「重新檢查並啟用」。'
  if (reason === 'waiting_for_device_unlock') return '等待手機解鎖逾時，這次檢查已結束。請解鎖並開啟花瓣選單，再按「重新檢查並啟用」。'
  return ''
}

const FLOWER_LABELS: Record<string, string> = {
  white: '白花',
  yellow: '黃花',
  red: '紅花',
  blue: '藍花',
}

const STATE_LABELS: Record<PetalState, string> = {
  off: '未啟用',
  starting: '啟動中',
  watching: '監看中',
  waiting: '等待換花',
  switching: '切換中',
  verifying: '驗證中',
  stopping: '停止中',
  needs_attention: '需要處理',
}

const REASON_LABELS: Record<string, string> = {
  off: '花瓣助手尚未啟用。',
  needs_attention: '換花助手已停下，需要你處理。',
  stopped: '已停止自動換花監看。',
  stopped_actions_only: '已停止自動換花監看動作。',
  stopped_action_unverified: '監看已停止；最後一次換花可能已送出，請查看手機確認。',
  planting: '正在監看花瓣，尚未到換花門檻。',
  confirming_low_petals: '剩餘花瓣已到門檻，正在再次確認數量。',
  low_stock_transition_unverified: '數量突然下降，正在交叉確認，尚未點擊換花。',
  source_count_unreadable: '目前花種剩餘數量讀取不到，正在重讀；不會把未知數量當成 0，也不會換花。',
  low_stock_read_retry: '剩餘數量疑似到換花門檻但尚未確認，正在重新讀取；不會因單次讀值換花。',
  source_low: '目前花瓣接近保留量，已停止找花；請手動換花或停止種花，助手不會自動停止。',
  switch_cooldown: '剛完成換花，稍候再檢查。',
  worker_stalled: '控制程序未回報，已停止自動操作，請重新檢查手機。',
  stopping_actions_only: '正在停止花瓣監看動作。',
  starting: '正在啟動花瓣監看。',
  checking_controller: '正在確認手機控制通道。',
  runner_missing: '找不到手機控制程序。',
  runner_exited: '手機控制程序已結束。',
  controller_native_tunnel_failed: '手機控制通道在原生通道階段失敗。',
  controller_identity_failed: '手機控制通道在裝置身分階段失敗。',
  controller_runner_config_failed: '手機控制通道在控制程序設定階段失敗。',
  controller_runner_start_failed: '手機控制通道在控制程序啟動階段失敗。',
  controller_runner_wait_failed: '控制程序已啟動，但在 WDA 回報就緒前結束。',
  controller_wda_ready_failed: '手機控制通道在 WDA 就緒階段失敗。',
  controller_foreground_failed: '手機控制通道在遊戲前景階段失敗。',
  controller_session_failed: '手機控制通道在工作階段建立失敗。',
  controller_screen_failed: '手機控制通道在畫面通道階段失敗。',
  controller_ready_failed: '手機控制通道未就緒。',
  controller_cleanup_failed: '手機控制通道在清理階段失敗。',
  waiting_for_manual_planting: '等待你在手機遊戲內手動開始種花；助手不會自動開始。',
  planting_unknown: '尚未確認正在種花；請查看手機狀態。助手不會自動開始種花。',
  menu_closed: '花瓣選單尚未開啟或展開；請手動開啟後，助手會重新讀取。',
  waiting_for_game_foreground: '等待你將 Pikmin Bloom 切回前景，助手會自動重新確認畫面。',
  waiting_for_device_unlock: '等待你解鎖 iPhone，助手會自動重新確認畫面。',
  petals_exhausted_manual_start: '目前花瓣已是 0 片，種花已停止；請手動選擇有庫存的花種並手動開始。助手不會自動開始種花。',
  catalog_scanning: '正在逐頁掃描花瓣庫存，這段期間暫停自動換花。',
  catalog_scan_complete: '花種庫掃描完成。',
  catalog_scan_partial: '已保留辨識到的花種，部分頁面未完成；請調整花瓣選單後重新掃描。',
  catalog_scan_failed: '未能完成花種庫掃描，請確認 iPhone 已解鎖並顯示花瓣選單。',
  catalog_scan_stopped: '花種庫掃描已停止。',
  catalog_page_settling: '花瓣庫頁面尚未穩定，正在等待再次取樣。',
  catalog_page_retry: '花瓣庫頁面仍在變動，正在重試確認。',
  queue_updated: '換花佇列已儲存。',
  queue_applied: '最新換花佇列已套用。',
  queue_delivery_unverified: '新佇列送達未確認，已要求停止舊的換花工作；請確認手機狀態。',
  queue_exhausted: '這一輪佇列已結束，等待你調整佇列或開啟循環。',
  queue_empty: '換花佇列是空的，加入花種後即可監看。',
  locating_next_flower: '正在花瓣選單中尋找佇列的下一個花種。',
  target_unavailable: '下一個花種目前無法使用，已略過這一輪；其他可用花種仍會繼續。',
  no_usable_entries: '目前沒有可用的其他花種；手機仍在種花，請你手動處理花瓣或停止種花，助手只讀等待庫存變化或略過項目恢復。',
  selected_flower_offscreen: '目前花種不在可辨識的選單畫面；請手動把花瓣選單捲回目前花種。',
  scroll_delivery_unverified: '花瓣選單捲動送達無法確認，已停止自動動作。',
  switch_unconfirmed: '換花點擊已送達但結果無法確認，已停止自動動作；不會重複點擊。',
  manual_selection_adopted: '已採用你手動選擇並開始種花的花種，助手會從這裡繼續監看。',
  capture_waiting: '畫面讀取暫時中斷；沒有進行中的動作，助手會以只讀方式重試。',
  catalog_target_not_found: '尚未找到下一個花種，已停止換花；請調整花瓣選單後再確認。',
  catalog_target_unverified: '下一個花種尚未通過畫面驗證，等待新畫面再確認。',
  navigation_disabled_read_only: '請手動開啟並展開花瓣選單。助手持續只讀監看，確認畫面後會接續。',
  action_freshness_unverified: '畫面可供觀察，但不足以安全點擊；等待取得新畫面。',
  not_scanned: '尚未掃描花種庫。',
  scan_requested: '已提出花種庫掃描，正在準備手機畫面。',
  seeking_top: '正在尋找花瓣選單頂端。',
  page_observed: '已讀取目前頁面，正在確認下一頁。',
  scan_complete: '花種庫掃描完成。',
  scan_interrupted: '掃描已中止，保留已讀取的花種。',
  scan_start_failed: '掃描無法開始，請確認手機連線與遊戲畫面。',
  scan_failed: '掃描未完成，保留已辨識的結果。',
  scan_limit: '已達掃描時間或捲動上限，保留已辨識的結果。',
  scan_low_stock: '目前種花的花瓣已減少，提前結束掃描並保留已辨識的結果。',
  catalog_restoring: '正在回到原花種並補掃漏格；掃描期間不會點花。',
  preselecting_queue_flower: '目前沒在種花，正在幫你捲到佇列的第一朵花並選好；不會開始種花。',
  queue_flower_preselected: '已幫你選好佇列裡的花，請在手機上按開始種花。',
  preselect_unavailable: '沒辦法自動選好佇列的花，請手動選花並開始種花。',
  controller_reconnecting: '手機畫面讀取中斷，正在重新建立控制連線；這段期間不會點花。',
  controller_lost: '控制連線多次重建仍失敗，已停止換花。請確認手機已解鎖、遊戲在前景且網路正常，再重新啟用助手。',
  restoring_source: '正在回到原花種並補掃漏格；已讀取結果會保留。',
  coverage_unresolved: '花種索引仍有未解析卡位或連續性缺口，已保留結果；請重新掃描確認。',
  coverage_incomplete: '已讀到部分花種，但缺少完整掃描證據；保留結果，重新掃描後再確認是否齊全。',
  scroll_not_moving: '手機接受捲動，但清單沒有移動，且尚未到邊界；已保留掃描結果，請確認完整花瓣選單沒有被遮住。',
  catalog_unverified: '花種庫結果尚未驗證。',
  catalog_invalid: '尚未讀到可信的花瓣選單。',
  freshness_failed: '畫面已過期，掃描已暫停。',
  duplicate_frame: '未取得新畫面，掃描已暫停。',
  header_fingerprint_invalid: '目前選取花種的畫面尚未驗證。',
  header_mismatch: '捲動前後的選取畫面不一致，已停止掃描。',
  selected_ambiguous: '目前選取花種有歧義，已停止掃描。',
  selected_mismatch: '選取花種與預期不一致，已停止掃描。',
  selected_unknown: '目前選取花種未辨識，請調整花瓣選單。',
  page_geometry_invalid: '花瓣卡片位置尚未確認，已停止捲動。',
  page_changed_during_capture: '讀取時頁面發生變動，掃描已停止；請待畫面穩定後按「重新掃描確認」。',
  scroll_unsafe: '目前畫面沒有可信的捲動區域，請手動調整花瓣選單。',
  scroll_unacknowledged: '捲動送達未確認，已停止掃描。',
  catalog_restore_unverified: '掃描後無法確認原先的選取畫面，請查看手機。',
  unexpected_selection_change: '目前選取花種出現非預期變化，已停止自動操作。',
  planting_unverified: '尚未確認正在種花；請查看手機狀態。助手不會自動開始種花。',
  preparing_menu: '正在準備讀取花瓣選單。',
  screen_unverified: '手機畫面尚未驗證。',
  inventory_or_screen_unverified: '花瓣選單或庫存尚未驗證。',
  active_app_mismatch: '目前不是 Pikmin Bloom 前景；請切回遊戲後再讀取。',
  device_locked_or_unknown: 'iPhone 目前鎖定或裝置身分未驗證；請解鎖後再讀取花瓣。',
  existing_session_do_not_replace: '已有未知的手機控制工作階段，未替換它。',
  controller_unavailable: '手機控制通道目前不可用。',
  navigation_delivery_unverified: '花瓣選單操作送達無法驗證。',
  no_allowed_stock: '佇列內沒有可用庫存，保留只讀監看；補充花瓣後會重新確認，不會自動開始種花。',
  switch_requested: '已提出一次換花要求，等待驗證。',
  verifying_switch: '正在驗證換花結果。',
  switch_verified: '已從新畫面確認換花成功，繼續監看下一輪。',
  post_tap_waiting_for_screen: '換花點擊已送達，持續只讀確認畫面；不會重複點擊，確認後自動回到監看。',
  post_tap_capture_unavailable: '換花點擊已送達，但畫面通道持續讀取失敗；助手已停止，請檢查手機連線。',
  diagnostics_changed: '辨識狀態已更新。',
  switch_delivery_unverified: '換花送達無法驗證，已停止自動動作。',
  switch_verification_failed: '換花結果無法驗證，已停止自動動作。',
  capture_or_connection_failed: '手機畫面或連線讀取失敗。',
  worker_exited: '花瓣監看程序已結束，尚未確認手機狀態。',
  worker_output_oversize: '花瓣監看程序回傳資料過大，已停止。',
  worker_output_invalid: '花瓣監看程序回傳資料無法辨識。',
  worker_output_read_failed: '無法讀取花瓣監看程序狀態。',
  worker_stderr_read_failed: '無法讀取花瓣監看程序錯誤狀態。',
  invalid_worker_state: '花瓣監看程序回報了無效狀態。',
  invalid_worker_status: '花瓣監看程序回報了無效資料。',
  stop_timeout: '停止花瓣監看逾時，手機狀態尚未確認。',
  macos_required: '花瓣助手需要在 macOS 或 Windows 上執行。',
  ocr_language_missing: 'Windows 缺少繁體中文 OCR：到「設定 → 時間與語言 → 語言」新增「中文（繁體）」並安裝光學字元辨識。',
  ocr_unavailable: 'Windows 文字辨識無法啟動。',
  ocr_helper_missing: '找不到花瓣畫面辨識工具。',
  worker_missing: '找不到花瓣監看程序。',
  python_dependencies_missing: '花瓣助手的必要 Python 套件尚未安裝。',
  availability_check_failed: '無法確認花瓣助手是否可用。',
  unavailable: '花瓣助手目前不可用。',
}

const DIAGNOSTIC_CODE_LABELS: Record<string, string> = {
  frame_stale: '畫面已過期',
  screen_size_mismatch: '畫面尺寸不符',
  menu_unverified: '花瓣選單未驗證',
  selected_flower_unknown: '目前花種未辨識',
  card_missing: '花種卡片缺少',
  count_unreadable: '數量未辨識',
  source_count_unreadable: '目前花種數量讀取不到，正在重讀',
  low_stock_read_retry: '低庫存讀值待確認，正在重讀',
  confidence_low: '辨識信心不足',
  label_outside_safe_area: '花種標籤位置不安全',
  source_header_mismatch: '目前數量與標題不一致',
  source_count_unconfirmed: '標題數量未讀到，卡片數量尚未交叉確認',
  recovery_exhausted: '辨識恢復次數已用完',
  capture_or_connection_failed: '手機畫面或連線讀取失敗',
  capture_failed: '畫面讀取失敗',
  waiting_for_manual_planting: '等待你手動開始種花',
  device_locked_or_unknown: '手機已鎖定或裝置未驗證',
  active_app_mismatch: '目前不是遊戲前景',
  waiting_for_game_foreground: '等待遊戲回到前景',
  waiting_for_device_unlock: '等待手機解鎖',
  petals_exhausted_manual_start: '花瓣 0 片；種花已停止，需手動選花並開始',
}

const SCAN_PHASE_LABELS: Record<string, string> = {
  seeking_top: '尋找頂端',
  scroll: '捲動後確認',
  capture: '讀取頁面',
  capture_page: '讀取頁面',
  page_settling: '等待頁面穩定',
  page_stable: '頁面已穩定',
  settling: '等待頁面穩定',
  retry: '重試讀取',
  complete: '完成',
}

const SCAN_WAIT_REASONS = new Set([
  'catalog_page_settling',
  'catalog_page_retry',
])

const SCAN_RESUME_REASONS = new Set([
  ...SCAN_WAIT_REASONS,
  'page_changed_during_capture',
  'catalog_restoring',
  'restoring_source',
  'coverage_unresolved',
])

/**
 * These reasons are emitted while the watcher is still enabled and may
 * legitimately carry a bounded wait/retry countdown.  Keep this set small:
 * terminal/manual states must not display numeric values retained from an
 * earlier recovery incident.
 */
const RECOVERY_TELEMETRY_REASONS = new Set([
  'inventory_or_screen_unverified',
  'source_count_unreadable',
  'low_stock_read_retry',
  'post_tap_waiting_for_screen',
  'device_locked_or_unknown',
  'active_app_mismatch',
  'planting_unverified',
  'capture_or_connection_failed',
  'no_allowed_stock',
])

const COUNT_READ_RETRY_REASONS = new Set([
  'source_count_unreadable',
  'low_stock_read_retry',
])

const ACTION_LABELS: Record<string, string> = {
  open_menu: '開啟花瓣選單',
  expand_sheet: '展開花瓣選單',
  reveal_four_colors: '顯示普通花卡片',
  tap_label: '選取花瓣',
  select_flower: '選取花瓣',
  switch: '切換花瓣',
}

const ACTION_STAGE_LABELS: Record<string, string> = {
  requested: '已提出',
  dispatched: '已送出',
  acknowledged: '已確認送達',
  verifying: '驗證中',
  verified: '已驗證',
  failed: '未驗證',
  gate_rejected: '安全檢查未通過，未點擊',
  uncertain: '送達尚未確認，不重複點擊',
  unconfirmed: '點擊已送達，結果待確認，不重複點擊',
}

const DIAGNOSTIC_COLLAPSE_LIMIT = 4

const BUSY_STATES = new Set<PetalState>([
  'starting', 'switching', 'verifying', 'stopping',
])

function unixMilliseconds(timestamp: number): number {
  return timestamp > 1_000_000_000_000 ? timestamp : timestamp * 1_000
}

export type PetalFreshness = 'fresh' | 'stale' | 'unknown'

export function petalFreshness(observedAt: number | null, now = Date.now()): PetalFreshness {
  if (observedAt === null || !Number.isFinite(observedAt)) return 'unknown'
  const age = (now - unixMilliseconds(observedAt)) / 1_000
  return age >= 0 && age <= STALE_AFTER_SECONDS ? 'fresh' : 'stale'
}

export function formatPetalAge(observedAt: number | null, now = Date.now()): string {
  if (observedAt === null || !Number.isFinite(observedAt)) return '時間未驗證'
  const age = Math.max(0, Math.round((now - unixMilliseconds(observedAt)) / 1_000))
  return age === 0 ? '剛剛更新' : `${age} 秒前`
}

function formatPetalTimestamp(timestamp: number | null): string {
  if (timestamp === null || !Number.isFinite(timestamp)) return '時間未驗證'
  const date = new Date(unixMilliseconds(timestamp))
  if (Number.isNaN(date.getTime())) return '時間未驗證'
  return date.toLocaleString('zh-TW', {
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  })
}

function flowerLabel(flower: string | null | undefined): string {
  if (!flower) return '未驗證'
  return FLOWER_LABELS[flower] ?? flower
}

export function petalReasonLabel(reason: string | null | undefined): string {
  const raw = reason?.trim()
  if (!raw) return ''
  if (/[\u3400-\u9fff]/.test(raw)) return raw
  return REASON_LABELS[raw] ?? DIAGNOSTIC_CODE_LABELS[raw] ?? `後端回報：${raw}`
}

/** Keep new backend diagnostic codes readable even before their UI copy lands. */
export function petalDiagnosticLabel(code: string | null | undefined): string {
  const raw = code?.trim()
  if (!raw) return '辨識狀態未驗證'
  if (/[\u3400-\u9fff]/.test(raw)) return raw
  return DIAGNOSTIC_CODE_LABELS[raw] ?? `後端回報：${raw}`
}

export function petalDiagnosticEntryLabel(entry: PetalDiagnosticEntry): string {
  const label = petalDiagnosticLabel(entry.code)
  return entry.flower ? `${flowerLabel(entry.flower)}：${label}` : label
}

export function petalDisplayState(status: Pick<PetalStatus, 'state' | 'reason'> | null): string {
  if (!status) return '未驗證'
  if (status.reason === 'inventory_or_screen_unverified' && status.state === 'waiting') return '辨識恢復中'
  if (COUNT_READ_RETRY_REASONS.has(status.reason) && status.state === 'waiting') return '數量重讀中'
  if (status.reason === 'post_tap_waiting_for_screen' && status.state === 'verifying') return '只讀確認中'
  if (status.reason === 'no_allowed_stock' && status.state === 'waiting') return '等待補充'
  if (status.reason === 'petals_exhausted_manual_start') return '花瓣已耗盡'
  if (status.state === 'waiting' && ['waiting_for_game_foreground', 'waiting_for_device_unlock', 'device_locked_or_unknown', 'active_app_mismatch', 'planting_unverified', 'planting_unknown'].includes(status.reason)) return '等待畫面'
  if (status.state === 'waiting' && ['navigation_disabled_read_only', 'menu_closed'].includes(status.reason)) return '等待開啟選單'
  return STATE_LABELS[status.state] ?? '未驗證'
}

export function petalRecoveryActive(
  status: Pick<PetalStatus, 'state' | 'reason' | 'enabled'> | null,
): boolean {
  return Boolean(status
    && status.enabled
    && (status.state === 'waiting' || status.state === 'verifying')
    && ['inventory_or_screen_unverified', 'source_count_unreadable', 'low_stock_read_retry', 'post_tap_waiting_for_screen', 'device_locked_or_unknown',
      'waiting_for_game_foreground', 'waiting_for_device_unlock',
      'active_app_mismatch', 'planting_unverified', 'no_allowed_stock', 'capture_or_connection_failed'].includes(status.reason))
}

function petalRecoveryTelemetryActive(
  status: Pick<PetalStatus, 'state' | 'reason' | 'enabled'> | null,
): boolean {
  return Boolean(status && petalRecoveryActive(status) && RECOVERY_TELEMETRY_REASONS.has(status.reason))
}

function clockDeltaSeconds(receivedAt: number, now: number): number {
  if (!Number.isFinite(receivedAt) || receivedAt <= 0 || !Number.isFinite(now)) return 0
  return Math.max(0, (now - receivedAt) / 1_000)
}

function diagnosticClockDelta(diagnostics: PetalDiagnostics | null | undefined, receivedAt: number, now: number): number {
  const updatedAt = diagnostics?.updated_at
  if (typeof updatedAt === 'number' && Number.isFinite(updatedAt)) {
    return clockDeltaSeconds(unixMilliseconds(updatedAt), now)
  }
  // During backend rollout older responses have no emission timestamp.  The
  // HTTP receive time is only a fallback; it is never used as screenshot age.
  return clockDeltaSeconds(receivedAt, now)
}

export function petalWaitElapsedSeconds(
  diagnostics: PetalDiagnostics | null | undefined,
  receivedAt: number,
  now = Date.now(),
): number | null {
  if (typeof diagnostics?.wait_elapsed_seconds !== 'number' || !Number.isFinite(diagnostics.wait_elapsed_seconds)) return null
  return Math.max(0, Math.floor(diagnostics.wait_elapsed_seconds + diagnosticClockDelta(diagnostics, receivedAt, now)))
}

export function petalRetryInSeconds(
  diagnostics: PetalDiagnostics | null | undefined,
  receivedAt: number,
  now = Date.now(),
): number | null {
  if (typeof diagnostics?.retry_in_seconds !== 'number' || !Number.isFinite(diagnostics.retry_in_seconds)) return null
  return Math.max(0, Math.ceil(diagnostics.retry_in_seconds - diagnosticClockDelta(diagnostics, receivedAt, now)))
}

function petalFrameAgeSeconds(
  status: PetalStatus | null,
  receivedAt: number,
  now: number,
): number | null {
  if (status) {
    const observedAt = status.observed_at
    if (typeof observedAt === 'number' && Number.isFinite(observedAt)) {
      return Math.max(0, (now - unixMilliseconds(observedAt)) / 1_000)
    }
  }
  const diagnosticsAge = status?.diagnostics.frame_age_seconds
  if (typeof diagnosticsAge === 'number' && Number.isFinite(diagnosticsAge)) {
    return Math.max(0, diagnosticsAge + diagnosticClockDelta(status?.diagnostics, receivedAt, now))
  }
  return null
}

export function petalStatusFreshness(status: PetalStatus | null, now = Date.now()): PetalFreshness {
  // observed_at is the actual screenshot timestamp; a fresh HTTP response
  // must never turn an old frame green.  The explicit age is a fallback for
  // worker states that have not produced an observed_at value yet.
  const observedAt = status?.observed_at
  if (typeof observedAt === 'number' && Number.isFinite(observedAt)) {
    return petalFreshness(observedAt, now)
  }
  const frameAge = status?.diagnostics.frame_age_seconds
  return typeof frameAge === 'number' && Number.isFinite(frameAge)
    ? frameAge >= 0 && frameAge <= STALE_AFTER_SECONDS ? 'fresh' : 'stale'
    : 'unknown'
}

function formatSeconds(value: number | null): string {
  return value === null ? '未驗證' : `${Math.max(0, Math.round(value))} 秒`
}

function formatDuration(value: number | null): string {
  return value === null ? '未驗證' : `${value.toFixed(2)} 秒`
}

function evidenceFreshLabel(value: boolean | null): string {
  return value === true ? '近期且可信' : value === false ? '不適合操作' : '未驗證'
}

function formatDiagnosticFlower(value: string | null): string {
  return value ? flowerLabel(value) : '未指定花種'
}

function actionLabel(value: string | null): string {
  if (!value) return '未驗證'
  return ACTION_LABELS[value] ?? (/[\u3400-\u9fff]/.test(value) ? value : `後端回報：${value}`)
}

function actionStageLabel(value: string | null): string {
  if (!value) return '未驗證'
  return ACTION_STAGE_LABELS[value] ?? (/[\u3400-\u9fff]/.test(value) ? value : `後端回報：${value}`)
}

export function petalScanPhaseLabel(value: string | null | undefined): string {
  if (!value) return '未驗證'
  return SCAN_PHASE_LABELS[value] ?? (/[^\x00-\x7F]/.test(value) ? value : `後端回報：${value}`)
}

function scanReason(status: Pick<PetalStatus, 'reason' | 'catalog'>): string {
  if (SCAN_RESUME_REASONS.has(status.reason)) return status.reason
  if (typeof status.catalog.reason === 'string' && SCAN_RESUME_REASONS.has(status.catalog.reason)) {
    return status.catalog.reason
  }
  return ''
}

function scanPageLabel(diagnostics: PetalDiagnostics): string {
  return diagnostics.scan_page === null ? '目前頁面' : `第 ${diagnostics.scan_page} 頁`
}

function scanRetryLabel(diagnostics: PetalDiagnostics): string {
  if (diagnostics.scan_retry === null) return ''
  if (diagnostics.scan_retry === 0) {
    return diagnostics.scan_max_retries === null
      ? '（初次確認）'
      : `（初次確認，最多重讀 ${diagnostics.scan_max_retries} 次）`
  }
  return diagnostics.scan_max_retries === null
    ? `（第 ${diagnostics.scan_retry} 次重試）`
    : `（第 ${diagnostics.scan_retry}/${diagnostics.scan_max_retries} 次重試）`
}

/** Concise, user-facing progress for a page that needs stable re-capture. */
export function petalScanProgressLabel(status: Pick<PetalStatus, 'reason' | 'catalog' | 'diagnostics'> | null): string {
  if (!status) return ''
  const reason = scanReason(status)
  const diagnostics = status.diagnostics
  const page = scanPageLabel(diagnostics)
  const retry = scanRetryLabel(diagnostics)
  if (reason === 'catalog_page_settling') {
    return diagnostics.scan_phase === 'page_stable'
      ? `${page}已穩定，繼續掃描${retry}。`
      : `${page}畫面尚未穩定，等待再次取樣${retry}。`
  }
  if (reason === 'catalog_page_retry') return `${page}畫面仍在變動，正在重試確認${retry}。`
  if (reason === 'catalog_restoring' || reason === 'restoring_source') {
    return `${page}正在回到原花種並補掃漏格${retry}。`
  }
  if (reason === 'page_changed_during_capture') return `${page}兩次讀取不一致，掃描已停止；請畫面穩定後按「重新掃描確認」。`
  if (status.catalog.state === 'scanning' && (diagnostics.scan_phase !== null || diagnostics.scan_page !== null)) {
    const phase = petalScanPhaseLabel(diagnostics.scan_phase)
    return `${page} · ${phase}${retry}`
  }
  return ''
}

/** Explain why an unverified catalog row cannot be enrolled. */
export function petalCatalogEntryPendingReason(
  entry: Pick<PetalCatalog['entries'][number], 'verified'>,
  status: Pick<PetalStatus, 'reason' | 'catalog' | 'diagnostics'>,
): string {
  const reason = scanReason(status)
  if (reason === 'page_changed_during_capture') return '掃描時頁面發生變動，尚未完成驗證；請按「重新掃描確認」。'
  if (reason === 'catalog_page_settling' || reason === 'catalog_page_retry') {
    if (status.diagnostics.scan_phase === 'page_stable') {
      return '頁面已穩定，花種仍在完成驗證；請等候掃描完成，未驗證前不能加入。'
    }
    return '頁面仍在穩定／重試，尚未完成驗證；請等候後按「重新掃描確認」。'
  }
  if (reason === 'catalog_restoring' || reason === 'restoring_source') {
    return '正在回到原花種並補掃漏格；完成前不能把目前結果當作完整索引。'
  }
  if (reason === 'coverage_unresolved') return '仍有未解析卡位或連續性缺口；請重新掃描確認。'
  if (status.catalog.state === 'scanning') return '掃描仍在進行，尚未完成驗證；請等候掃描完成。'
  return entry.verified ? '' : '辨識結果尚未驗證；請按「重新掃描確認」後再加入。'
}

function catalogNeedsRescan(status: PetalStatus): boolean {
  const coverage = status.catalog.coverage
  return catalogIsStale(status.catalog)
    || status.catalog.entries.some((entry) => !entry.identity_verified || entry.current === false || entry.count_stale || !entry.count_verified)
    || coverage.unresolved_slots.length > 0
    || coverage.top_confirmed !== true
    || coverage.bottom_confirmed !== true
    || coverage.slot_evidence !== true
    || coverage.continuity_gaps !== 0
    || coverage.complete !== true
    || SCAN_RESUME_REASONS.has(status.reason)
    || (typeof status.catalog.reason === 'string' && SCAN_RESUME_REASONS.has(status.catalog.reason))
}

function scanAvailabilityMessage(
  status: PetalStatus,
  canScan: boolean,
  serverFresh: boolean,
  busy: boolean,
  scanActive: boolean,
  targetVerified: boolean,
): string | null {
  if (canScan || scanActive) return null
  if (!serverFresh) return '伺服器狀態已過期，暫停掃描；等待最新狀態後再試。'
  if (busy) return '伺服器正在處理上一個花瓣操作，請等候完成後再掃描。'
  if (!targetVerified) return '目前裝置身分尚未驗證，暫停掃描。'
  if (!status.available) return `${petalReasonLabel(status.unavailable_reason) || '花瓣助手目前不可用。'} 暫停掃描。`
  if (['starting', 'switching', 'verifying', 'stopping'].includes(status.state)) {
    return '伺服器正在處理上一個花瓣工作，請等候目前操作完成後再掃描。'
  }
  if (['catalog_scan_busy', 'lifecycle_busy', 'switch_in_progress', 'scan_too_close_to_switch'].includes(status.reason)) {
    return `伺服器目前忙碌：${petalReasonLabel(status.reason)}`
  }
  if (status.worker_running === null || status.restart_ready === null) return '伺服器尚未回報可掃描狀態，請等候最新狀態。'
  return '目前尚未符合掃描條件，請確認 iPhone 解鎖且遊戲在前景後再試。'
}

/** What stopped and what to do, shown first instead of a raw backend reason. */
export interface PetalAdvice {
  tone: 'error' | 'warn'
  title: string
  action: string
  renew: boolean
}

const UNCONFIRMED_TAP_ADVICE = {
  title: '換花有點下去，但沒辦法確認結果',
  action: '看一下手機現在種的是哪一朵；沒問題就按「重新檢查並啟用」。助手不會重複點擊。',
}

const WORKER_STOPPED_ADVICE = {
  title: '換花助手程式意外停止',
  action: '按「重新檢查並啟用」再試一次；一直發生的話，重新開啟 LocWarp。',
}

const ATTENTION_ADVICE: Record<string, { title: string; action: string }> = {
  controller_lost: {
    title: '和手機的控制連線一直斷',
    action: '30 分鐘內斷線又自動接回了 3 次，助手先停下來。確認 iPhone 已解鎖、遊戲在前景、和 Mac 在同一個 Wi-Fi，再按「重新檢查並啟用」。',
  },
  unexpected_selection_change: {
    title: '選中的花和預期不一樣，先停下來了',
    action: '看一下手機上選的花是否正確；沒問題就按「重新檢查並啟用」。',
  },
  selected_flower_offscreen: {
    title: '在選單裡找不到目前的花',
    action: '手動把花瓣選單捲回目前的花（或手動換花），再按「重新檢查並啟用」。',
  },
  catalog_target_not_found: {
    title: '在選單裡找不到要換的花',
    action: '手動換花或調整佇列，再按「重新檢查並啟用」。',
  },
  switch_unconfirmed: UNCONFIRMED_TAP_ADVICE,
  switch_delivery_unverified: UNCONFIRMED_TAP_ADVICE,
  switch_verification_failed: UNCONFIRMED_TAP_ADVICE,
  post_tap_capture_unavailable: UNCONFIRMED_TAP_ADVICE,
  scroll_delivery_unverified: UNCONFIRMED_TAP_ADVICE,
  navigation_delivery_unverified: UNCONFIRMED_TAP_ADVICE,
  worker_exited: WORKER_STOPPED_ADVICE,
  worker_stalled: WORKER_STOPPED_ADVICE,
  worker_output_oversize: WORKER_STOPPED_ADVICE,
  worker_output_invalid: WORKER_STOPPED_ADVICE,
  worker_output_read_failed: WORKER_STOPPED_ADVICE,
  invalid_worker_state: WORKER_STOPPED_ADVICE,
  invalid_worker_status: WORKER_STOPPED_ADVICE,
  stop_timeout: WORKER_STOPPED_ADVICE,
}

/** Enabled-but-stuck states where only the player can move things on. */
const WAITING_ADVICE: Record<string, { title: string; action: string }> = {
  petals_exhausted_manual_start: {
    title: '花瓣用完了，種花已經停了',
    action: '在手機上選一朵還有庫存的花並開始種花；助手不會自動開始種花。',
  },
  source_low: {
    title: '這朵花快用完了，但沒有可以換的花',
    action: '請手動換花或停止種花；助手不會自動停止種花。',
  },
  no_usable_entries: {
    title: '佇列裡沒有可以換的花',
    action: '補充花瓣、調整佇列，或手動處理；手機仍在種花。',
  },
  queue_exhausted: {
    title: '這一輪佇列已經種完',
    action: '調整佇列或開啟「循環」，助手才會繼續換花。',
  },
}

export function petalAttentionAdvice(status: PetalStatus | null): PetalAdvice | null {
  if (!status) return null
  const diagnostics = status.diagnostics
  if (status.state === 'needs_attention') {
    if (diagnostics.controller_last_error === 'runner_signature_invalid'
      || diagnostics.controller_error === 'runner_signature_invalid') {
      return {
        tone: 'error',
        title: '手機控制程式的簽章過期了',
        action: '免費簽章每 7 天要重簽一次。按下方「重簽控制程式」（約 3 分鐘，手機要在同一個 Wi-Fi），完成後再按「重新檢查並啟用」。',
        renew: true,
      }
    }
    const waitTimeout = petalControllerWaitTimeoutLabel(status)
    if (waitTimeout) return { tone: 'error', title: '等手機畫面等太久，這次檢查結束了', action: waitTimeout, renew: false }
    const known = ATTENTION_ADVICE[status.reason]
    if (known) return { tone: 'error', ...known, renew: false }
    const cause = diagnostics.controller_last_error ?? diagnostics.controller_error
    if (cause || controllerFailureStage(status.reason)) {
      const because = cause && cause !== 'unknown' ? `（原因：${petalControllerErrorLabel(cause)}）` : ''
      const retried = (diagnostics.controller_reconnect_attempt ?? 0) > 1
        ? `已自動重試 ${diagnostics.controller_reconnect_attempt} 次仍連不上${because}。` : because
      return {
        tone: 'error',
        title: '連不上手機控制程式',
        action: `${retried}確認 iPhone 已解鎖、和 Mac 在同一個 Wi-Fi，再按「重新檢查並啟用」。`,
        renew: false,
      }
    }
    return {
      tone: 'error',
      title: '換花助手停下來了',
      action: status.reason === 'needs_attention'
        ? '沒有更具體的原因；可展開下方「連線與辨識診斷」查看，處理後按「重新檢查並啟用」。'
        : `${petalReasonLabel(status.reason)} 處理後按「重新檢查並啟用」。`,
      renew: false,
    }
  }
  const waiting = status.enabled ? WAITING_ADVICE[status.reason] : undefined
  return waiting ? { tone: 'warn', ...waiting, renew: false } : null
}

/** Renew this long before the free profile expires. */
const RUNNER_RENEW_SUGGEST_SECONDS = 2 * 86_400

export interface PetalRunnerSummary {
  tone: 'ok' | 'warn' | 'error' | 'unknown'
  text: string
  suggestRenew: boolean
  expiresAt: number | null
}

function formatShortTimestamp(seconds: number): string {
  const date = new Date(seconds * 1_000)
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}/${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function formatTimeLeft(seconds: number): string {
  if (seconds >= 86_400) return `${Math.floor(seconds / 86_400)} 天`
  return `${Math.max(1, Math.floor(seconds / 3_600))} 小時`
}

export function petalRunnerSummary(info: PetalRunnerInfo | null, now = Date.now()): PetalRunnerSummary | null {
  if (!info) return null
  const expiresAt = info.profile.status !== 'unknown' && info.profile.expires_at !== null
    ? info.profile.expires_at
    : info.renewal.last_expires_at
  if (expiresAt === null) {
    return { tone: 'unknown', text: '控制程式簽章：到期時間未知（手機連上 GPS 後會讀取）', suggestRenew: false, expiresAt }
  }
  const left = expiresAt - now / 1_000
  const when = formatShortTimestamp(expiresAt)
  if (left <= 0) return { tone: 'error', text: `控制程式簽章已在 ${when} 過期`, suggestRenew: true, expiresAt }
  if (left < RUNNER_RENEW_SUGGEST_SECONDS) {
    return { tone: 'warn', text: `控制程式簽章剩 ${formatTimeLeft(left)}（${when} 到期），建議現在重簽`, suggestRenew: true, expiresAt }
  }
  return { tone: 'ok', text: `控制程式簽章還有 ${formatTimeLeft(left)}（${when} 到期）`, suggestRenew: false, expiresAt }
}

const RENEWAL_STEP_LABELS: Record<string, string> = {
  preparing: '準備重簽…',
  building: '重新簽署中（約 2 分鐘）…',
  installing: '安裝到手機中…',
  verifying: '確認中…',
}

const RENEWAL_ERROR_LABELS: Record<string, string> = {
  mac_required: '換花控制程式只能在 Mac 上重簽（每 7 天一次）。',
  xcode_missing: '這台 Mac 找不到 Xcode，無法重簽。',
  source_missing: '找不到控制程式原始碼（~/.locwarp/runner/source），無法重簽。',
  team_missing: '尚未設定 Apple 開發者團隊（~/.locwarp/runner/renewal.json），無法重簽。',
  assistant_running: '換花助手正在使用控制程式，請先停用再重簽。',
  mushroom_running: '找大菇正在使用控制程式，請等它結束再重簽。',
  account_signin_required: 'Xcode 的 Apple 帳號需要重新登入：打開 Xcode → 設定 → Accounts 登入後再試。',
  signing_failed: 'Apple 沒有發出新的簽章，請稍後再試；一直失敗就打開 Xcode 檢查帳號。',
  build_failed: '控制程式建置失敗，詳細記錄在 ~/.locwarp/runner/logs。',
  profile_unreadable: '讀不到新簽章的內容，這次沒有安裝。',
  not_extended: '新簽章的到期日沒有延後，這次沒有安裝。',
  device_not_in_profile: '新簽章沒有包含這支 iPhone，這次沒有安裝。',
  device_unreachable: '連不到 iPhone：確認手機已解鎖、和 Mac 在同一個 Wi-Fi 後再試。',
  device_locked: 'iPhone 鎖定中，解鎖後再試。',
  install_failed: '安裝到手機失敗，詳細記錄在 ~/.locwarp/runner/logs。',
  timeout: '重簽超過時間，這次沒有完成，請再試一次。',
  cancelled: '重簽被中斷了，請再試一次。',
  unknown: '重簽失敗，原因不明；詳細記錄在 ~/.locwarp/runner/logs。',
}

/** One line for the renewal progress or its last result (null when idle). */
export function petalRenewalLabel(renewal: PetalRunnerRenewal | null): string | null {
  if (!renewal) return null
  if (renewal.state === 'running') return RENEWAL_STEP_LABELS[renewal.step ?? 'preparing'] ?? '重簽中…'
  if (renewal.state === 'succeeded') {
    const until = renewal.expires_at !== null ? `，新簽章到 ${formatShortTimestamp(renewal.expires_at)}` : ''
    return `重簽完成${until}。可以按「重新檢查並啟用」了。`
  }
  if (renewal.state === 'failed') return RENEWAL_ERROR_LABELS[renewal.error ?? 'unknown'] ?? RENEWAL_ERROR_LABELS.unknown
  return null
}

export function petalRenewalUnavailableLabel(renewal: PetalRunnerRenewal | null): string | null {
  if (!renewal || renewal.ready || !renewal.unavailable_reason) return null
  return RENEWAL_ERROR_LABELS[renewal.unavailable_reason] ?? RENEWAL_ERROR_LABELS.unknown
}

export interface PetalNotice {
  key: string
  message: string
}

/** A desktop notice when the assistant newly stops or newly needs the player. */
export function petalStopNotice(previous: PetalStatus | null, next: PetalStatus | null): PetalNotice | null {
  if (!previous || !next) return null
  const advice = petalAttentionAdvice(next)
  if (!advice) return null
  const sameIncident = previous.session_id === next.session_id && previous.state === next.state
    && previous.reason === next.reason && petalAttentionAdvice(previous) !== null
  if (sameIncident) return null
  return {
    key: `petal:${next.session_id ?? 'none'}:${next.state}:${next.reason}`,
    message: `${advice.title}。${advice.action}`.slice(0, 280),
  }
}

export function petalRunnerNotice(summary: PetalRunnerSummary | null): PetalNotice | null {
  if (!summary || !summary.suggestRenew || summary.expiresAt === null) return null
  return {
    key: `runner:${Math.round(summary.expiresAt)}:${summary.tone}`,
    message: `${summary.text}。到 LocWarp 的花瓣頁按「重簽控制程式」，約 3 分鐘。`,
  }
}

/** "18 m/s（65 km/h）": route speeds in both units the player uses. */
export function petalSpeedLabel(speedMps: number | null | undefined): string {
  if (typeof speedMps !== 'number' || !Number.isFinite(speedMps) || speedMps <= 0) return '未在路線上'
  return `${Math.round(speedMps)} m/s（${Math.round(speedMps * 3.6)} km/h）`
}

export function petalPlantingRateLabel(status: PetalStatus | null): string {
  if (!status) return '未驗證'
  const perMinute = status.planting_rate.per_minute
  if (perMinute !== null) return `每分鐘 ${perMinute.toFixed(1)} 朵`
  return status.state === 'watching' ? '測量中（約 2 分鐘）' : '—'
}

export interface PetalSpeedRow {
  speed: string
  perMinute: string
  minutes: string
  best: boolean
}

/** Measured speeds, best first marked only when there is something to compare. */
export function petalSpeedComparison(rate: PetalPlantingRate | null | undefined): PetalSpeedRow[] {
  const rows = rate?.by_speed ?? []
  const best = Math.max(...rows.map((row) => row.per_minute))
  return rows.map((row) => ({
    speed: petalSpeedLabel(row.speed_mps),
    perMinute: `每分鐘 ${row.per_minute.toFixed(1)} 朵`,
    minutes: `實測 ${Math.round(row.minutes)} 分鐘`,
    best: rows.length > 1 && row.per_minute === best,
  }))
}

function diagnosticHasEvidence(diagnostics: PetalDiagnostics): boolean {
  return diagnostics.issues.length > 0
    || diagnostics.skipped.length > 0
    || diagnostics.frame_age_seconds !== null
    || diagnostics.planting !== null
    || diagnostics.observation_only !== null
    || diagnostics.needs_manual_check !== null
    || diagnostics.header_remaining !== null
    || diagnostics.wait_elapsed_seconds !== null
    || diagnostics.retry_in_seconds !== null
    || diagnostics.recovery_attempt !== null
    || diagnostics.max_recovery_attempts !== null
    || diagnostics.scan_phase !== null
    || diagnostics.scan_page !== null
    || diagnostics.scan_retry !== null
    || diagnostics.scan_max_retries !== null
    || diagnostics.scan_frame_names_changed !== null
    || diagnostics.scan_frame_max_y_delta !== null
    || diagnostics.scan_frame_count_before !== null
    || diagnostics.scan_frame_count_after !== null
    || diagnostics.source !== null
    || diagnostics.target !== null
    || diagnostics.action !== null
    || diagnostics.action_stage !== null
    || diagnostics.ack_at !== null
    || diagnostics.capture_seconds !== null
    || diagnostics.ocr_seconds !== null
    || diagnostics.total_seconds !== null
    || diagnostics.action_fresh !== null
    || diagnostics.observation_fresh !== null
    || diagnostics.selection_before !== null
    || diagnostics.selection_after !== null
    || diagnostics.queue_progress !== null
}

function diagnosticEntryGroups(diagnostics: PetalDiagnostics): React.ReactNode {
  return (
    <div className="petal-diagnostic-groups">
      {diagnostics.issues.length > 0 && (
        <div className="petal-diagnostic-group petal-diagnostic-blocking">
          <div className="petal-diagnostic-group-title">阻擋問題</div>
          <ul>
            {diagnostics.issues.map((entry, index) => (
              <li key={`issue-${entry.code}-${entry.flower ?? 'none'}-${index}`}>{petalDiagnosticEntryLabel(entry)}</li>
            ))}
          </ul>
        </div>
      )}
      {diagnostics.skipped.length > 0 && (
        <div className="petal-diagnostic-group petal-diagnostic-skipped">
          <div className="petal-diagnostic-group-title">略過的可選花</div>
          <ul>
            {diagnostics.skipped.map((entry, index) => (
              <li key={`skipped-${entry.code}-${entry.flower ?? 'none'}-${index}`}>{petalDiagnosticEntryLabel(entry)}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

function controllerDiagnosticHasEvidence(status: PetalStatus): boolean {
  const diagnostics = status.diagnostics
  return diagnostics.controller_stage !== null
    || diagnostics.controller_error !== null
    || diagnostics.controller_transport !== null
    || diagnostics.controller_elapsed_seconds !== null
    || diagnostics.controller_cleanup_error !== null
    || diagnostics.controller_last_error !== null
    || petalControllerWaitingReason(status) !== null
    || status.reason === 'checking_controller'
    || status.reason === 'controller_unavailable'
    || status.reason === 'runner_missing'
    || status.reason === 'runner_exited'
    || controllerFailureStage(status.reason) !== null
}

const PetalControllerDiagnosticsCard: React.FC<{
  status: PetalStatus
}> = ({ status }) => {
  if (!controllerDiagnosticHasEvidence(status)) return null

  const diagnostics = status.diagnostics
  const failedStage = controllerFailureStage(status.reason)
  const stage = failedStage ?? diagnostics.controller_stage
  const screenNotRead = status.observed_at === null && diagnostics.frame_age_seconds === null
  const waitingReason = petalControllerWaitingReason(status)
  const waitTimeout = petalControllerWaitTimeoutLabel(status)
  const failed = failedStage !== null
    || (!waitingReason && diagnostics.controller_error !== null)
    || diagnostics.controller_cleanup_error !== null
    || ['controller_unavailable', 'runner_missing', 'runner_exited'].includes(status.reason)
  const controllerReady = stage === 'ready' && !screenNotRead && !failed && !waitingReason
  const stageLabel = failed
    ? `失敗：${petalControllerStageLabel(stage)}`
    : `目前：${petalControllerStageLabel(stage)}`
  const reasonLabel = waitTimeout || petalReasonLabel(waitingReason ?? status.reason)
  const errorLabel = petalControllerErrorLabel(diagnostics.controller_error)
  const lastErrorLabel = petalControllerErrorLabel(diagnostics.controller_last_error)
  const cleanupErrorLabel = petalControllerCleanupErrorLabel(diagnostics.controller_cleanup_error)
  const transportLabel = petalControllerTransportLabel(diagnostics.controller_transport)

  return (
    <section className="petal-diagnostics" aria-label="手機控制通道診斷">
      <div className="petal-diagnostics-heading">
        <span className="petal-section-title">手機連線診斷</span>
        <strong className="petal-diagnostics-wait-label">
          {waitTimeout ? '等待畫面逾時' : failed ? (screenNotRead ? '連線未就緒' : '連線中斷') : waitingReason ? CONTROLLER_WAIT_LABELS[waitingReason] : controllerReady ? '連線已就緒' : '連線檢查中'}
        </strong>
      </div>

      <div className="petal-diagnostics-evidence">
        <div><span>目前／失敗階段</span><strong>{stageLabel}</strong></div>
        <div><span>狀態原因</span><strong>{reasonLabel || '未驗證'}</strong></div>
        <div><span>控制器原因</span><strong>{waitingReason ? '等待使用條件就緒' : errorLabel}</strong></div>
        <div><span>最近控制器原因</span><strong>{lastErrorLabel}</strong></div>
        <div><span>清理結果</span><strong>{cleanupErrorLabel}</strong></div>
        <div><span>耗時</span><strong>{formatSeconds(diagnostics.controller_elapsed_seconds)}</strong></div>
        <div><span>通道</span><strong>{transportLabel}</strong></div>
      </div>

      <p className="petal-assistant-reason">
        {waitTimeout ? '等待使用條件的時間已用完；這次檢查已停止，尚未開始 OCR 或觸控。'
          : failed
          ? screenNotRead
            ? '手機畫面尚未讀取；OCR 尚未開始，這不是辨識失敗。'
            : '控制通道中斷，保留最近畫面紀錄；觸控已暫停。'
          : waitingReason
            ? screenNotRead
              ? '手機畫面尚未讀取；解鎖並將遊戲切回前景後才會開始 OCR，目前正在等待使用條件就緒。'
              : '正在等待你解鎖並將遊戲切回前景；最近畫面保留作為紀錄，恢復後會重新讀取。'
          : controllerReady
            ? '控制通道已就緒，保留最近畫面紀錄供 OCR／只讀確認。'
            : screenNotRead
              ? '手機控制通道尚在確認；畫面讀取與 OCR 會在通道就緒後才開始。'
              : '手機控制通道尚在確認；保留最近畫面紀錄。'}
      </p>

      <div className={`petal-touch-safety ${failed ? 'is-paused' : ''}`}>
        <strong>{failed ? '觸控動作已暫停' : '觸控動作尚未開始'}</strong>
        <span>GPS 不受影響</span>
      </div>
    </section>
  )
}

const PetalDiagnosticsCard: React.FC<{
  status: PetalStatus
  receivedAt: number
  now: number
}> = ({ status, receivedAt, now }) => {
  const diagnostics = status.diagnostics
  const controllerFailed = controllerFailureStage(status.reason) !== null
    || diagnostics.controller_error !== null
    || diagnostics.controller_cleanup_error !== null
    || ['controller_unavailable', 'runner_missing', 'runner_exited'].includes(status.reason)
  const screenNotRead = status.observed_at === null && diagnostics.frame_age_seconds === null
  // A controller failure before the first frame is connection evidence only;
  // do not turn that state into an OCR/recognition failure message.
  if ((controllerFailed || petalControllerWaitingReason(status)) && screenNotRead) return null
  const frameAge = petalFrameAgeSeconds(status, receivedAt, now)
  const waitElapsed = petalWaitElapsedSeconds(diagnostics, receivedAt, now)
  const retryIn = petalRetryInSeconds(diagnostics, receivedAt, now)
  const waitingForRecovery = status.reason === 'inventory_or_screen_unverified'
  // A terminal status can retain the original recovery reason for incident
  // review.  Do not present its last retry value as a live countdown.
  const recoveryActive = petalRecoveryActive(status)
  const recoveryTelemetryActive = petalRecoveryTelemetryActive(status)
  const scanProgress = petalScanProgressLabel(status)
  const scanWaiting = SCAN_WAIT_REASONS.has(scanReason(status))
  const hasAction = diagnostics.action !== null
    || diagnostics.action_stage !== null
    || diagnostics.source !== null
    || diagnostics.target !== null
    || diagnostics.ack_at !== null
  const detailCount = diagnostics.issues.length + diagnostics.skipped.length
  const hasDetails = detailCount > 0
  const hasEvidence = diagnosticHasEvidence(diagnostics)

  if (!hasEvidence && !waitingForRecovery) return null

  const plantingLabel = diagnostics.planting === true
    ? '進行中'
    : diagnostics.planting === false
      ? '未開始'
      : '未驗證'
  const recoveryCount = recoveryTelemetryActive && (diagnostics.recovery_attempt !== null || diagnostics.max_recovery_attempts !== null)
    ? `${diagnostics.recovery_attempt ?? '—'}/${diagnostics.max_recovery_attempts ?? '—'}`
    : null
  const touchPaused = status.state === 'waiting'
    || status.state === 'needs_attention'
    || status.catalog.state === 'scanning'
    || scanWaiting
    || diagnostics.observation_only === true
    || recoveryActive
    || diagnostics.issues.length > 0
  const touchLabel = diagnostics.observation_only === true && status.enabled
    ? '只讀監看中，不重複點擊'
    : status.catalog.state === 'scanning' ? '掃描進行中，觸控動作已暫停'
      : touchPaused ? '觸控動作已暫停'
    : status.state === 'switching' || status.state === 'verifying'
      ? '觸控動作驗證中'
      : '觸控待命'

  return (
    <section className="petal-diagnostics" aria-label="OCR／畫面辨識診斷">
      <div className="petal-diagnostics-heading">
        <span className="petal-section-title">OCR／畫面辨識診斷</span>
        {scanWaiting
          ? <strong className="petal-diagnostics-wait-label">等待頁面穩定</strong>
          : recoveryActive && <strong className="petal-diagnostics-wait-label">辨識恢復中</strong>}
      </div>

      <div className="petal-diagnostics-evidence">
        <div><span>畫面</span><strong>{frameAge === null ? '未驗證' : `${Math.round(frameAge)} 秒前`}</strong></div>
        <div><span>種花</span><strong>{plantingLabel}</strong></div>
        <div><span>標題數量</span><strong>{diagnostics.header_remaining ?? '未驗證'}</strong></div>
        {recoveryCount !== null && <div><span>選單整理次數</span><strong>{recoveryCount}</strong></div>}
        <div><span>擷取耗時</span><strong>{formatDuration(diagnostics.capture_seconds)}</strong></div>
        <div><span>OCR 耗時</span><strong>{formatDuration(diagnostics.ocr_seconds)}</strong></div>
        <div><span>總耗時</span><strong>{formatDuration(diagnostics.total_seconds)}</strong></div>
        <div><span>觀察畫面</span><strong>{evidenceFreshLabel(diagnostics.observation_fresh)}</strong></div>
        <div><span>操作畫面</span><strong>{evidenceFreshLabel(diagnostics.action_fresh)}</strong></div>
        {(diagnostics.scan_phase !== null || diagnostics.scan_page !== null) && (
          <div><span>掃描階段／頁面</span><strong>{petalScanPhaseLabel(diagnostics.scan_phase)} · {diagnostics.scan_page === null ? '未驗證' : `第 ${diagnostics.scan_page} 頁`}</strong></div>
        )}
        {(diagnostics.scan_retry !== null || diagnostics.scan_max_retries !== null) && (
          <div><span>掃描重試</span><strong>{diagnostics.scan_retry ?? '—'}/{diagnostics.scan_max_retries ?? '—'}</strong></div>
        )}
      </div>

      {scanProgress && (
        <div className="petal-diagnostics-retry petal-scan-progress" role="status" aria-live="polite">
          <strong>{scanWaiting ? '等待掃描頁面穩定' : '掃描進度'}</strong>
          <span>{scanProgress}</span>
        </div>
      )}

      {recoveryTelemetryActive && !scanProgress && (
        <div className="petal-diagnostics-retry">
          <strong>等待辨識恢復</strong>
          <span>已等待 {formatSeconds(waitElapsed)} · 下次辨識 {formatSeconds(retryIn)}</span>
        </div>
      )}

      {status.enabled && diagnostics.needs_manual_check === true && (
        <p className="petal-assistant-reason">助手仍在低頻只讀監看。請保持手機解鎖並顯示普通花瓣選單；辨識恢復後會接續，不必重新啟用。</p>
      )}

      {hasDetails && (detailCount > DIAGNOSTIC_COLLAPSE_LIMIT ? (
        <details className="petal-diagnostic-details">
          <summary>查看辨識細節（阻擋 {diagnostics.issues.length}、略過 {diagnostics.skipped.length}）</summary>
          {diagnosticEntryGroups(diagnostics)}
        </details>
      ) : diagnosticEntryGroups(diagnostics))}

      {hasAction && (
        <div className="petal-diagnostic-action">
          <div><span>最近動作</span><strong>{actionLabel(diagnostics.action)} · {actionStageLabel(diagnostics.action_stage)}</strong></div>
          <div><span>來源 → 目標</span><strong>{formatDiagnosticFlower(diagnostics.source)} → {formatDiagnosticFlower(diagnostics.target)}</strong></div>
          <div><span>ACK</span><strong>{formatPetalTimestamp(diagnostics.ack_at)}</strong></div>
        </div>
      )}

      {(diagnostics.selection_before !== null || diagnostics.selection_after !== null) && (
        <div className="petal-diagnostic-action">
          <div><span>操作前選取</span><strong>{formatDiagnosticFlower(diagnostics.selection_before)}</strong></div>
          <div><span>操作後選取</span><strong>{formatDiagnosticFlower(diagnostics.selection_after)}</strong></div>
        </div>
      )}

      <div className={`petal-touch-safety ${touchPaused ? 'is-paused' : ''}`}>
        <strong>{touchLabel}</strong>
        <span>GPS 不受影響</span>
      </div>
    </section>
  )
}

function inventoryLabel(count: number | null | undefined): string {
  return typeof count === 'number' && Number.isFinite(count) ? String(count) : '未辨識'
}

type PetalQueueSortMode = 'menu' | 'count' | 'ordinary'

const PETAL_QUEUE_SORT_LABELS: Record<PetalQueueSortMode, string> = {
  menu: '選單順序',
  count: '庫存多到少',
  ordinary: '普通花優先',
}

const QUEUE_PROGRESS_STATE_LABELS: Record<PetalQueueProgressEntry['state'], string> = {
  current: '目前',
  ready: '可用',
  low: '庫存偏低',
  empty: '已耗盡',
  skipped: '已略過',
  not_found: '未找到',
  unknown: '未驗證',
}

function catalogMenuSortKey(entry: PetalCatalog['entries'][number], fallback: number): [number, number, number, number, string] {
  const location = entry.location
  const page = location?.page ?? location?.page_index ?? Number.MAX_SAFE_INTEGER
  const row = location?.row ?? location?.view_rank ?? Number.MAX_SAFE_INTEGER
  const column = location?.column ?? Number.MAX_SAFE_INTEGER
  return [page, row, column, fallback, entry.id]
}

function compareTuple(left: [number, number, number, number, string], right: [number, number, number, number, string]): number {
  for (const index of [0, 1, 2, 3] as const) {
    if (left[index] !== right[index]) return left[index] - right[index]
  }
  return left[4].localeCompare(right[4], 'zh-Hant')
}

function catalogEntryCount(entry: PetalCatalog['entries'][number] | undefined): number | null {
  if (!entry || entry.count === null || !entry.count_verified || entry.count_stale || entry.current === false) return null
  return entry.count
}

function sortCatalogEntries(entries: PetalCatalog['entries'], mode: PetalQueueSortMode): PetalCatalog['entries'] {
  return entries.map((entry, index) => ({ entry, index })).sort((left, right) => {
    if (mode === 'count') {
      const leftCount = catalogEntryCount(left.entry)
      const rightCount = catalogEntryCount(right.entry)
      if (leftCount !== null || rightCount !== null) {
        if (leftCount === null) return 1
        if (rightCount === null) return -1
        if (leftCount !== rightCount) return rightCount - leftCount
      }
    } else if (mode === 'ordinary' && left.entry.ordinary !== right.entry.ordinary) {
      return left.entry.ordinary ? -1 : 1
    }
    return compareTuple(catalogMenuSortKey(left.entry, left.index), catalogMenuSortKey(right.entry, right.index))
  }).map(({ entry }) => entry)
}

function sortQueueEntries(entries: PetalQueueEntry[], catalog: PetalCatalog, mode: PetalQueueSortMode): PetalQueueEntry[] {
  const indexById = new Map(catalog.entries.map((entry, index) => [entry.id, { entry, index }]))
  return entries.map((entry, index) => ({ entry, index })).sort((left, right) => {
    const leftCatalog = indexById.get(left.entry.flower_id)
    const rightCatalog = indexById.get(right.entry.flower_id)
    if (mode === 'count') {
      const leftCount = catalogEntryCount(leftCatalog?.entry)
      const rightCount = catalogEntryCount(rightCatalog?.entry)
      if (leftCount !== null || rightCount !== null) {
        if (leftCount === null) return 1
        if (rightCount === null) return -1
        if (leftCount !== rightCount) return rightCount - leftCount
      }
    } else if (mode === 'ordinary' && leftCatalog?.entry.ordinary !== rightCatalog?.entry.ordinary) {
      return leftCatalog?.entry.ordinary ? -1 : 1
    }
    if (leftCatalog && rightCatalog) {
      return compareTuple(catalogMenuSortKey(leftCatalog.entry, leftCatalog.index), catalogMenuSortKey(rightCatalog.entry, rightCatalog.index))
    }
    if (leftCatalog) return -1
    if (rightCatalog) return 1
    return left.index - right.index
  }).map(({ entry }) => entry)
}

function catalogAgeSeconds(catalog: PetalCatalog, now = Date.now()): number | null {
  if (catalog.age_seconds !== null && Number.isFinite(catalog.age_seconds)) return Math.max(0, catalog.age_seconds)
  if (catalog.updated_at === null || !Number.isFinite(catalog.updated_at)) return null
  const milliseconds = catalog.updated_at > 1_000_000_000_000 ? catalog.updated_at : catalog.updated_at * 1_000
  return Math.max(0, (now - milliseconds) / 1_000)
}

export function petalCatalogAgeLabel(catalog: PetalCatalog, now = Date.now()): string {
  const age = catalogAgeSeconds(catalog, now)
  if (age === null) return '上次掃描時間未驗證 · 參考值'
  const days = Math.floor(age / 86_400)
  if (days > 0) return `上次掃描 ${days} 天前 · ${age > PETAL_COUNT_TTL_SECONDS ? '參考值' : '可用參考'}`
  const hours = Math.floor(age / 3_600)
  if (hours > 0) return `上次掃描 ${hours} 小時前 · ${age > PETAL_COUNT_TTL_SECONDS ? '參考值' : '可用參考'}`
  return `上次掃描 ${Math.max(0, Math.floor(age / 60))} 分鐘前 · ${age > PETAL_COUNT_TTL_SECONDS ? '參考值' : '可用參考'}`
}

function catalogIsStale(catalog: PetalCatalog, now = Date.now()): boolean {
  const age = catalogAgeSeconds(catalog, now)
  return age !== null && age > PETAL_COUNT_TTL_SECONDS
}

function formatPetalEstimateMinutes(petals: number, perMinute = PETALS_PER_MINUTE): string {
  if (!Number.isFinite(petals) || petals <= 0) return '約 0 分鐘'
  const minutes = petals / (perMinute > 0 ? perMinute : PETALS_PER_MINUTE)
  if (minutes < 60) return `約 ${Math.ceil(minutes)} 分鐘`
  const hours = Math.floor(minutes / 60)
  const rest = Math.ceil(minutes - hours * 60)
  return rest > 0 ? `約 ${hours} 小時 ${rest} 分鐘` : `約 ${hours} 小時`
}

function queueSummary(queue: PetalQueue | null, catalog: PetalCatalog): { known: number; usable: number; unknown: number } {
  if (!queue) return { known: 0, usable: 0, unknown: 0 }
  return queue.entries.reduce((summary, queueEntry) => {
    const entry = catalog.entries.find((candidate) => candidate.id === queueEntry.flower_id)
    const catalogCount = catalogEntryCount(entry)
    // The top-level status inventory has no per-entry observed_at/TTL. It is
    // display telemetry only and must not turn an unknown/stale catalog row
    // into a usable-petals or time estimate.
    const count = catalogCount
    if (count === null) return { ...summary, unknown: summary.unknown + 1 }
    return {
      ...summary,
      known: summary.known + count,
      usable: summary.usable + Math.max(0, count - queueEntry.reserve - PETAL_THRESHOLD),
    }
  }, { known: 0, usable: 0, unknown: 0 })
}

export function petalQueueProgressPosition(progress: PetalQueueProgress): string {
  const position = progress.position === null ? '—' : String(progress.position)
  return `${position}/${progress.total}`
}

const PETAL_PROGRESS_ACTIVE_STATES = new Set<PetalState>([
  'starting', 'watching', 'waiting', 'switching', 'verifying', 'stopping',
])

export function petalQueueProgressIsActive(status: Pick<PetalStatus, 'state' | 'worker_running'>): boolean {
  return status.worker_running === true && PETAL_PROGRESS_ACTIVE_STATES.has(status.state)
}

const CATALOG_STATE_LABELS: Record<PetalCatalog['state'], string> = {
  idle: '尚未掃描', scanning: '掃描中', complete: '掃描完成（證據已齊）', partial: '部分完成', failed: '掃描未完成',
}

function catalogCoverageComplete(catalog: PetalCatalog): boolean {
  return catalog.coverage.top_confirmed === true
    && catalog.coverage.bottom_confirmed === true
    && catalog.coverage.slot_evidence === true
    && catalog.coverage.unresolved_slots.length === 0
    && catalog.coverage.continuity_gaps === 0
    && catalog.coverage.complete === true
}

function catalogCoverageStage(status: Pick<PetalStatus, 'catalog' | 'diagnostics'>): string {
  const restoring = status.catalog.reason === 'restoring_source'
  if (restoring) return '回到原花種並補掃漏格'
  const phase = status.diagnostics.scan_phase
  if (phase) return petalScanPhaseLabel(phase)
  if (status.catalog.state === 'scanning') return '掃描中'
  if (status.catalog.coverage.slot_evidence !== true) return '等待卡位證據'
  if (status.catalog.coverage.continuity_gaps > 0) return '索引連續性待確認'
  if (status.catalog.coverage.unresolved_slots.length > 0) return '等待未解析卡位'
  if (status.catalog.coverage.bottom_confirmed === true) return '已確認頁尾'
  if (status.catalog.coverage.top_confirmed === true) return '已確認頂端'
  return '未驗證'
}

function catalogEntryCountLabel(entry: PetalCatalog['entries'][number]): string {
  if (entry.count === null) {
    return entry.count_stale || entry.current === false ? '舊資料' : '未驗證'
  }
  if (entry.count_stale) return `${entry.count}（舊資料）`
  if (entry.count === 0) return entry.count_verified ? '0（已確認）' : '0（未驗證）'
  return entry.count_verified ? `${entry.count}` : `${entry.count}（未驗證）`
}

function catalogEntryEligibilityLabel(entry: PetalCatalog['entries'][number]): string {
  if (!entry.identity_verified) return '身分未驗證，不能加入'
  if (entry.count_stale || entry.current === false) return '舊資料；需本次掃描／換花前重新確認（庫存已過期）'
  if (!entry.count_verified || entry.count === null) return '庫存未驗證，不能作為換花依據'
  if (entry.count === 0) return '已確認 0 片，會跳過'
  return '可加入；換花前仍會再次確認'
}

function catalogEntryDescription(entry: PetalCatalog['entries'][number], queued: boolean): string {
  const kind = entry.ordinary ? '普通花' : '特殊花，需手動加入'
  if (queued) return `${kind} · 已在佇列 · ${catalogEntryEligibilityLabel(entry)}`
  return `${kind} · ${catalogEntryEligibilityLabel(entry)}`
}

function catalogScanStateLabel(status: PetalStatus): string {
  const { catalog } = status
  if (catalog.state === 'complete' && !catalogCoverageComplete(catalog)) return '已讀取，但完整性未驗證'
  return CATALOG_STATE_LABELS[catalog.state]
}

export function petalCatalogCoverageLabel(status: Pick<PetalStatus, 'catalog' | 'diagnostics'>): string {
  const coverage = status.catalog.coverage
  const pages = coverage.pages_seen > 0 ? `已讀取 ${coverage.pages_seen} 頁` : '頁數未驗證'
  const unresolved = coverage.unresolved_slots.length > 0
    ? `未解析／可能遮蔽 ${coverage.unresolved_slots.length} 個卡位`
    : '未解析卡位 0'
  const slots = coverage.seen_slots > 0
    ? `已觀察 ${coverage.seen_slots} 個卡位，已辨識 ${coverage.recognized_slots} 個，空卡位 ${coverage.empty_slots} 個`
    : '卡位總數未驗證'
  const continuity = coverage.continuity_gaps > 0
    ? ` · 連續性缺口 ${coverage.continuity_gaps}`
    : ''
  const edge = coverage.top_confirmed === true && coverage.bottom_confirmed === true
    ? '頂端與頁尾已確認'
    : coverage.bottom_confirmed === true
      ? '頁尾已確認，頂端未驗證'
      : coverage.top_confirmed === true
        ? '頂端已確認，尚未到頁尾'
        : '頂端與頁尾尚未確認'
  const currentPage = status.diagnostics.scan_page === null
    ? ''
    : status.catalog.state === 'scanning'
      ? ` · 目前第 ${status.diagnostics.scan_page} 頁`
      : ` · 上次讀取第 ${status.diagnostics.scan_page} 頁`
  return `${catalogCoverageStage(status)} · ${pages} · ${edge} · ${slots} · ${unresolved}${continuity}${currentPage}`
}

function queueFlowerLabel(flowerId: string, catalog: PetalCatalog): string {
  return catalog.entries.find((entry) => entry.id === flowerId)?.name ?? flowerLabel(flowerId)
}

const PetalReserveInput: React.FC<{
  entry: PetalQueueEntry
  revision: number
  name: string
  disabled: boolean
  onChange: (reserve: number, revision: number) => void
}> = ({ entry, revision, name, disabled, onChange }) => {
  const [draft, setDraft] = useState(String(entry.reserve))
  const [editRevision, setEditRevision] = useState<number | null>(null)
  useEffect(() => {
    if (editRevision === null) setDraft(String(entry.reserve))
    else if (draft !== '' && Number(draft) === entry.reserve) setEditRevision(null)
  }, [entry.reserve, draft, editRevision])
  const value = /^\d+$/.test(draft) ? Number(draft) : NaN
  const valid = Number.isSafeInteger(value) && value >= 0 && value <= 10_000
  const changed = draft !== String(entry.reserve)
  return (
    <form className="petal-reserve" onSubmit={(event) => {
      event.preventDefault()
      if (valid && changed && !disabled) onChange(value, editRevision ?? revision)
    }}>
      <label>
        <span>額外保留</span>
        <input type="number" min="0" max="10000" step="1" inputMode="numeric"
          value={draft} disabled={disabled} aria-label={`${name}額外保留片數`}
          aria-invalid={changed && !valid}
          onChange={(event) => {
            if (editRevision === null) setEditRevision(revision)
            setDraft(event.target.value)
          }}
          onKeyDown={(event) => {
            if (event.key === 'Escape') { setDraft(String(entry.reserve)); setEditRevision(null) }
          }} />
        <span>片</span>
      </label>
      {changed && <button type="submit" className="petal-mini-button" disabled={!valid || disabled}>套用</button>}
      {changed && !valid && <small className="petal-inline-error">請輸入 0–10000 的整數</small>}
    </form>
  )
}

const PetalQueueProgressCard: React.FC<{
  progress: PetalQueueProgress
  catalog: PetalCatalog
  live: boolean
}> = ({ progress, catalog, live }) => (
  <section className="petal-queue-progress" aria-label="換花執行進度" aria-live="polite">
    <div className="petal-editor-heading">
      <div><span className="petal-section-title">執行進度</span><small>{progress.finished ? '這一輪已完成' : live ? '依後端最新安全狀態更新' : '最後進度；工作已停止'}</small></div>
      <span className={`petal-status-badge ${progress.finished ? 'tone-ok' : live ? 'tone-busy' : 'tone-unknown'}`}>{progress.finished ? '已完成' : live ? '進行中' : '已停止'}</span>
    </div>
    <div className="petal-queue-progress-summary">
      <span><small>目前</small><strong>{progress.current ? queueFlowerLabel(progress.current, catalog) : '未驗證'}</strong></span>
      <span><small>下一朵</small><strong>{progress.next ? queueFlowerLabel(progress.next, catalog) : progress.finished ? '本輪已完成' : '未驗證'}</strong></span>
      <span><small>位置</small><strong>{petalQueueProgressPosition(progress)}</strong></span>
    </div>
    {progress.locate && (
      <p className="petal-queue-progress-locate" role="status">
        正在尋找「{queueFlowerLabel(progress.locate.target, catalog)}」：已耗時 {formatSeconds(progress.locate.elapsed)}／預算 {formatSeconds(progress.locate.budget)}
      </p>
    )}
    {progress.entries.length > 0 && (
      <div className="petal-queue-progress-chips" aria-label="各花種狀態">
        {progress.entries.map((entry) => (
          <span key={entry.flower_id} className={`petal-queue-progress-chip state-${entry.state}`}>
            {queueFlowerLabel(entry.flower_id, catalog)} · {QUEUE_PROGRESS_STATE_LABELS[entry.state]}
            {entry.last_count !== null ? ` · ${entry.last_count} 片` : ''}
          </span>
        ))}
      </div>
    )}
  </section>
)

const PetalInventoryEditor: React.FC<{
  status: PetalStatus
  canEdit: boolean
  canScan: boolean
  scanDisabledReason: string | null
  saving: boolean
  scanning: boolean
  notice: string | null
  draftReset: number
  onScan: () => void
  onQueueSave: (queue: PetalQueue) => void
}> = ({ status, canEdit, canScan, scanDisabledReason, saving, scanning, notice, draftReset, onScan, onQueueSave }) => {
  const [search, setSearch] = useState('')
  const measuredPerMinute = status.planting_rate.per_minute
  const [draggedId, setDraggedId] = useState<string | null>(null)
  const [dropIndex, setDropIndex] = useState<number | null>(null)
  const [draftQueue, setDraftQueue] = useState<PetalQueue | null>(status.queue)
  const [draftDirty, setDraftDirty] = useState(false)
  const [bulkMinimum, setBulkMinimum] = useState(String(BULK_ADD_DEFAULT_MINIMUM))
  const [bulkReserve, setBulkReserve] = useState('0')
  const [sortMode, setSortMode] = useState<PetalQueueSortMode>('menu')
  const { catalog, queue } = status
  useEffect(() => {
    if (!draftDirty) setDraftQueue(queue)
  }, [queue, draftDirty])
  useEffect(() => {
    setDraftQueue(queue)
    setDraftDirty(false)
  }, [draftReset])

  const workingQueue = draftQueue ?? queue
  const catalogEntries = sortCatalogEntries(
    catalog.entries.filter((entry) => entry.name.toLocaleLowerCase().includes(search.trim().toLocaleLowerCase())),
    sortMode,
  )
  const scanActive = scanning || catalog.state === 'scanning'
  const scanProgress = petalScanProgressLabel(status)
  const coverageSummary = petalCatalogCoverageLabel(status)
  const staleEntryCount = catalog.entries.filter((entry) => entry.count_stale || entry.current === false).length
  const zeroStockCount = catalog.entries.filter((entry) => entry.count === 0 && entry.count_verified).length
  const unavailableCount = catalog.entries.filter((entry) => entry.count === null && entry.current !== false).length
  const ageStale = catalogIsStale(catalog)
  const summary = queueSummary(workingQueue, catalog)
  const bulkMinimumValue = /^\d+$/.test(bulkMinimum) ? Number(bulkMinimum) : NaN
  const bulkReserveValue = /^\d+$/.test(bulkReserve) ? Number(bulkReserve) : NaN
  const validBulkMinimum = Number.isSafeInteger(bulkMinimumValue) && bulkMinimumValue >= 0 && bulkMinimumValue <= 1_000_000
  const validBulkReserve = Number.isSafeInteger(bulkReserveValue) && bulkReserveValue >= 0 && bulkReserveValue <= 10_000
  const serverDraftRevisionChanged = Boolean(draftDirty && queue && workingQueue && queue.revision !== workingQueue.revision)

  const updateDraft = (next: PetalQueue) => {
    setDraftQueue({ ...next, entries: [...next.entries] })
    setDraftDirty(true)
  }

  const changeOrder = (from: number, to: number) => {
    if (!workingQueue || !canEdit) return
    const entries = movePetalQueueEntry(workingQueue.entries, from, to)
    if (entries !== workingQueue.entries) updateDraft({ ...workingQueue, entries })
  }
  const queuePending = Boolean(status.worker_running && queue && queue.applied_revision !== queue.revision)

  return (
    <>
      {status.diagnostics.queue_progress && <PetalQueueProgressCard progress={status.diagnostics.queue_progress} catalog={catalog} live={petalQueueProgressIsActive(status)} />}
      <section className="petal-queue-card" aria-label="換花佇列" aria-busy={saving}>
        <div className="petal-editor-heading">
          <div><span className="petal-section-title">換花佇列</span><small>先在本機草稿調整，按一次「儲存佇列」才送出</small></div>
          <span className={`petal-status-badge ${queuePending ? 'tone-busy' : 'tone-unknown'}`}>
            {!workingQueue ? '尚未讀取' : saving ? '儲存中…' : draftDirty ? '本機草稿' : queuePending ? '待安全時機套用' : status.worker_running ? '已套用' : '已儲存'}
          </span>
        </div>
        <p className="petal-editor-help">剩餘 ≤ {PETAL_THRESHOLD} 片時依序換花；設定「額外保留」後，會提早在保留量加 {PETAL_THRESHOLD} 片時換花。</p>
        {(scanning || catalog.state === 'scanning') && <p className="petal-editor-help" role="status">逐頁掃描期間暫停佇列編輯；掃描結束或停止後可再調整順序。已送出的換花不會被回溯。</p>}
        {serverDraftRevisionChanged && <p className="petal-queue-notice" role="status">伺服器已有較新的佇列版本；保留本機草稿，儲存時若發生衝突會重新載入，絕不覆寫新版本。</p>}
        {!workingQueue ? (
          <p className="petal-empty-history">尚未取得可信佇列，等待後端狀態更新。</p>
        ) : (
          <>
            <ol className="petal-queue-list" aria-label="花種順序">
              {workingQueue.entries.map((entry, index) => {
                const name = queueFlowerLabel(entry.flower_id, catalog)
                const flower = catalog.entries.find((item) => item.id === entry.flower_id)
                const count = flower ? catalogEntryCount(flower) : null
                const current = petalFlowerMatches(status.current_flower, entry.flower_id)
                const queueEvidence = flower
                  ? catalogEntryEligibilityLabel(flower)
                  : '目前掃描未收錄；換花前需要重新確認'
                return (
                  <li key={entry.flower_id} className={`petal-queue-row ${current ? 'is-current' : ''} ${dropIndex === index ? 'is-drop-target' : ''}`}
                    onDragOver={(event) => {
                      if (!canEdit || !draggedId) return
                      event.preventDefault()
                      event.dataTransfer.dropEffect = 'move'
                      setDropIndex(index)
                    }}
                    onDrop={(event) => {
                      event.preventDefault()
                      if (draggedId && canEdit) changeOrder(workingQueue.entries.findIndex((item) => item.flower_id === draggedId), index)
                      setDraggedId(null)
                      setDropIndex(null)
                    }}>
                    <div className="petal-queue-row-heading">
                      <button type="button" className="petal-drag-handle" disabled={!canEdit} draggable={canEdit}
                        aria-label={`拖曳${name}調整順序，或按 Alt 加上下方向鍵`} title="拖曳排序；Alt + 上／下方向鍵"
                        onDragStart={(event) => {
                          event.dataTransfer.setData('text/plain', entry.flower_id)
                          event.dataTransfer.effectAllowed = 'move'
                          setDraggedId(entry.flower_id)
                        }}
                        onDragEnd={() => { setDraggedId(null); setDropIndex(null) }}
                        onKeyDown={(event) => {
                          if (event.altKey && (event.key === 'ArrowUp' || event.key === 'ArrowDown')) {
                            event.preventDefault()
                            changeOrder(index, index + (event.key === 'ArrowUp' ? -1 : 1))
                          }
                        }}>⠿</button>
                      <span className="petal-queue-position">{index + 1}</span>
                      <span className="petal-queue-name"><strong>{name}</strong>
                        <small>{current ? '目前選取 · ' : ''}庫存 {flower ? catalogEntryCountLabel(flower) : inventoryLabel(count)} · {queueEvidence}{flower && !flower.ordinary ? ' · 特殊花' : ''}</small>
                      </span>
                      <span className="petal-queue-order-buttons">
                        <button type="button" className="petal-mini-button" disabled={!canEdit || index === 0} aria-label={`將${name}上移`} onClick={() => changeOrder(index, index - 1)}>↑</button>
                        <button type="button" className="petal-mini-button" disabled={!canEdit || index === workingQueue.entries.length - 1} aria-label={`將${name}下移`} onClick={() => changeOrder(index, index + 1)}>↓</button>
                        <button type="button" className="petal-mini-button" disabled={!canEdit || index === 0} aria-label={`將${name}移到最上方`} onClick={() => changeOrder(index, 0)}>頂</button>
                        <button type="button" className="petal-mini-button" disabled={!canEdit || index === workingQueue.entries.length - 1} aria-label={`將${name}移到最下方`} onClick={() => changeOrder(index, workingQueue.entries.length - 1)}>底</button>
                      </span>
                    </div>
                    <div className="petal-queue-row-controls">
                      <PetalReserveInput key={`${entry.flower_id}-${draftReset}`} entry={entry} revision={workingQueue.revision} name={name} disabled={!canEdit}
                        onChange={(reserve, revision) => updateDraft({ ...workingQueue, revision, entries: workingQueue.entries.map((item, position) => position === index ? { ...item, reserve } : item) })} />
                      <button type="button" className="petal-remove-button" disabled={!canEdit} aria-label={`從佇列移除${name}`}
                        onClick={() => updateDraft({ ...workingQueue, entries: workingQueue.entries.filter((_, position) => position !== index) })}>移除</button>
                    </div>
                  </li>
                )
              })}
            </ol>
            {workingQueue.entries.length === 0 && <p className="petal-empty-history">佇列還沒有花種。請從下方花種庫加入。</p>}
            <label className="petal-repeat-toggle">
              <input type="checkbox" checked={workingQueue.repeat} disabled={!canEdit}
                onChange={(event) => updateDraft({ ...workingQueue, repeat: event.target.checked })} />
              <span><strong>循環使用佇列內可用庫存</strong><small>{workingQueue.repeat ? '走完一輪後回到前面；只使用換花前重新確認的庫存，跳過舊資料、未辨識與已確認 0 片。' : '走完一輪後停止換花，手機種花狀態保持原狀。'}</small></span>
            </label>
            <div className="petal-queue-bulk-controls">
              <label><span>全部額外保留</span><input type="number" min="0" max="10000" step="1" inputMode="numeric" value={bulkReserve}
                disabled={!canEdit} aria-label="全部花種額外保留片數" aria-invalid={bulkReserve !== '' && !validBulkReserve}
                onChange={(event) => setBulkReserve(event.target.value)} /></label>
              <button type="button" className="petal-mini-button" disabled={!canEdit || !validBulkReserve}
                onClick={() => updateDraft({ ...workingQueue, entries: workingQueue.entries.map((entry) => ({ ...entry, reserve: bulkReserveValue })) })}>套用到全部</button>
              <button type="button" className="petal-mini-button" disabled={!canEdit || workingQueue.entries.length < 2}
                onClick={() => updateDraft({ ...workingQueue, entries: sortQueueEntries(workingQueue.entries, catalog, sortMode) })}>套用排序</button>
            </div>
            <div className="petal-queue-summary" aria-live="polite">
              <strong>{workingQueue.entries.length} 個花種 · 已知可用 {summary.usable} 片</strong>
              <span>{measuredPerMinute !== null
                ? `${formatPetalEstimateMinutes(summary.usable, measuredPerMinute)}（依實測每分鐘 ${measuredPerMinute.toFixed(1)} 片）`
                : `${formatPetalEstimateMinutes(summary.usable)}（以每分鐘 6 片估算）`}{summary.unknown > 0 ? ` · ${summary.unknown} 筆庫存未驗證` : ''}</span>
            </div>
            <button type="button" className="petal-action-button petal-save-queue-button" disabled={!canEdit || !draftDirty || saving}
              onClick={() => onQueueSave(workingQueue)}>{saving ? '儲存佇列中…' : draftDirty ? '儲存佇列' : '佇列沒有未儲存變更'}</button>
            <p className="petal-editor-help">草稿只保留在目前畫面，關閉或重新載入前請先儲存。409 衝突只載入最新佇列，不會自動重送舊草稿；特殊花需明確加入。</p>
          </>
        )}
        <div className="petal-queue-notice" role="status" aria-live="polite">{notice}</div>
      </section>

      <section className="petal-catalog-card" aria-label="花種庫">
        <div className="petal-editor-heading">
          <div><span className="petal-section-title">花種索引</span><small>{catalog.entries.length} 筆已辨識 · {catalog.coverage.pages_seen > 0 ? `已讀取 ${catalog.coverage.pages_seen} 頁` : '頁數未驗證'}</small></div>
          <span className={`petal-status-badge ${scanActive ? 'tone-busy' : catalog.state === 'complete' && catalogCoverageComplete(catalog) ? 'tone-ok' : 'tone-unknown'}`}>{scanning ? '啟動掃描…' : catalogScanStateLabel(status)}</span>
        </div>
        <p className="petal-editor-help">建議開始種花前掃描。請先展開手機的花瓣選單；助手會從頂端逐頁捲動到頁尾，最多 10 分鐘，可隨時停止。到達頁尾不等於每個卡位都已辨識。</p>
        <p className="petal-editor-help">掃描本身不選花、不開始或停止種花，也不改動 GPS。</p>
        <div className={`petal-catalog-coverage ${ageStale ? 'is-stale' : ''}`} aria-live={scanActive ? 'polite' : undefined}>
          <strong>掃描範圍</strong>
          <span>{coverageSummary}</span>
          <span className="petal-catalog-age">{petalCatalogAgeLabel(catalog)}{ageStale ? '；請重新掃描確認' : ''}</span>
          <div className="petal-catalog-coverage-grid">
            <span><small>已辨識</small><strong>{catalog.entries.length}</strong></span>
            <span><small>未解析／遮蔽</small><strong>{catalog.coverage.unresolved_slots.length}</strong></span>
            <span><small>庫存未讀到</small><strong>{unavailableCount}</strong></span>
            <span><small>已確認 0 片</small><strong>{zeroStockCount}</strong></span>
            <span><small>舊資料</small><strong>{staleEntryCount}</strong></span>
          </div>
        </div>
        <button type="button" className="petal-action-button petal-scan-button" disabled={!canScan || scanActive} onClick={onScan}>
          {scanActive ? '正在逐頁掃描…' : catalogNeedsRescan(status) ? '重新掃描確認' : catalog.entries.length ? '重新掃描花種庫' : '掃描花種庫'}
        </button>
        {scanActive && <p className="petal-editor-help" role="status" aria-live="polite">{scanProgress || '正在逐頁掃描，等待畫面穩定後繼續。'} 若要停止，按上方「停用自動換花」；掃描會保留已辨識結果，不會停止手機種花或 GPS。</p>}
        {!scanActive && !canScan && scanDisabledReason && <p className="petal-scan-blocked" role="status">{scanDisabledReason}</p>}
        {(catalog.state === 'partial' || catalog.state === 'failed') && <p className="petal-assistant-reason">掃描未完成，已保留 {catalog.entries.length} 筆可辨識結果；未解析／遮蔽卡位不會假設為 0，也不會自動加入佇列。請按「重新掃描確認」補齊。</p>}
        {catalog.reason && catalog.state !== 'idle' && <p className="petal-editor-help">{petalReasonLabel(catalog.reason)}</p>}
        {catalog.updated_at !== null && <small className="petal-catalog-updated">最近掃描：{formatPetalTimestamp(catalog.updated_at)} · 舊資料會保留但標示過期；庫存會在換花前再次驗證</small>}
        <div className="petal-catalog-toolbar">
          <label className="petal-catalog-search"><span className="petal-visually-hidden">搜尋花種</span><input type="search" placeholder="搜尋花種名稱" value={search} onChange={(event) => setSearch(event.target.value)} /></label>
          <label className="petal-catalog-sort"><span>排序</span><select value={sortMode} onChange={(event) => setSortMode(event.target.value as PetalQueueSortMode)}>
            {Object.entries(PETAL_QUEUE_SORT_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select></label>
        </div>
        <div className="petal-catalog-bulk">
          <label><span>批次加入最低庫存</span><input type="number" min="0" max="1000000" step="1" inputMode="numeric" value={bulkMinimum}
            disabled={!canEdit || !workingQueue} aria-label="批次加入最低庫存片數" aria-invalid={bulkMinimum !== '' && !validBulkMinimum}
            onChange={(event) => setBulkMinimum(event.target.value)} /></label>
          <button type="button" className="petal-mini-button" disabled={!canEdit || !workingQueue || !validBulkMinimum || !validBulkReserve}
            onClick={() => {
              if (!workingQueue) return
              const queued = new Set(workingQueue.entries.map((entry) => entry.flower_id))
              const additions = sortCatalogEntries(catalog.entries, 'menu').filter((entry) => {
                const count = catalogEntryCount(entry)
                return !queued.has(entry.id) && entry.identity_verified && count !== null
                  && count >= bulkMinimumValue && count > bulkReserveValue + BULK_ADD_LOW_STOCK_MARGIN
              }).map((entry) => ({ flower_id: entry.id, reserve: bulkReserveValue }))
              if (additions.length > 0) updateDraft({ ...workingQueue, entries: [...workingQueue.entries, ...additions] })
            }}>批次加入符合花種</button>
        </div>
        <p className="petal-editor-help">批次加入預設最低 {BULK_ADD_DEFAULT_MINIMUM} 片；會略過身分未驗證、過期／低庫存（≤額外保留 + {BULK_ADD_LOW_STOCK_MARGIN}）與已在佇列的花種。文字搜尋只影響顯示。</p>
        <ul className="petal-catalog-list" aria-label="已辨識花種（可能是不完整索引）">
          {catalogEntries.map((entry) => {
            const queued = workingQueue?.entries.some((item) => item.flower_id === entry.id) ?? false
            const pendingReason = !entry.identity_verified && !queued ? petalCatalogEntryPendingReason(entry, status) : ''
            const entryDescription = catalogEntryDescription(entry, queued)
              + (!entry.identity_verified && pendingReason ? ` · 待確認：${pendingReason}` : '')
            const addLabel = queued ? '已加入' : entry.identity_verified ? '＋ 加入' : '待確認'
            const addAriaLabel = queued
              ? `${entry.name}已在佇列`
              : entry.identity_verified
                ? `加入${entry.ordinary ? '' : '特殊花'}${entry.name}至佇列（${catalogEntryEligibilityLabel(entry)}）`
                : `${entry.name}待確認：${pendingReason || catalogEntryEligibilityLabel(entry)}`
            return (
              <li key={entry.id}>
                <span className="petal-catalog-name"><strong>{entry.name}</strong><small>{entryDescription}</small></span>
                <span className={`petal-catalog-count ${entry.count_stale || entry.current === false ? 'is-stale' : entry.count === 0 && entry.count_verified ? 'is-zero' : ''}`}>{catalogEntryCountLabel(entry)}<small>片</small></span>
                <button type="button" className="petal-mini-button petal-add-button" disabled={!canEdit || !workingQueue || queued || !entry.identity_verified}
                  aria-label={addAriaLabel} title={!queued ? (entry.identity_verified ? catalogEntryEligibilityLabel(entry) : pendingReason) : undefined}
                  onClick={() => {
                    if (workingQueue && entry.identity_verified && !queued) updateDraft({ ...workingQueue, entries: [...workingQueue.entries, { flower_id: entry.id, reserve: bulkReserveValue >= 0 && validBulkReserve ? bulkReserveValue : 0 }] })
                  }}>{addLabel}</button>
              </li>
            )
          })}
        </ul>
        {!scanActive && catalogEntries.length === 0 && <p className="petal-empty-history">{search ? '沒有符合的花種。' : '掃描後會在這裡顯示花種；特殊花不會自動加入佇列。'}</p>}
      </section>
    </>
  )
}

function isAbortError(error: unknown): boolean {
  return Boolean(error && typeof error === 'object' && 'name' in error && error.name === 'AbortError')
}

function stateTone(status: PetalStatus | null): 'unknown' | 'ok' | 'busy' | 'warning' | 'error' {
  if (!status) return 'unknown'
  if (status.reason === 'petals_exhausted_manual_start') return 'error'
  if (COUNT_READ_RETRY_REASONS.has(status.reason)
    || ['navigation_disabled_read_only', 'menu_closed', 'device_locked_or_unknown',
      'active_app_mismatch', 'waiting_for_manual_planting', 'planting_unknown',
      'planting_unverified'].includes(status.reason)) return 'warning'
  if (status.state === 'watching') return 'ok'
  if (BUSY_STATES.has(status.state)) return 'busy'
  if (status.state === 'needs_attention') return 'error'
  if (status.state === 'waiting') return 'warning'
  return 'unknown'
}

interface PetalAssistantPanelProps {
  /** Dedicated navigation page: keep the full tool visible and remove the redundant collapse affordance. */
  pageMode?: boolean
}

const PetalAssistantPanel: React.FC<PetalAssistantPanelProps> = ({ pageMode = false }) => {
  const [expanded, setExpanded] = useState(true)
  const [status, setStatus] = useState<PetalStatus | null>(null)
  const [statusError, setStatusError] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [action, setAction] = useState<'start' | 'stop' | 'scan' | 'queue' | null>(null)
  const [queueNotice, setQueueNotice] = useState<string | null>(null)
  const [draftReset, setDraftReset] = useState(0)
  const [now, setNow] = useState(() => Date.now())
  const mountedRef = useRef(true)
  const pollInFlightRef = useRef(false)
  const pollControllerRef = useRef<AbortController | null>(null)
  const actionControllerRef = useRef<AbortController | null>(null)
  const epochRef = useRef(0)
  const [statusReceivedAt, setStatusReceivedAt] = useState(0)
  const [runner, setRunner] = useState<PetalRunnerInfo | null>(null)
  const [runnerError, setRunnerError] = useState<string | null>(null)
  const [renewRequesting, setRenewRequesting] = useState(false)
  const previousStatusRef = useRef<PetalStatus | null>(null)

  const poll = useCallback(async () => {
    if (!mountedRef.current || pollInFlightRef.current || actionControllerRef.current) return
    const epoch = epochRef.current
    const controller = new AbortController()
    pollControllerRef.current = controller
    pollInFlightRef.current = true
    try {
      const next = await getPetalStatus(controller.signal)
      if (!mountedRef.current || epoch !== epochRef.current) return
      setStatus(next)
      setStatusReceivedAt(Date.now())
      setNow(Date.now())
      setStatusError(null)
    } catch (error) {
      if (!mountedRef.current || epoch !== epochRef.current || isAbortError(error)) return
      setStatusError(petalErrorMessage(error))
    } finally {
      pollInFlightRef.current = false
      if (pollControllerRef.current === controller) pollControllerRef.current = null
      if (mountedRef.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    mountedRef.current = true
    void poll()
    const pollTimer = window.setInterval(() => { void poll() }, POLL_INTERVAL_MS)
    const clockTimer = window.setInterval(() => setNow(Date.now()), 1_000)
    return () => {
      mountedRef.current = false
      epochRef.current += 1
      window.clearInterval(pollTimer)
      window.clearInterval(clockTimer)
      pollControllerRef.current?.abort()
      actionControllerRef.current?.abort()
    }
  }, [poll])

  const renewalRunning = runner?.renewal.state === 'running'
  useEffect(() => {
    // Runner signing changes slowly; poll fast only while a renewal runs.
    let cancelled = false
    const controller = new AbortController()
    const load = async () => {
      try {
        const next = await getPetalRunner(controller.signal)
        if (!cancelled) {
          setRunner(next)
          setRunnerError(null)
        }
      } catch (error) {
        if (!cancelled && !isAbortError(error)) setRunnerError(petalErrorMessage(error))
      }
    }
    void load()
    const timer = window.setInterval(() => { void load() }, renewalRunning ? 3_000 : 60_000)
    return () => {
      cancelled = true
      controller.abort()
      window.clearInterval(timer)
    }
  }, [renewalRunning])

  useEffect(() => {
    const previous = previousStatusRef.current
    previousStatusRef.current = status
    const notice = petalStopNotice(previous, status)
    if (notice) void sendStopNotice('petal', notice)
  }, [status])

  const runnerSummary = petalRunnerSummary(runner, now)
  const runnerNotice = petalRunnerNotice(runnerSummary)
  useEffect(() => {
    if (runnerNotice) void sendStopNotice('runner', runnerNotice)
  }, [runnerNotice?.key])

  const renewRunner = useCallback(async () => {
    if (renewRequesting) return
    setRenewRequesting(true)
    setRunnerError(null)
    try {
      const next = await renewPetalRunner()
      if (mountedRef.current) setRunner(next)
    } catch (error) {
      if (mountedRef.current) setRunnerError(petalErrorMessage(error))
    } finally {
      if (mountedRef.current) setRenewRequesting(false)
    }
  }, [renewRequesting])

  const mutate = useCallback(async (kind: 'start' | 'stop' | 'scan' | 'queue', queue?: PetalQueue) => {
    if (actionControllerRef.current || !mountedRef.current) return
    if (kind === 'queue' && !queue) return
    const controller = new AbortController()
    epochRef.current += 1
    pollControllerRef.current?.abort()
    actionControllerRef.current = controller
    setAction(kind)
    setActionError(null)
    if (kind === 'queue') setQueueNotice(null)
    try {
      // Both actions are explicit server requests. There is deliberately no
      // local enabled=true/false update before the backend replies.
      const next = kind === 'start'
        ? await startPetalAssistant(controller.signal)
        : kind === 'stop'
          ? await stopPetalAssistant(controller.signal)
          : kind === 'scan'
            ? await scanPetalCatalog(controller.signal)
            : await updatePetalQueue(queue!, controller.signal)
      if (!mountedRef.current) return
      setStatus(next)
      setStatusReceivedAt(Date.now())
      setNow(Date.now())
      setStatusError(null)
      if (kind === 'queue') {
        setDraftReset((value) => value + 1)
        setQueueNotice(next.worker_running && next.queue?.applied_revision !== next.queue?.revision
          ? '已儲存，會在下一次安全檢查套用。' : '換花佇列已儲存。')
      }
    } catch (error) {
      if (!mountedRef.current || isAbortError(error)) return
      if (kind === 'queue' && error instanceof PetalApiError && error.status === 409
        && (!error.code || error.code === 'queue_revision_conflict')) {
        // A revision conflict is never retried with the old draft. Refresh
        // the server queue and let the user deliberately apply a new change.
        setQueueNotice('佇列已被其他操作更新，這次變更未儲存；正在讀取最新佇列。')
        try {
          const latest = await getPetalStatus(controller.signal)
          if (!mountedRef.current) return
          setStatus(latest)
          setDraftReset((value) => value + 1)
          setStatusReceivedAt(Date.now())
          setStatusError(null)
          setQueueNotice('已載入最新佇列；請確認順序後再調整。這次變更未覆寫伺服器。')
        } catch (refreshError) {
          if (!mountedRef.current || isAbortError(refreshError)) return
          setStatusError(petalErrorMessage(refreshError))
          setQueueNotice('這次變更未儲存，最新佇列暫時無法讀取。連線恢復後請再確認。')
        }
      } else {
        setActionError(petalErrorMessage(error))
      }
    } finally {
      if (actionControllerRef.current === controller) actionControllerRef.current = null
      if (mountedRef.current) setAction(null)
      if (mountedRef.current) void poll()
    }
  }, [poll])

  const freshness = petalStatusFreshness(status, now)
  const frameAge = petalFrameAgeSeconds(status, statusReceivedAt, now)
  const ageLabel = frameAge === null
    ? '時間未驗證'
    : frameAge < 1
      ? '剛剛更新'
      : `${Math.round(frameAge)} 秒前`
  const targetVerified = status?.device_udid === PETAL_DEVICE_UDID && status.device_name === PETAL_DEVICE_NAME
  // Server liveness and screenshot freshness are DIFFERENT evidence. An off
  // watcher has no screenshot yet; a locked watcher must still be stoppable.
  const serverFresh = !statusError && now - statusReceivedAt <= 8_000
  const statusTrusted = Boolean(status && serverFresh && freshness === 'fresh')
  const busy = action !== null
  const { canStart, canStop } = petalControlAvailability(status, serverFresh, busy)
  const canEditQueue = Boolean(status?.queue && serverFresh && targetVerified && !busy
    && action !== 'scan' && status.catalog.state !== 'scanning')
  const serverScanBusy = Boolean(status && (
    ['starting', 'switching', 'verifying', 'stopping'].includes(status.state)
      || ['catalog_scan_busy', 'lifecycle_busy', 'switch_in_progress', 'scan_too_close_to_switch'].includes(status.reason)
  ))
  const canScan = Boolean(status?.available && serverFresh && targetVerified && !busy
    && !serverScanBusy && (status.worker_running || status.restart_ready))
  const scanActive = Boolean(action === 'scan' || status?.catalog.state === 'scanning')
  const scanDisabledReason = status
    ? scanAvailabilityMessage(status, canScan, serverFresh, busy, scanActive, targetVerified)
    : null
  const controllerFrameAvailable = Boolean(status
    && (status.observed_at !== null || status.diagnostics.frame_age_seconds !== null))
  const controllerReady = status?.diagnostics.controller_stage === 'ready' && controllerFrameAvailable
  const readinessText = useMemo(() => {
    if (loading && !status) return '正在讀取 iPhone 花瓣助手狀態…'
    if (statusError && !status) return statusError
    if (!status) return '狀態尚未驗證'
    if (!targetVerified) return '只支援已校準的 My iPhone；目前裝置身分未驗證。'
    if (!status.available) return petalReasonLabel(status.unavailable_reason) || 'iPhone 尚未符合花瓣助手啟用條件。'
    const waitingReason = petalControllerWaitingReason(status)
    if (waitingReason) return petalReasonLabel(waitingReason)
    const waitTimeout = petalControllerWaitTimeoutLabel(status)
    if (waitTimeout) return waitTimeout
    if (petalControllerFailureLabel(status.reason)) return petalReasonLabel(status.reason)
    if (status.reason === 'checking_controller' && controllerReady) return '手機控制通道已就緒，已讀取最近畫面。'
    if (status.reason === 'controller_reconnecting' && (status.diagnostics.controller_reconnect_attempt ?? 0) > 1) {
      return `正在重新連線手機控制程式（第 ${status.diagnostics.controller_reconnect_attempt} 次）；如果 iPhone 鎖定了，解鎖後會自動接回。`
    }
    if (['checking_controller', 'controller_unavailable', 'runner_missing', 'runner_exited'].includes(status.reason)) {
      return petalReasonLabel(status.reason)
    }
    if (status.reason === 'post_tap_waiting_for_screen' && status.enabled) return '助手仍在運作：等待換花畫面確認，不會重複點擊。'
    if (status.catalog.state === 'scanning') return '正在逐頁掃描花種庫；掃描完成後會顯示庫存，期間暫停換花。'
    if (COUNT_READ_RETRY_REASONS.has(status.reason)) {
      return petalReasonLabel(status.reason)
    }
    if (status.reason === 'navigation_disabled_read_only' || status.reason === 'menu_closed') {
      return petalReasonLabel(status.reason)
    }
    if (status.reason === 'device_locked_or_unknown') return petalReasonLabel(status.reason)
    if (status.reason === 'active_app_mismatch') return petalReasonLabel(status.reason)
    if (['waiting_for_manual_planting', 'planting_unverified', 'planting_unknown'].includes(status.reason)) {
      return petalReasonLabel(status.reason)
    }
    if (status.reason === 'petals_exhausted_manual_start') return petalReasonLabel(status.reason)
    if (status.reason === 'inventory_or_screen_unverified') {
      return petalRecoveryActive(status)
        ? '辨識恢復中；畫面或庫存尚未可信。'
        : '辨識未恢復，已停止自動換花；請查看下方原因。'
    }
    if (status.state === 'needs_attention') return '換花助手已停止自動換花，處理方式見上方。'
    if (status.state === 'watching' && statusTrusted) return '已確認 iPhone 正在種花，依你的佇列持續監看花瓣。'
    if (['waiting_for_game_foreground', 'waiting_for_device_unlock'].includes(status.reason)) return petalReasonLabel(status.reason)
    if (!status.enabled && status.worker_running) return '正在結束前一次花瓣工作；仍可按停用，程序結束後即可重新啟用。'
    if (status.enabled) return '助手已啟用，依下方狀態檢查手機；畫面不明時不會換花。'
    return '主機花瓣辨識工具可用；手機畫面、前景、解鎖與種花狀態仍待驗證。'
  }, [loading, status, statusError, targetVerified, statusTrusted, controllerReady])

  const history = [...(status?.events ?? [])].slice(-5).reverse()
  const controllerWaitingReason = petalControllerWaitingReason(status)
  const displayState = status?.catalog.state === 'scanning' ? '掃描中'
    : controllerWaitingReason ? CONTROLLER_WAIT_LABELS[controllerWaitingReason] : petalDisplayState(status)
  const tone = statusTrusted ? stateTone(status) : 'unknown'
  const advice = petalAttentionAdvice(status)
  const speedRows = petalSpeedComparison(status?.planting_rate)
  const assistantActive = Boolean(status && (status.worker_running
    || ['starting', 'watching', 'waiting', 'switching', 'verifying', 'stopping'].includes(status.state)))
  const renewalLabel = petalRenewalLabel(runner?.renewal ?? null)
  const renewalUnavailable = petalRenewalUnavailableLabel(runner?.renewal ?? null)
  const showRenew = Boolean(runner && (runnerSummary?.suggestRenew || advice?.renew
    || runner.renewal.state === 'failed' || renewalRunning))
  const canRenew = Boolean(runner?.renewal.ready && !renewalRunning && !renewRequesting && !assistantActive)
  const renewHint = !showRenew ? null
    : renewalUnavailable ?? (assistantActive && !renewalRunning
      ? '先按「停用自動換花」才能重簽；重簽會替換手機上的控制程式。' : null)

  return (
    <section className="petal-assistant" aria-label="花瓣自動助手">
      <button
        type="button"
        className={`petal-assistant-header${pageMode ? ' is-page-heading' : ''}`}
        aria-expanded={pageMode ? true : expanded}
        onClick={() => { if (!pageMode) setExpanded((value) => !value) }}
      >
        <span className="petal-assistant-heading">
          <span className="petal-assistant-flower" aria-hidden="true">✿</span>
          <span>
            <strong>花瓣自動助手</strong>
            <small>獨立運作，不影響 GPS</small>
          </span>
        </span>
        <span className="petal-assistant-header-side">
          <span className={`petal-status-badge tone-${tone}`}>{displayState}</span>
          {!pageMode && <span className="petal-assistant-chevron" aria-hidden="true">{expanded ? '⌃' : '⌄'}</span>}
        </span>
      </button>

      {(pageMode || expanded) && (
        <div className="petal-assistant-body">
          {advice && (
            <div className={`petal-attention tone-${advice.tone}`} role={advice.tone === 'error' ? 'alert' : 'status'}>
              <strong>{advice.title}</strong>
              <p>{advice.action}</p>
            </div>
          )}

          <div className="petal-assistant-intro">
            <p className="petal-assistant-manual-note">助手不會自動開始種花；自動找花或換花時請別碰手機的花瓣選單。</p>
            <details className="petal-assistant-guide">
              <summary>使用說明</summary>
              <p>依你安排的花種佇列，監看 My iPhone 的花瓣；不依賴 GPS 或移動模式。</p>
              <p>請先在手機遊戲內手動開始種花，再啟用監看。需要手動捲動選單時，先停用助手並等候動作結束。</p>
              <p>停用只停止自動換花監看，不會停止手機正在種花或 GPS；目前觸控動作與 GPS 彼此獨立。</p>
            </details>
          </div>

          <div className={`petal-readiness freshness-${freshness}`}>
            <span className="petal-readiness-dot" aria-hidden="true" />
            <span className="petal-readiness-copy">
              <strong>{readinessText}</strong>
              <small>
                {status?.device_name || PETAL_DEVICE_NAME} · 畫面：{freshness === 'fresh' ? '近期讀取' : freshness === 'stale' ? '已過期' : '尚未讀取'} · {ageLabel}
              </small>
            </span>
          </div>

          {(statusError || actionError) && (
            <div className="petal-assistant-error" role="alert">
              {actionError || statusError}
            </div>
          )}

          {runnerSummary && (
            <div className={`petal-runner tone-${renewalRunning ? 'warn' : runnerSummary.tone}`}>
              <div className="petal-runner-copy">
                <span>{runnerSummary.text}</span>
                {renewalLabel && <small>{renewalLabel}</small>}
                {renewHint && <small>{renewHint}</small>}
                {runnerError && <small role="alert">{runnerError}</small>}
              </div>
              {showRenew && (
                <button type="button" className="petal-action-button petal-runner-renew" disabled={!canRenew}
                  onClick={() => { void renewRunner() }}>
                  {renewalRunning || renewRequesting ? '重簽中…' : '重簽控制程式'}
                </button>
              )}
            </div>
          )}

          {status?.reason && !advice && <p className="petal-assistant-reason">{petalReasonLabel(status.reason)}</p>}

          <details className="petal-device-meta">
            <summary>iPhone · 裝置與使用條件</summary>
            <p>需解鎖、遊戲保持前景、繁體中文直向畫面。原生通道支援 USB／Wi-Fi；實際連線方式以連線診斷為準。</p>
            <code>{PETAL_DEVICE_UDID}</code>
          </details>

          <div className="petal-assistant-actions">
            <button
              type="button"
              className="petal-action-button petal-action-primary"
              disabled={!canStart || renewalRunning}
              onClick={() => { void mutate('start') }}
            >
              {action === 'start' ? '啟用中…' : status?.state === 'needs_attention' ? '重新檢查並啟用' : '啟用自動換花'}
            </button>
            <button
              type="button"
              className="petal-action-button petal-action-stop"
              disabled={!canStop}
              onClick={() => { void mutate('stop') }}
            >
              {action === 'stop' ? '停用中…' : '停用自動換花'}
            </button>
          </div>
          {status && status.worker_running && !status.enabled && status.catalog.state !== 'scanning' && <p className="petal-editor-help">工作程序尚在執行，完成清理後才可重新啟用。</p>}

          <div className="petal-current-grid">
            <div><span>目前花瓣</span><strong>{flowerLabel(status?.current_flower)}</strong></div>
            <div><span>剩餘數量</span><strong>{inventoryLabel(status?.remaining)}</strong></div>
            <div><span>切換次數</span><strong>{status ? status.switch_count : '未驗證'}</strong></div>
            <div><span>最近切換</span><strong>{formatPetalTimestamp(status?.last_switch_at ?? null)}</strong></div>
            <div><span>種花速度</span><strong>{petalPlantingRateLabel(status)}</strong></div>
            <div><span>路線速度</span><strong>{status?.planting_rate.speed_mps ? petalSpeedLabel(status.planting_rate.speed_mps) : '未在路線上'}</strong></div>
          </div>

          {speedRows.length > 0 && (
            <div className="petal-speed-compare">
              <div className="petal-section-title">各速度實測</div>
              <ol>
                {speedRows.map((row) => (
                  <li key={row.speed} className={row.best ? 'is-best' : undefined}>
                    <span>{row.speed}{row.best ? ' · 最多' : ''}</span>
                    <strong>{row.perMinute}</strong>
                    <small>{row.minutes}</small>
                  </li>
                ))}
              </ol>
              <p className="petal-editor-help">同一速度累計 5 分鐘以上才列出；換花、補花瓣或中斷會另起一段。重開 LocWarp 後重新累計。</p>
            </div>
          )}

          {status && <PetalInventoryEditor status={status} canEdit={canEditQueue} canScan={canScan} scanDisabledReason={scanDisabledReason}
            saving={action === 'queue'} scanning={action === 'scan'} notice={queueNotice} draftReset={draftReset}
            onScan={() => { void mutate('scan') }} onQueueSave={(queue) => { void mutate('queue', queue) }} />}

          {status && (
            <details className="petal-diagnostic-details petal-all-diagnostics">
              <summary>連線與辨識診斷</summary>
              <PetalControllerDiagnosticsCard status={status} />
              <PetalDiagnosticsCard status={status} receivedAt={statusReceivedAt} now={now} />
            </details>
          )}

          <div className="petal-history">
            <div className="petal-section-title">最近活動</div>
            {history.length === 0 ? (
              <p className="petal-empty-history">尚無活動紀錄。</p>
            ) : (
              <ol>
                {history.map((event, index) => (
                  <li key={`${event.at}-${index}`}>
                    <time>{formatPetalTimestamp(event.at)}</time>
                    <span>{petalReasonLabel(event.reason)}</span>
                  </li>
                ))}
              </ol>
            )}
          </div>
        </div>
      )}
    </section>
  )
}

export default PetalAssistantPanel
