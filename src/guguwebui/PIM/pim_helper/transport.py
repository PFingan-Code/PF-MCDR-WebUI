"""目录专用 HTTPS 传输：逐跳检查、固定连接地址，TLS 仍验证原主机名。"""

import http.client
import ipaddress
import re
import socket
import ssl
import threading
from concurrent.futures import Future, TimeoutError as FutureTimeout
from time import monotonic
from urllib.parse import urljoin, urlsplit


_SLOTS = threading.BoundedSemaphore(3)
_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_REDIRECTS = (301, 302, 303, 307, 308)
_FAKE_IPV4 = ipaddress.ip_network('198.18.0.0/15')
_FAKE_IPV6 = ipaddress.ip_network('2001:2::/48')
_GITHUB_ASSET_HOSTS = frozenset({'release-assets.githubusercontent.com'})
_GITHUB_RELEASE_PATH = re.compile(
    r'^/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})'
    r'/releases/download/([^/]{1,200})/([^/]{1,200})$')


class ResponseStatusError(ValueError):
    def __init__(self, status, headers=None):
        self.status = status
        self.headers = dict(headers or {})
        super().__init__('http_status')


def _public(address):
    ip = ipaddress.ip_address(address)
    if ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        return False
    if ip.version == 6:
        # 不允许 IPv4 映射、转换/隧道地址或带作用域的地址。
        if ip.scope_id or ip.sixtofour is not None or ip.teredo is not None:
            return False
        if ip in _FAKE_IPV6:
            return True
        return ip.is_global and ip in ipaddress.ip_network('2000::/3') and not ip.is_reserved
    if ip in _FAKE_IPV4:
        return True
    return ip.is_global and not ip.is_reserved and not ip.is_private


def _check_text(url, *, allow_query=False, limit=2048):
    if (not isinstance(url, str) or not 1 <= len(url) <= limit or not url.isascii()
            or any(c <= ' ' or c in '\\#\x7f' or (c == '?' and not allow_query) for c in url)):
        raise ValueError('invalid_url')


def index_url(url, *, allow_query=False, limit=2048):
    _check_text(url, allow_query=allow_query, limit=limit)
    parts = urlsplit(url)
    host = parts.hostname
    authority = f'[{host}]' if host and ':' in host else host
    if (parts.scheme != 'https' or not host or parts.username is not None
            or parts.netloc.lower() not in (authority, f'{authority}:443') or len(host) > 253):
        raise ValueError('invalid_origin')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        labels = host.split('.')
        if len(labels) < 2 or labels[-1].isdigit() or not all(_LABEL.fullmatch(s) for s in labels):
            raise ValueError('invalid_host') from None
    else:
        if not _public(host):
            raise ValueError('invalid_address')
    if parts.fragment:
        raise ValueError('invalid_url')
    return parts


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError('index_timeout')
    return min(4.0, remaining)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, deadline):
        super().__init__(host, 443, timeout=_remaining(deadline), context=ssl.create_default_context())
        self.deadline = deadline

    def connect(self):
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(not _public(addr[0]) for *_, addr in addresses):
            raise ValueError('invalid_address')
        # 不再交给连接库解析域名，也不使用环境中的代理或凭据。
        for family, kind, proto, _, address in addresses[:4]:
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(_remaining(self.deadline))
                sock.connect(address)
            except OSError:
                sock.close()
                continue
            try:
                sock.settimeout(_remaining(self.deadline))
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
            return
        raise OSError('connection_failed')


