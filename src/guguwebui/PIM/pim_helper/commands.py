"""外部插件的可选 !!pim 只读命令适配；仅由 MCDR 入口的 on_load 注册。"""

from collections.abc import Mapping

from mcdreforged.api.command import GreedyText, Literal

from . import locales
from .contract import API_MAJOR, PLUGIN_ID, PLUGIN_ID_PATTERN, REPO_ID_PATTERN, VERSION_PATTERN

HELP_PERMISSION = 0
READ_COMMAND_PERMISSION = 2
CHANGE_COMMAND_PERMISSION = 4
PAGE_SIZE = 10
VERSION_PAGE_SIZE = 20
MAX_OUTPUT = 4000
FUTURE_WRITE_COMMANDS = ('plan', 'confirm', 'apply', 'cancel', 'recover')

_ERROR_KEYS = {
    'repo_not_found': 'error.repo_not_found',
    'plugin_not_found': 'error.plugin_not_found',
    'version_not_found': 'error.version_not_found',
    'source_unavailable': 'error.source_unavailable',
    'repository_config_invalid': 'error.repository_config_invalid',
    'state_unavailable': 'error.state_unavailable',
    'inventory_unavailable': 'error.inventory_unavailable',
    'invalid_query': 'error.invalid_query',
    'invalid_page': 'error.invalid_page',
    'invalid_plugin_id': 'error.invalid_plugin_id',
    'invalid_version': 'error.invalid_version',
    'invalid_request': 'error.invalid_request',
}


def _clean(value, limit=128):
    if value is None:
        return ''
    text = ''.join(ch if ch.isprintable() else ' ' for ch in str(value))
    text = ' '.join(text.split())
    if len(text) > limit:
        text = text[:max(0, limit - 3)] + '...'
    return text


def _reply(source, message, language):
    try:
        source.reply(_bounded(message))
    except Exception:
        pass


def _bounded(message):
    if len(message) <= MAX_OUTPUT:
        return message
    return message[:MAX_OUTPUT - 3] + '...'


def _permission_level(source):
    if source is None:
        return None
    try:
        if hasattr(source, 'get_permission_level'):
            level = source.get_permission_level()
            if isinstance(level, bool) or not isinstance(level, int):
                return None
            return level
    except Exception:
        return None
    return None


def _has_permission(source, required):
    if source is None:
        return False
    try:
        if hasattr(source, 'get_permission_level'):
            level = source.get_permission_level()
            if isinstance(level, bool) or not isinstance(level, int):
                return False
            return level >= required
        if hasattr(source, 'has_permission'):
            return bool(source.has_permission(required))
    except Exception:
        return False
    return False


def _reply_permission(source, language, required):
    level = _permission_level(source)
    current = _clean(level, 16) if level is not None else locales.text(language, 'permission.unknown')
    _reply(source, locales.text(language, 'permission_denied', required=required, current=current), language)


def _invalid_arguments(source, language, usage_key):
    usage = locales.text(language, usage_key)
    _reply(source, locales.text(language, 'invalid_arguments', usage=usage), language)


def _reply_error(source, language, code, **params):
    key = _ERROR_KEYS.get(code)
    if key is None:
        message = locales.text(language, 'error.generic')
    else:
        safe = {name: _clean(value, 128) for name, value in params.items()}
        message = locales.text(language, key, **safe)
    _reply(source, message, language)


def _parse_page(token):
    if not isinstance(token, str) or not token.isdigit() or len(token) > 6:
        return None
    page = int(token)
    return page if page >= 1 else None


def _service(service_getter):
    try:
        service = service_getter()
    except Exception:
        return None
    return service


def _plugin_version(server):
    try:
        metadata = server.get_plugin_metadata(PLUGIN_ID)
        if metadata is None:
            return None
        version = metadata.get('version') if isinstance(metadata, Mapping) else getattr(metadata, 'version', None)
        return _clean(version, 64) or None
    except Exception:
        return None


def _yes_no(language, value):
    return locales.text(language, 'local.yes' if value is True else 'local.no')


