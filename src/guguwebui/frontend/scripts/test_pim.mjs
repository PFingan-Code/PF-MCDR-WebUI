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
  'page.settings.pim.recovery_required_tip'
]) {
  assert.ok(key in zhFlat && key in enFlat, `missing i18n key: ${key}`)
}

const online = read('src/pages/OnlinePlugins.tsx')
const local = read('src/pages/LocalPlugins.tsx')
const settings = read('src/pages/Settings.tsx')
const app = read('src/App.tsx')
const layout = read('src/components/Layout.tsx')
assert.match(online, /\/plugins\/online/)
assert.match(online, /\/plugins\/\$\{encodeURIComponent\(pluginId\)\}\/install/)
assert.match(online, /\/pim\/tasks\/\$\{encodeURIComponent\(taskId\)\}/)
assert.match(online, /install_failed_prefix/)
assert.match(online, /repository_sources/)
assert.match(online, /repo_id/)
assert.doesNotMatch(online, /repo_url/)
assert.doesNotMatch(online, /mcdr_plugins_url|pf_plugin_catalogue_url/)
assert.match(online, /NiceSelect/)
assert.doesNotMatch(online, /<select\b/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/enabled/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/reload/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/uninstall/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(plugin\.id\)\}\/update/)
assert.match(local, /\/plugins\/\$\{encodeURIComponent\(p\.id\)\}\/repository/)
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
assert.match(settings, /\/web-config/)
assert.match(settings, /page\.settings\.repo\.title/)
assert.match(settings, /\/pim\/status/)
assert.match(settings, /\/pim\/bootstrap/)
assert.match(settings, /page\.settings\.pim\.provider_line/)
assert.match(settings, /page\.settings\.pim\.recovery_required_tip/)
for (const source of [online, local, settings, app, layout]) {
  assert.doesNotMatch(source, /\/pim\/v2\//, 'new v2 HTTP surface must not be referenced by frontend')
  assert.doesNotMatch(source, /\/repositories/, 'repository browse route must be removed')
}
assert.doesNotMatch(app, /RepositoryBrowse|PimTaskProvider|PimTaskCenter/)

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
assert.match(contract, /BINDING_CAPABILITIES = \("list_bindings", "bind_origin", "unbind_origin"\)/)
assert.match(contract, /STATUS_CAPABILITIES = \("get_status",\)/)
assert.match(contract, /def normalize_binding_result/)
assert.match(contract, /def normalize_status_result/)
assert.match(stateDb, /CREATE TABLE IF NOT EXISTS pim_bindings/)
assert.match(bindings, /class BindingStore/)
assert.match(bindings, /ON CONFLICT\(plugin_id, version, sha256\)/)

console.log('PIM frontend: legacy pages, endpoints, origin binding, error mappings, routes and i18n alignment passed')