def _read(response, limit, deadline):
    if response.status != 200:
        headers = {}
        for name in ('X-RateLimit-Remaining', 'X-RateLimit-Reset', 'Retry-After'):
            value = response.getheader(name)
            if value is not None:
                headers[name.lower()] = value
        raise ResponseStatusError(response.status, headers)
    length = response.getheader('Content-Length')
    transfer = response.getheader('Transfer-Encoding', '').lower()
    if (response.getheader('Content-Encoding', 'identity').lower() != 'identity'
            or transfer not in ('', 'chunked') or (transfer and length is not None)):
        raise ValueError('invalid_response')
    if length is not None and (not re.fullmatch('[0-9]{1,12}', length) or int(length) > limit):
        raise ValueError('invalid_length')
    body = bytearray()
    while len(body) <= limit:
        _remaining(deadline)
        chunk = response.read1(min(65536, limit + 1 - len(body)))
        if not chunk:
            if length is not None and int(length) != len(body):
                raise ValueError('incomplete_response')
            return bytes(body)
        body.extend(chunk)
    raise ValueError('input_limit')


def _download(url, limit, deadline, *, allow_query=False, allow_github_release=False):
    initial = index_url(url, allow_query=allow_query)
    origin = initial.hostname
    if allow_github_release and not (origin == 'github.com'
                                     and _GITHUB_RELEASE_PATH.fullmatch(initial.path)):
        raise ValueError('invalid_origin')
    previous = None
    for _ in range(4):
        query_allowed = allow_query or (allow_github_release and (
            previous in _GITHUB_ASSET_HOSTS or previous == 'github.com'))
        parts = index_url(url, allow_query=query_allowed, limit=4096 if allow_github_release else 2048)
        host = parts.hostname
        if host != origin and not (allow_github_release and host in _GITHUB_ASSET_HOSTS):
            raise ValueError('origin_changed')
        conn = _PinnedHTTPS(host, deadline)
        try:
            target = parts.path or '/'
            if parts.query:
                target += '?' + parts.query
            conn.request('GET', target, headers={
                'Accept-Encoding': 'identity', 'Connection': 'close',
                'User-Agent': 'PF-MCDR-WebUI-PIM/2',
            })
            with conn.getresponse() as response:
                if response.status not in _REDIRECTS:
                    return _read(response, limit, deadline)
                location = response.getheader('Location')
                location_query = allow_query or (allow_github_release and (
                    host == 'github.com' or host in _GITHUB_ASSET_HOSTS))
                _check_text(location, allow_query=location_query,
                            limit=4096 if allow_github_release else 2048)
                url = urljoin(url, location)
                previous = host
        finally:
            conn.close()
    raise ValueError('redirect_limit')


def _run_download(url, limit, timeout, **options):
    """系统 DNS 可能阻塞；超时丢弃结果，工作线程只做 IO，不写缓存。"""
    if not _SLOTS.acquire(blocking=False):
        raise TimeoutError('transport_busy')
    result = Future()
    deadline = monotonic() + timeout

    def run():
        try:
            result.set_result(_download(url, limit, deadline, **options))
        except BaseException as exc:
            result.set_exception(exc)
        finally:
            _SLOTS.release()

    try:
        threading.Thread(target=run, name='PIM-catalogue', daemon=True).start()
    except RuntimeError:
        _SLOTS.release()
        raise
    try:
        return result.result(timeout=max(0, deadline - monotonic()))
    except FutureTimeout:
        raise TimeoutError('index_timeout') from None


def fetch_index(url: str, limit: int, *, timeout=10.0, allow_query=False) -> bytes:
    return _run_download(url, limit, timeout, allow_query=allow_query)


def fetch_github_artifact(url: str, limit: int, *, timeout=10.0) -> bytes:
    """仅用于 github.com 的 Release 附件下载，允许跳转到官方资源 CDN。"""
    parts = index_url(url)
    if parts.hostname != 'github.com' or not _GITHUB_RELEASE_PATH.fullmatch(parts.path):
        raise ValueError('invalid_origin')
    return _run_download(url, limit, timeout, allow_github_release=True)


def fetch_artifact(url: str, limit: int, *, timeout=10.0) -> bytes:
    parts = index_url(url)
    if parts.hostname == 'github.com' and _GITHUB_RELEASE_PATH.fullmatch(parts.path):
        return _run_download(url, limit, timeout, allow_github_release=True)
    return _run_download(url, limit, timeout)
