// 轻量回归检查：旧版插件页面仍走旧接口，i18n 中英文键对齐，不引入 v2 前端面。
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import assert from 'node:assert/strict'

const read = (path) => readFileSync(resolve(path), 'utf8')

const flatten = (obj, prefix = '', out = {}) => {
  for (const [key, value] of Object.entries(obj)) {
    const full = prefix ? `${prefix}.${key}` : key
    if (value && typeof value === 'object' && !Array.isArray(value)) flatten(value, full, out)
    else out[full] = value
  }
  return out
}

const zh = JSON.parse(read('src/i18n/locales/zh-CN.json'))
const en = JSON.parse(read('src/i18n/locales/en-US.json'))
const zhFlat = flatten(zh)
const enFlat = flatten(en)
const onlyZh = Object.keys(zhFlat).filter((key) => !(key in enFlat))
const onlyEn = Object.keys(enFlat).filter((key) => !(key in zhFlat))
assert.deepEqual(onlyZh, [], `zh-CN keys missing in en-US: ${onlyZh.join(', ')}`)
assert.deepEqual(onlyEn, [], `en-US keys missing in zh-CN: ${onlyEn.join(', ')}`)
const placeholders = (text) => [...String(text).matchAll(/\{\{?\s*([A-Za-z0-9_]+)\s*\}?\}/g)].map((m) => m[1]).sort().join(',')
for (const key of Object.keys(zhFlat)) {
  assert.equal(typeof zhFlat[key], 'string', `zh-CN ${key} must be a string`)
  assert.equal(typeof enFlat[key], 'string', `en-US ${key} must be a string`)
  assert.ok(zhFlat[key].trim(), `zh-CN ${key} is empty`)
  assert.ok(enFlat[key].trim(), `en-US ${key} is empty`)
  assert.equal(placeholders(zhFlat[key]), placeholders(enFlat[key]), `placeholder mismatch for ${key}`)
}

for (const key of [
  'plugins.origin.verified',
  'plugins.origin.bound',
  'plugins.origin.inferred',
  'plugins.origin.unknown',
  'plugins.origin.bind',
  'plugins.origin.unbind',
  'plugins.origin.bind_success',
  'plugins.origin.bind_failed_prefix',
  'plugins.origin.unbind_success',
  'plugins.origin.unbind_failed_prefix',
  'page.settings.pim.provider_line',
  'page.settings.pim.provider_embedded',
  'page.settings.pim.provider_external',
  'page.settings.pim.external_version',
  'page.settings.pim.bundle_version',
  'page.settings.pim.recovery_required_tip',
  'page.settings.pim.health_line',
  'page.settings.pim.reason_line',
  'plugins.update_checking',
  'pim_tasks.button.title',
  'pim_tasks.button.running_single',
  'pim_tasks.button.recovery',
  'pim_tasks.drawer.title',
  'pim_tasks.drawer.mark_all_read',
  'pim_tasks.list.unread',
  'pim_tasks.filters.active',
  'pim_tasks.detail.title',
  'pim_tasks.detail.cancel_task',
  'pim_tasks.detail.item_error_line',
  'pim_tasks.detail.warning_prefix',
  'pim_tasks.detail.logs_title',
  'pim_tasks.logs.task_line',
  'pim_tasks.logs.operation_line',
  'pim_tasks.logs.operator_line',
  'pim_tasks.logs.timing_line',
  'pim_tasks.logs.error_line',
  'pim_tasks.logs.warning_line',
  'pim_tasks.logs.recovery_line',
  'pim_tasks.logs.summary_line',
  'pim_tasks.logs.copy',
  'pim_tasks.logs.download',
  'pim_tasks.logs.levels.info',
  'pim_tasks.logs.levels.error',
  'pim_tasks.clear.button',
  'pim_tasks.clear.confirm_title',
  'pim_tasks.clear.confirm_message',
  'pim_tasks.clear.confirm_action',
  'pim_tasks.clear.success',
  'pim_tasks.errors.clear_failed',
  'pim_tasks.recovery.title',
  'pim_tasks.recovery.actions.mark_resolved',
  'pim_tasks.recovery.instructions.stop_server_check_files',
  'pim_tasks.confirm.cancel_title',
  'pim_tasks.errors.load_failed'
]) {
  assert.ok(key in zhFlat && key in enFlat, `missing i18n key: ${key}`)
}
for (const stage of ['queued', 'preparing', 'applying', 'verifying', 'succeeded', 'blocked', 'cancelled', 'failed', 'rolling_back', 'rolled_back', 'recovery_required']) {
  assert.ok(`pim_tasks.stages.${stage}` in zhFlat && `pim_tasks.stages.${stage}` in enFlat, `missing stage label: ${stage}`)
}
for (const code of ['queued', 'preparing', 'item_started', 'item_done', 'item_failed', 'succeeded', 'failed', 'rolling_back', 'rolled_back', 'recovery_required', 'recovery_resolved', 'cancel_requested']) {
  assert.ok(`pim_tasks.events.${code}` in zhFlat && `pim_tasks.events.${code}` in enFlat, `missing event label: ${code}`)
}

