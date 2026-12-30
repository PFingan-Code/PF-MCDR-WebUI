"""外部命令的中英文消息资源；不引入额外依赖，供命令适配与测试共用。"""

LANGUAGES = ('zh_cn', 'en_us')
DEFAULT_LANGUAGE = 'zh_cn'

MESSAGES = {
    'zh_cn': {
        'help': (
            'PIM 2 只读命令：\n'
            '!!pim help - 显示帮助\n'
            '!!pim status - 显示服务、版本与仓库摘要\n'
            '!!pim local [页码] - 分页查看本地插件清单\n'
            '!!pim search <repo_id> [query] [页码] - 查询已登记仓库的插件目录\n'
            '!!pim versions <repo_id> <plugin_id> [version] - 查看版本列表或精确版本\n'
            '只接受已登记的 repo_id，不接受 URL 或文件路径。\n'
            '只读命令需要权限等级 2；变更类命令（plan/confirm/apply/cancel/recover）尚未提供，后续默认需要权限等级 4。'
        ),
        'help.short': 'PIM 2 只读命令：帮助、状态、本地清单、仓库查询与版本查询',
        'unknown_subcommand': '未知子命令；请使用 !!pim help 查看可用命令。',
        'invalid_arguments': '参数无效。用法：{usage}',
        'usage.help': '!!pim help',
        'usage.status': '!!pim status',
        'usage.local': '!!pim local [页码]',
        'usage.search': '!!pim search <repo_id> [query] [页码]',
        'usage.versions': '!!pim versions <repo_id> <plugin_id> [version]',
        'permission_denied': '权限不足：该命令需要权限等级 {required}（当前：{current}）。只读命令需要权限等级 2，变更类命令需要权限等级 4。',
        'permission.unknown': '未知',
        'write_not_implemented': '变更类命令（plan/confirm/apply/cancel/recover）尚未提供；请使用 WebUI 的变更预览与任务中心。',
        'service_unavailable': 'PIM 服务未就绪或已卸载，请稍后重试。',
        'error.repo_not_found': '仓库未登记：{repo_id}。只接受已登记的 repo_id，不接受 URL 或文件路径。',
        'error.plugin_not_found': '仓库 {repo_id} 中未找到插件 {plugin_id}。',
        'error.version_not_found': '插件 {plugin_id} 在仓库 {repo_id} 中没有版本 {version}。',
        'error.source_unavailable': '仓库 {repo_id} 当前不可用且没有可用缓存。',
        'error.repository_config_invalid': '仓库登记配置无效，请检查 repositories.json。',
        'error.state_unavailable': 'PIM 状态目录不可用。',
        'error.inventory_unavailable': '无法读取本地插件清单。',
        'error.invalid_repo_id': 'repo_id 无效：只接受已登记的仓库 ID，不接受 URL 或文件路径。',
        'error.invalid_plugin_id': 'plugin_id 无效：只接受由小写字母、数字和下划线组成的插件 ID。',
        'error.invalid_version': 'version 无效：只接受 1-128 位版本字符串。',
        'error.invalid_query': '查询参数无效：查询长度不超过 64 个可打印字符。',
        'error.invalid_page': '页码无效：请输入大于等于 1 的整数。',
        'error.invalid_request': '请求参数无效，请使用 !!pim help 查看用法。',
        'error.generic': '命令执行失败，请检查日志或稍后重试。',
        'status.ready': '就绪',
        'status.unknown': '未知',
        'status.line.status': '服务状态：{status}',
        'status.line.api': 'API 版本：{api_version}',
        'status.line.plugin_version': '插件版本：{version}',
        'status.line.repositories': '仓库数量：{count}',
        'status.line.sources': '来源摘要：{sources}',
        'status.source_item': '{repo_id}（{name}，{policy}）',
        'status.source_separator': '；',
        'status.policy.installable': '可安装',
        'status.policy.browse_only': '仅浏览',
        'status.no_sources': '无',
        'local.header': '本地插件清单（第 {page}/{pages} 页，共 {total} 条，每页 {page_size} 条）',
        'local.item': '{index}. {plugin_id} @ {version} | 启用:{enabled} | 加载:{loaded} | 格式:{format} | 来源:{source} | 依赖:{dependencies}',
        'local.unknown_id': '未知插件',
        'local.unknown_version': '未知版本',
        'local.yes': '是',
        'local.no': '否',
        'local.none': '-',
        'local.empty': '没有插件。',
        'local.page_out_of_range': '第 {page} 页超出范围（共 {pages} 页，{total} 条）。',
        'search.header': '仓库 {repo_id} 的插件目录（第 {page}/{pages} 页，共 {total} 条，每页 {page_size} 条{stale}）',
        'search.stale': '，使用过期缓存',
        'search.item': '{index}. {plugin_id} @ {latest_version}（版本数：{version_count}）',
        'search.empty': '没有匹配的插件。',
        'search.page_out_of_range': '第 {page} 页超出范围（共 {pages} 页，{total} 条）。',
        'versions.header': '仓库 {repo_id} 中插件 {plugin_id} 的版本（共 {total} 个{filter}）',
        'versions.filter': '，筛选版本 {version}',
        'versions.item': '{index}. {version} | 预发布:{prerelease} | 兼容:{compatible} | 摘要:{has_digest} | 大小:{size}',
        'versions.more': '仅显示前 {shown} 个版本；可使用精确版本查询。',
        'versions.empty': '该插件没有可用版本。',
    },
    'en_us': {
        'help': (
            'PIM 2 read-only commands:\n'
            '!!pim help - show this help\n'
            '!!pim status - show service, version and repository summary\n'
            '!!pim local [page] - list local plugins by page\n'
            '!!pim search <repo_id> [query] [page] - search a registered repository catalogue\n'
            '!!pim versions <repo_id> <plugin_id> [version] - list versions or show an exact version\n'
            'Only registered repo_id values are accepted; URLs and file paths are rejected.\n'
            'Read-only commands require permission level 2; change commands (plan/confirm/apply/cancel/recover) '
            'are not available yet and will require permission level 4.'
        ),
        'help.short': 'PIM 2 read-only commands: help, status, local inventory, catalogue and versions',
        'unknown_subcommand': 'Unknown subcommand; use !!pim help to list available commands.',
        'invalid_arguments': 'Invalid arguments. Usage: {usage}',
        'usage.help': '!!pim help',
        'usage.status': '!!pim status',
        'usage.local': '!!pim local [page]',
        'usage.search': '!!pim search <repo_id> [query] [page]',
        'usage.versions': '!!pim versions <repo_id> <plugin_id> [version]',
        'permission_denied': 'Permission denied: this command requires permission level {required} (current: {current}). '
                            'Read-only commands require level 2; change commands require level 4.',
        'permission.unknown': 'unknown',
        'write_not_implemented': 'Change commands (plan/confirm/apply/cancel/recover) are not available yet; '
                                 'use the WebUI change preview and task center.',
        'service_unavailable': 'The PIM service is not ready or has been unloaded; try again later.',
        'error.repo_not_found': 'Repository is not registered: {repo_id}. Only registered repo_id values are accepted; '
                                'URLs and file paths are rejected.',
        'error.plugin_not_found': 'Plugin {plugin_id} was not found in repository {repo_id}.',
        'error.version_not_found': 'Plugin {plugin_id} has no version {version} in repository {repo_id}.',
        'error.source_unavailable': 'Repository {repo_id} is unavailable and has no usable cache.',
        'error.repository_config_invalid': 'Repository registration is invalid; check repositories.json.',
        'error.state_unavailable': 'The PIM state directory is unavailable.',
        'error.inventory_unavailable': 'Unable to read the local plugin inventory.',
        'error.invalid_repo_id': 'Invalid repo_id: only registered repository IDs are accepted; URLs and file paths are rejected.',
        'error.invalid_plugin_id': 'Invalid plugin_id: only lowercase letters, digits and underscores are accepted.',
        'error.invalid_version': 'Invalid version: expected a 1-128 character version string.',
        'error.invalid_query': 'Invalid query: at most 64 printable characters are allowed.',
        'error.invalid_page': 'Invalid page: expected an integer greater than or equal to 1.',
        'error.invalid_request': 'Invalid request arguments; use !!pim help for usage.',
        'error.generic': 'Command failed; check the log or try again later.',
        'status.ready': 'ready',
        'status.unknown': 'unknown',
        'status.line.status': 'Service status: {status}',
        'status.line.api': 'API version: {api_version}',
        'status.line.plugin_version': 'Plugin version: {version}',
        'status.line.repositories': 'Repositories: {count}',
        'status.line.sources': 'Sources: {sources}',
        'status.source_item': '{repo_id} ({name}, {policy})',
        'status.source_separator': '; ',
        'status.policy.installable': 'installable',
        'status.policy.browse_only': 'browse only',
        'status.no_sources': 'none',
        'local.header': 'Local plugin inventory (page {page}/{pages}, {total} total, {page_size} per page)',
        'local.item': '{index}. {plugin_id} @ {version} | enabled:{enabled} | loaded:{loaded} | format:{format} | '
                      'source:{source} | dependencies:{dependencies}',
        'local.unknown_id': 'unknown plugin',
        'local.unknown_version': 'unknown version',
        'local.yes': 'yes',
        'local.no': 'no',
        'local.none': '-',
        'local.empty': 'No plugins.',
        'local.page_out_of_range': 'Page {page} is out of range ({pages} pages, {total} items).',
        'search.header': 'Catalogue of repository {repo_id} (page {page}/{pages}, {total} total, {page_size} per page{stale})',
        'search.stale': ', using stale cache',
        'search.item': '{index}. {plugin_id} @ {latest_version} (versions: {version_count})',
        'search.empty': 'No matching plugins.',
        'search.page_out_of_range': 'Page {page} is out of range ({pages} pages, {total} items).',
        'versions.header': 'Versions of plugin {plugin_id} in repository {repo_id} ({total} total{filter})',
        'versions.filter': ', filtered by version {version}',
        'versions.item': '{index}. {version} | prerelease:{prerelease} | compatible:{compatible} | '
                         'digest:{has_digest} | size:{size}',
        'versions.more': 'Showing the first {shown} versions; query an exact version for details.',
        'versions.empty': 'This plugin has no available versions.',
    },
}


def normalize_language(value):
    if not isinstance(value, str):
        return None
    text = value.strip().lower().replace('-', '_')
    if text in MESSAGES:
        return text
    if text.startswith('zh'):
        return 'zh_cn'
    if text.startswith('en'):
        return 'en_us'
    return None


def language_for(source, server=None):
    try:
        preference = source.get_preference()
        language = normalize_language(getattr(preference, 'language', None))
        if language is not None:
            return language
    except Exception:
        pass
    try:
        language = normalize_language(server.get_mcdr_language())
        if language is not None:
            return language
    except Exception:
        pass
    return DEFAULT_LANGUAGE


def text(language, key, **params):
    lang = normalize_language(language) or DEFAULT_LANGUAGE
    template = MESSAGES[lang].get(key)
    if template is None:
        template = MESSAGES[DEFAULT_LANGUAGE].get(key, '')
    if not params:
        return template
    try:
        return template.format(**params)
    except (KeyError, ValueError, IndexError):
        return MESSAGES[DEFAULT_LANGUAGE].get(key, '')