def _format_dependencies(language, dependencies):
    if not isinstance(dependencies, Mapping) or not dependencies:
        return locales.text(language, 'local.none')
    parts = []
    for key, value in list(dependencies.items())[:16]:
        name = _clean(key, 64)
        constraint = _clean(value, 64)
        if name:
            parts.append((name + ' ' + constraint).strip())
    if len(dependencies) > 16:
        parts.append('...')
    return _clean(', '.join(parts), 120) if parts else locales.text(language, 'local.none')


def _pages(total, page_size):
    return max(1, (total + page_size - 1) // page_size)


def _handle_help(source, tokens, service_getter, server):
    language = locales.language_for(source, server)
    if len(tokens) > 1:
        _invalid_arguments(source, language, 'usage.help')
        return
    _reply(source, locales.text(language, 'help'), language)


def _handle_status(source, tokens, service_getter, server):
    language = locales.language_for(source, server)
    if len(tokens) != 1:
        _invalid_arguments(source, language, 'usage.status')
        return
    service = _service(service_getter)
    if service is None:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    try:
        description = service.describe()
        repositories = service.list_repositories()
    except RuntimeError:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    except Exception:
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    if not isinstance(description, Mapping):
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    if isinstance(repositories, Mapping) and 'error' in repositories:
        _reply_error(source, language, repositories.get('error'))
        return
    if not isinstance(repositories, Mapping) or not isinstance(repositories.get('items'), list):
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    status_value = description.get('status')
    if status_value == 'ready':
        status_text = locales.text(language, 'status.ready')
    else:
        status_text = _clean(status_value, 32) or locales.text(language, 'status.unknown')
    api_version = _clean(description.get('api_version', API_MAJOR), 16) or str(API_MAJOR)
    plugin_version = _plugin_version(server) or locales.text(language, 'status.unknown')
    sources = []
    for item in repositories['items'][:32]:
        if not isinstance(item, Mapping):
            continue
        repo_id = _clean(item.get('repo_id'), 48)
        if not repo_id:
            continue
        name = _clean(item.get('name'), 64) or locales.text(language, 'status.unknown')
        policy = locales.text(language, 'status.policy.installable'
                              if item.get('allow_install') is True else 'status.policy.browse_only')
        sources.append(locales.text(language, 'status.source_item',
                                    repo_id=repo_id, name=name, policy=policy))
    source_text = locales.text(language, 'status.source_separator').join(sources) \
        if sources else locales.text(language, 'status.no_sources')
    lines = [
        locales.text(language, 'status.line.status', status=status_text),
        locales.text(language, 'status.line.api', api_version=api_version),
        locales.text(language, 'status.line.plugin_version', version=plugin_version),
        locales.text(language, 'status.line.repositories', count=len(repositories['items'])),
        locales.text(language, 'status.line.sources', sources=source_text),
    ]
    _reply(source, '\n'.join(lines), language)


def _handle_local(source, tokens, service_getter, server):
    language = locales.language_for(source, server)
    if len(tokens) > 2:
        _invalid_arguments(source, language, 'usage.local')
        return
    page = 1 if len(tokens) == 1 else _parse_page(tokens[1])
    if page is None:
        _reply(source, locales.text(language, 'error.invalid_page'), language)
        return
    service = _service(service_getter)
    if service is None:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    offset = (page - 1) * PAGE_SIZE
    try:
        result = service.list_installed(offset=offset, limit=PAGE_SIZE)
    except RuntimeError:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    except ValueError as exc:
        code = str(exc)
        _reply_error(source, language, code if code in _ERROR_KEYS else 'inventory_unavailable')
        return
    except Exception:
        _reply(source, locales.text(language, 'error.inventory_unavailable'), language)
        return
    if not isinstance(result, Mapping) or not isinstance(result.get('items'), list):
        _reply(source, locales.text(language, 'error.inventory_unavailable'), language)
        return
    total = result.get('total')
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        _reply(source, locales.text(language, 'error.inventory_unavailable'), language)
        return
    pages = _pages(total, PAGE_SIZE)
    if total and page > pages:
        _reply(source, locales.text(language, 'local.page_out_of_range',
                                    page=page, pages=pages, total=total), language)
        return
    lines = [locales.text(language, 'local.header', page=page, pages=pages,
                          total=total, page_size=PAGE_SIZE)]
    for index, row in enumerate(result['items'], start=offset + 1):
        if not isinstance(row, Mapping):
            continue
        plugin_id = _clean(row.get('plugin_id'), 64) or locales.text(language, 'local.unknown_id')
        version = _clean(row.get('version'), 128) or locales.text(language, 'local.unknown_version')
        lines.append(locales.text(
            language, 'local.item', index=index, plugin_id=plugin_id, version=version,
            enabled=_yes_no(language, row.get('enabled')),
            loaded=_yes_no(language, row.get('loaded')),
            format=_clean(row.get('format'), 16) or 'unknown',
            source=_clean(row.get('repo_id'), 48) or locales.text(language, 'local.none'),
            dependencies=_format_dependencies(language, row.get('dependencies')),
        ))
    if total == 0:
        lines.append(locales.text(language, 'local.empty'))
    _reply(source, '\n'.join(lines), language)


def _valid_query(value):
    return isinstance(value, str) and 0 <= len(value) <= 64 and value.isprintable()


def _handle_search(source, tokens, service_getter, server):
    language = locales.language_for(source, server)
    if not 2 <= len(tokens) <= 4:
        _invalid_arguments(source, language, 'usage.search')
        return
    repo_id = tokens[1]
    if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
        _reply(source, locales.text(language, 'error.invalid_repo_id'), language)
        return
    query = tokens[2] if len(tokens) >= 3 else ''
    if not _valid_query(query):
        _reply(source, locales.text(language, 'error.invalid_query'), language)
        return
    page = 1 if len(tokens) < 4 else _parse_page(tokens[3])
    if page is None:
        _reply(source, locales.text(language, 'error.invalid_page'), language)
        return
    service = _service(service_getter)
    if service is None:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    offset = (page - 1) * PAGE_SIZE
    try:
        result = service.search(repo_id, query, offset=offset, limit=PAGE_SIZE)
    except RuntimeError:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    except ValueError as exc:
        code = str(exc)
        _reply_error(source, language, code if code in _ERROR_KEYS else 'invalid_request', repo_id=repo_id)
        return
    except Exception:
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    if not isinstance(result, Mapping):
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    if 'error' in result:
        _reply_error(source, language, result.get('error'), repo_id=repo_id)
        return
    total = result.get('total')
    items = result.get('items')
    if (isinstance(total, bool) or not isinstance(total, int) or total < 0
            or not isinstance(items, list)):
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    pages = _pages(total, PAGE_SIZE)
    if total and page > pages:
        _reply(source, locales.text(language, 'search.page_out_of_range',
                                    page=page, pages=pages, total=total), language)
        return
    stale = locales.text(language, 'search.stale') if result.get('stale') is True else ''
    lines = [locales.text(language, 'search.header', repo_id=repo_id, page=page, pages=pages,
                          total=total, page_size=PAGE_SIZE, stale=stale)]
    for index, item in enumerate(items, start=offset + 1):
        if not isinstance(item, Mapping):
            continue
        plugin_id = _clean(item.get('plugin_id'), 64) or locales.text(language, 'local.unknown_id')
        latest = _clean(item.get('latest_version'), 128) or locales.text(language, 'local.none')
        version_count = item.get('version_count')
        count = str(version_count) if isinstance(version_count, int) and not isinstance(version_count, bool) else '0'
        lines.append(locales.text(language, 'search.item', index=index, plugin_id=plugin_id,
                                  latest_version=latest, version_count=count))
    if total == 0:
        lines.append(locales.text(language, 'search.empty'))
    _reply(source, '\n'.join(lines), language)


def _handle_versions(source, tokens, service_getter, server):
    language = locales.language_for(source, server)
    if not 3 <= len(tokens) <= 4:
        _invalid_arguments(source, language, 'usage.versions')
        return
    repo_id, plugin_id = tokens[1], tokens[2]
    if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
        _reply(source, locales.text(language, 'error.invalid_repo_id'), language)
        return
    if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        _reply(source, locales.text(language, 'error.invalid_plugin_id'), language)
        return
    version = tokens[3] if len(tokens) == 4 else None
    if version is not None and (not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version)):
        _reply(source, locales.text(language, 'error.invalid_version'), language)
        return
    service = _service(service_getter)
    if service is None:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    try:
        result = service.versions(repo_id, plugin_id, version, offset=0, limit=VERSION_PAGE_SIZE)
    except RuntimeError:
        _reply(source, locales.text(language, 'service_unavailable'), language)
        return
    except ValueError as exc:
        code = str(exc)
        _reply_error(source, language, code if code in _ERROR_KEYS else 'invalid_request',
                     repo_id=repo_id, plugin_id=plugin_id, version=version or '')
        return
    except Exception:
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    if not isinstance(result, Mapping):
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    if 'error' in result:
        _reply_error(source, language, result.get('error'),
                     repo_id=repo_id, plugin_id=plugin_id, version=version or '')
        return
    total = result.get('total')
    items = result.get('items')
    if (isinstance(total, bool) or not isinstance(total, int) or total < 0
            or not isinstance(items, list)):
        _reply(source, locales.text(language, 'error.generic'), language)
        return
    filter_text = locales.text(language, 'versions.filter', version=version) if version else ''
    lines = [locales.text(language, 'versions.header', repo_id=repo_id, plugin_id=plugin_id,
                          total=total, filter=filter_text)]
    for index, item in enumerate(items[:VERSION_PAGE_SIZE], start=1):
        if not isinstance(item, Mapping):
            continue
        size = item.get('size')
        size_text = str(size) if isinstance(size, int) and not isinstance(size, bool) and size >= 0 \
            else locales.text(language, 'local.none')
        lines.append(locales.text(
            language, 'versions.item', index=index,
            version=_clean(item.get('version'), 128) or locales.text(language, 'local.unknown_version'),
            prerelease=_yes_no(language, item.get('prerelease')),
            compatible=_yes_no(language, item.get('compatible')),
            has_digest=_yes_no(language, item.get('has_digest')),
            size=size_text,
        ))
    if total == 0:
        lines.append(locales.text(language, 'versions.empty'))
    elif total > len(items[:VERSION_PAGE_SIZE]):
        lines.append(locales.text(language, 'versions.more', shown=len(items[:VERSION_PAGE_SIZE])))
    _reply(source, '\n'.join(lines), language)