const online = read('src/pages/OnlinePlugins.tsx')
const local = read('src/pages/LocalPlugins.tsx')
const settings = read('src/pages/Settings.tsx')
const app = read('src/App.tsx')
const layout = read('src/components/Layout.tsx')
const taskContext = read('src/context/PimTaskContext.tsx')
const taskDrawer = read('src/components/PimTaskDrawer.tsx')
const taskButton = read('src/components/PimTaskButton.tsx')
const taskLabels = read('src/utils/pimTaskLabels.ts')
const taskLogsUtil = read('src/utils/pimTaskLogs.ts')
assert.match(online, /\/plugins\/online/)
assert.match(online, /\/plugins\/\$\{encodeURIComponent\(pluginId\)\}\/install/)
assert.match(online, /install_failed_prefix/)
assert.match(online, /repository_sources/)
assert.match(online, /repo_id/)
assert.doesNotMatch(online, /repo_url/)
assert.doesNotMatch(online, /mcdr_plugins_url|pf_plugin_catalogue_url/)
assert.match(online, /NiceSelect/)
assert.doesNotMatch(online, /<select\b/)
assert.match(online, /PimTaskButton/)
assert.match(online, /usePimTasks/)
assert.match(online, /trackTask/)
assert.match(online, /openTaskCenter/)
assert.doesNotMatch(online, /showTaskModal|pollTaskStatus|install_modal/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/enabled/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/reload/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/uninstall/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/update/)
assert.match(local, /\/plugins\/update-status/)
assert.doesNotMatch(local, /plugins\/\$\{encodeURIComponent\(p\.id\)\}\/repository/, 'local plugin page must not issue N+1 repository requests')
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/repository/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(bindTargetPlugin\.id\)\}\/repository/)
assert.match(local, /api\.post\(`\/plugins\/\$\{encodeURIComponent\(bindTargetPlugin\.id\)\}\/repository`/)
assert.match(local, /api\.delete\(`\/plugins\/\$\{encodeURIComponent\(bindTargetPlugin\.id\)\}\/repository`/)
assert.match(local, /origin_status/)
assert.match(local, /origin_label/)
assert.match(local, /plugins\.origin\./)
assert.match(local, /update_failed_prefix/)
assert.match(local, /repository_sources/)
assert.match(local, /repo_id/)
assert.doesNotMatch(local, /repo_url/)
assert.doesNotMatch(local, /mcdr_plugins_url|pf_plugin_catalogue_url/)
assert.doesNotMatch(local, /repository\.url/)
assert.match(local, /NiceSelect/)
assert.doesNotMatch(local, /<select\b/)
assert.match(local, /PimTaskButton/)
assert.match(local, /usePimTasks/)
assert.match(local, /trackTask/)
assert.match(local, /openTaskCenter/)
assert.doesNotMatch(local, /showTaskModal|pollTaskStatus|Task Progress Modal/)
assert.match(settings, /\/web-config/)
assert.match(settings, /page\.settings\.repo\.title/)
assert.match(settings, /\/pim\/status/)
assert.match(settings, /\/pim\/bootstrap/)
assert.match(settings, /page\.settings\.pim\.provider_line/)
assert.match(settings, /page\.settings\.pim\.recovery_required_tip/)
assert.match(settings, /page\.settings\.pim\.health_line/)
assert.match(app, /PimTaskProvider/)
assert.match(app, /PimTaskDrawer/)
assert.doesNotMatch(app, /RepositoryBrowse/)
assert.match(taskContext, /\/pim\/tasks/)
assert.match(taskContext, /\/pim\/tasks\/\$\{encodeURIComponent\(taskId\)\}\/cancel/)
assert.match(taskContext, /\/pim\/recovery/)
assert.match(taskContext, /\/pim\/recovery\/\$\{encodeURIComponent\(recoveryId\)\}\/resolve/)
assert.match(taskContext, /idempotency_key/)
assert.match(taskContext, /trackTask/)
assert.match(taskContext, /resolveRecovery/)
assert.match(taskContext, /refreshRecovery/)
assert.match(taskContext, /params: \{ limit: 50 \}/)
assert.match(taskContext, /markAllTasksRead/)
assert.match(taskContext, /pim_tasks_read_v1/)
assert.match(taskContext, /isTaskUnread/)
assert.match(taskContext, /api\.delete\('\/pim\/tasks'\)/)
assert.match(taskContext, /clearTaskHistory/)
assert.match(taskDrawer, /\/pim\/tasks\/\$\{encodeURIComponent\(selectedTaskId\)\}\/events/)
assert.match(taskDrawer, /after_seq/)
assert.match(taskDrawer, /wait: 10/)
assert.match(taskDrawer, /cancelTask/)
assert.match(taskDrawer, /resolveRecovery/)
assert.match(taskDrawer, /pim_tasks\.recovery\./)
assert.match(taskDrawer, /markAllTasksRead/)
assert.match(taskDrawer, /isTaskUnread/)
assert.match(taskDrawer, /warnings/)
assert.match(taskDrawer, /events/)
assert.match(taskDrawer, /items/)
assert.match(taskDrawer, /detail\.error/)
assert.match(taskDrawer, /buildPimTaskLogs/)
assert.match(taskDrawer, /formatPimTaskLogsForExport/)
assert.match(taskDrawer, /formatPimLogClock/)
assert.match(taskDrawer, /pim_tasks\.detail\.logs_title/)
assert.match(taskDrawer, /pim_tasks\.logs\./)
assert.match(taskDrawer, /pim_tasks\.logs\.download/)
assert.match(taskDrawer, /navigator\.clipboard\.writeText/)
assert.match(taskDrawer, /URL\.createObjectURL/)
assert.match(taskDrawer, /clearTaskHistory/)
assert.match(taskDrawer, /confirmClear/)
assert.match(taskDrawer, /pim_tasks\.clear\.button/)
assert.match(taskDrawer, /pim_tasks\.clear\.confirm_title/)
assert.match(taskDrawer, /pim_tasks\.errors\.clear_failed/)
assert.match(taskLogsUtil, /sha256/)
assert.match(taskLogsUtil, /recovery_line/)
assert.match(taskLogsUtil, /warning_line/)
assert.match(taskLogsUtil, /event-/)
assert.match(taskLogsUtil, /formatPimTaskLogsForExport/)
assert.match(taskButton, /openTaskCenter/)
assert.match(taskButton, /isPimTaskActive/)
assert.match(taskButton, /pim_tasks\.button\./)
assert.match(taskLabels, /pim_tasks\.stages\./)
assert.match(taskLabels, /pim_tasks\.events\./)
for (const source of [online, local, settings, app, layout, taskContext, taskDrawer, taskButton, taskLabels, taskLogsUtil]) {
  assert.doesNotMatch(source, /\/pim\/v2\//, 'new v2 HTTP surface must not be referenced by frontend')
  assert.doesNotMatch(source, /\/repositories/, 'repository browse route must be removed')
}

// 旧端点 + 来源状态/绑定/version_latest/错误消息映射的后端契约检查（只读源码文本）。
const pluginService = read('../services/plugin_service.py')
const pluginRouter = read('../routers/plugin_management_router.py')
const configService = read('../services/config_service.py')
const pimRouter = read('../routers/pim_router.py')
const contract = read('../PIM/pim_helper/contract.py')
const stateDb = read('../PIM/pim_helper/state_db.py')
const bindings = read('../PIM/pim_helper/bindings.py')
for (const code of [
  'github_rate_limited',
  'github_digest_missing',
  'github_asset_ambiguous',
  'replace_failed',
  'plan_stale',
  'recovery_required',
  'writer_busy',
  'binding_unavailable',
  'binding_invalid',
  'binding_limit'
]) {
  assert.ok(pluginService.includes(`'${code}':`), `missing readable error message mapping: ${code}`)
}
assert.match(pluginService, /_EVENT_MESSAGES/)
assert.match(pluginService, /def _pick_latest_version/)
assert.match(pluginService, /'origin_status': 'verified'|return repo_id, 'verified'/)
assert.match(pluginService, /return repo_id, 'bound'/)
assert.match(pluginService, /origin_status.*inferred|'inferred'/s)
assert.match(pluginService, /def bind_plugin_repository/)
assert.match(pluginService, /def unbind_plugin_repository/)
assert.match(pluginService, /'recovery_required'/)
assert.match(pluginService, /def _event_message/)
assert.match(pluginService, /def _project_event/)
assert.match(pluginService, /def _project_item/)
assert.match(pluginService, /def _project_warning/)
assert.match(pluginService, /def _task_error_exception/)
assert.match(pluginService, /def get_update_status/)
assert.match(pluginService, /def _build_update_status/)
assert.match(pluginService, /_invalidate_update_cache/)
assert.doesNotMatch(pluginService, /_apply_update_checks/, 'local plugin list must not run synchronous update checks')
assert.match(pluginService, /def list_tasks/)
assert.match(pluginService, /def cancel_task/)
assert.match(pluginService, /def get_task_events/)
assert.match(pluginService, /def get_recovery/)
assert.match(pluginService, /def resolve_recovery/)
assert.match(pluginService, /'active': stage in TASK_ACTIVE_STATUSES/)
assert.match(pluginService, /'warnings': \[_project_warning/)
assert.match(pluginService, /'events': projected_events/)
assert.match(pluginRouter, /@router\.get\("\/plugins\/update-status"/)
assert.match(pluginRouter, /@router\.post\("\/plugins\/\{plugin_id\}\/repository"/)
assert.match(pluginRouter, /@router\.delete\("\/plugins\/\{plugin_id\}\/repository"/)
assert.match(pluginRouter, /"origin_status": result\.get\("origin_status"\) or "unknown"/)
assert.match(pluginRouter, /pim\.plugin_repository_bind/)
assert.match(pluginRouter, /pim\.plugin_repository_unbind/)
assert.match(pluginRouter, /repo_id/)
assert.match(pluginRouter, /"origin_repo_id": result\.get\("origin_repo_id"\)/)
assert.match(pluginService, /def _select_repo_id/)
assert.match(pluginService, /'origin_repo_id'/)
assert.match(configService, /"repository_sources": repository_sources/)
assert.match(pimRouter, /"provider", "health", "reason_code", "external_version"/)
assert.match(pimRouter, /"recovery_required"/)
assert.match(pimRouter, /@router\.get\("\/pim\/tasks"/)
assert.match(pimRouter, /@router\.post\("\/pim\/tasks\/\{task_id\}\/cancel"/)
assert.match(pimRouter, /@router\.get\("\/pim\/tasks\/\{task_id\}\/events"/)
assert.match(pimRouter, /@router\.get\("\/pim\/recovery"/)
assert.match(pimRouter, /@router\.post\("\/pim\/recovery\/\{recovery_id\}\/resolve"/)
assert.match(pimRouter, /pim\.cancel_task/)
assert.match(pimRouter, /pim\.recovery_resolve/)
assert.match(pimRouter, /PimRecoveryResolveRequest/)
assert.match(contract, /BINDING_CAPABILITIES = \("list_bindings", "bind_origin", "unbind_origin"\)/)
assert.match(contract, /STATUS_CAPABILITIES = \("get_status",\)/)
assert.match(contract, /def normalize_binding_result/)
assert.match(contract, /def normalize_status_result/)
assert.match(stateDb, /CREATE TABLE IF NOT EXISTS pim_bindings/)
assert.match(bindings, /class BindingStore/)
assert.match(bindings, /ON CONFLICT\(plugin_id, version, sha256\)/)

console.log('PIM frontend: task center, update-status batching, origin binding, error mappings, routes and i18n alignment passed')