_HANDLERS = {
    'help': _handle_help,
    'status': _handle_status,
    'local': _handle_local,
    'search': _handle_search,
    'versions': _handle_versions,
}


def run_command(source, arguments, *, service_getter, server=None):
    tokens = arguments.split() if isinstance(arguments, str) else []
    if not tokens:
        return _handle_help(source, [], service_getter, server)
    command = tokens[0]
    if command == 'help':
        return _handle_help(source, tokens, service_getter, server)
    if command in FUTURE_WRITE_COMMANDS:
        language = locales.language_for(source, server)
        if not _has_permission(source, CHANGE_COMMAND_PERMISSION):
            _reply_permission(source, language, CHANGE_COMMAND_PERMISSION)
            return
        _reply(source, locales.text(language, 'write_not_implemented'), language)
        return
    if not _has_permission(source, READ_COMMAND_PERMISSION):
        language = locales.language_for(source, server)
        _reply_permission(source, language, READ_COMMAND_PERMISSION)
        return
    handler = _HANDLERS.get(command)
    if handler is None:
        language = locales.language_for(source, server)
        _reply(source, locales.text(language, 'unknown_subcommand'), language)
        return
    handler(source, tokens, service_getter, server)


def build_command_node(server, service_getter):
    def callback(text):
        def handle(source, context):
            run_command(source, text, service_getter=service_getter, server=server)
        return handle

    def with_args(name):
        def handle(source, context):
            extra = str(context.get('args') or '')
            run_command(source, (name + ' ' + extra).strip(),
                        service_getter=service_getter, server=server)
        return handle

    root = Literal('!!pim')
    root.runs(callback(''))
    for name in ('help', 'status', 'local', 'search', 'versions'):
        node = Literal(name)
        node.runs(callback(name))
        node.then(GreedyText('args').runs(with_args(name)))
        root.then(node)
    root.then(GreedyText('args').runs(lambda source, context: run_command(
        source, str(context.get('args') or ''), service_getter=service_getter, server=server)))
    return root


def register_commands(server, service_getter):
    node = build_command_node(server, service_getter)
    server.register_command(node)
    if hasattr(server, 'register_help_message'):
        server.register_help_message(
            '!!pim',
            {'zh_cn': locales.MESSAGES['zh_cn']['help.short'],
             'en_us': locales.MESSAGES['en_us']['help.short']},
            HELP_PERMISSION,
        )
    return node
