"""仅模拟 DNS、TLS 和 HTTP 响应；不向外部发起任何实际连接。"""

import io
import socket
import ssl
from threading import Event
from types import SimpleNamespace

import pytest

from guguwebui.PIM.pim_helper import transport


URL = 'https://catalogue.example/index'


def addresses(*ips):
    return [(socket.AF_INET6 if ':' in ip else socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, 443))
            for ip in ips]


def fake_context(wrap_socket):
    # Python 3.11+ HTTPSConnection.__init__ reads these SSLContext attributes.
    return SimpleNamespace(
        verify_mode=ssl.CERT_REQUIRED,
        check_hostname=True,
        wrap_socket=wrap_socket,
    )


@pytest.fixture
def network(monkeypatch):
    requests, results = [], []

    class Socket:
        def settimeout(self, timeout):
            assert timeout > 0

        def connect(self, address):
            requests.append(address)

        def sendall(self, data):
            assert data.startswith(b'GET /') and b'Host: catalogue.example\r\n' in data

        def makefile(self, mode):
            return io.BytesIO(results.pop(0))

        def close(self):
            pass

    def tls(sock, server_hostname):
        assert server_hostname == 'catalogue.example'
        return sock

    monkeypatch.setattr(transport.socket, 'socket', lambda *args: Socket())
    monkeypatch.setattr(transport.ssl, 'create_default_context', lambda: fake_context(tls))
    monkeypatch.setattr(transport.socket, 'getaddrinfo', lambda *args, **kwargs: addresses('93.184.216.34'))
    return requests, results


def test_tls_uses_checked_address_and_original_hostname(network):
    requests, results = network
    results.extend([b'HTTP/1.1 302 Found\r\nLocation: /new\r\n\r\n', b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]'])
    assert transport.fetch_index(URL, 2) == b'[]'
    assert requests == [('93.184.216.34', 443)] * 2


@pytest.mark.parametrize('ip', ['127.0.0.1', '192.168.0.1', '169.254.1.2', '100.64.1.1', '224.0.0.1',
                                '::1', '::ffff:127.0.0.1', 'fc00::1', '2002:7f00:1::', '64:ff9b::7f00:1'])
def test_redirect_resolves_again_and_rejects_mixed_addresses(network, monkeypatch, ip):
    requests, results = network
    answers = iter([addresses('93.184.216.34'), addresses('93.184.216.34', ip)])
    monkeypatch.setattr(transport.socket, 'getaddrinfo', lambda *args, **kw: next(answers))
    results.append(b'HTTP/1.1 302 Found\r\nLocation: /new\r\n\r\n')
    with pytest.raises(ValueError):
        transport.fetch_index(URL, 10)
    assert len(requests) == 1


@pytest.mark.parametrize('response', [
    b'302 Found\r\nLocation: //other.example/file\r\n\r\n',
    b'302 Found\r\nLocation: http://catalogue.example/file\r\n\r\n',
    b'302 Found\r\nLocation: https://user@catalogue.example/file\r\n\r\n',
    b'200 OK\r\nContent-Length: 3\r\n\r\nabc', b'200 OK\r\n\r\nabc',
    b'200 OK\r\nContent-Length: 2\r\n\r\na', b'200 OK\r\nContent-Encoding: gzip\r\n\r\n',
    b'200 OK\r\nContent-Length: 2\r\nContent-Length: 3\r\n\r\n[]', b'503 Error\r\n\r\n',
])
def test_refuse_unsafe_redirects_and_bad_responses(network, response):
    requests, results = network
    results.append(b'HTTP/1.1 ' + response)
    with pytest.raises(ValueError):
        transport.fetch_index(URL, 2)
    assert len(requests) == 1


def test_deadline_includes_stalled_resolution(network, monkeypatch):
    release = Event()
    try:
        monkeypatch.setattr(transport.socket, 'getaddrinfo', lambda *args, **kw: release.wait(3) and [])
        with pytest.raises(TimeoutError):
            transport.fetch_index(URL, 5, timeout=0.1)
    finally:
        release.set()
    assert not network[0]


def test_fake_ip_benchmark_ranges_are_accepted_but_private_are_not():
    for allowed in ('198.18.0.143', '198.19.255.254', '2001:2::88', '2001:2:0:ffff::1'):
        assert transport._public(allowed) is True, allowed
    for rejected in ('10.0.0.1', '172.16.0.1', '192.168.1.1', '127.0.0.1', '169.254.1.1',
                     '::1', 'fd00::1', 'fe80::1', '::ffff:198.18.0.1', '224.0.0.1', '2002:7f00:1::'):
        assert transport._public(rejected) is False, rejected


@pytest.mark.parametrize('ip', ['198.18.0.143', '2001:2::88'])
def test_pinned_tls_accepts_fake_ip_addresses(monkeypatch, ip):
    requests, results = [], []
    sent = []

    class Socket:
        def settimeout(self, timeout):
            assert timeout > 0

        def connect(self, address):
            requests.append(address)

        def sendall(self, data):
            sent.append(data)

        def makefile(self, mode):
            return io.BytesIO(results.pop(0))

        def close(self):
            pass

    def tls(sock, server_hostname):
        assert server_hostname == 'catalogue.example'
        return sock

    monkeypatch.setattr(transport.socket, 'socket', lambda *args: Socket())
    monkeypatch.setattr(transport.ssl, 'create_default_context', lambda: fake_context(tls))
    monkeypatch.setattr(transport.socket, 'getaddrinfo', lambda *args, **kwargs: addresses(ip))
    results.append(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]')
    assert transport.fetch_index(URL, 2) == b'[]'
    assert requests == [(ip, 443)]
    assert b'Host: catalogue.example\r\n' in sent[0]


def test_fake_ip_mixed_with_private_is_still_rejected(monkeypatch):
    requests, results = [], []

    class Socket:
        def settimeout(self, timeout):
            pass

        def connect(self, address):
            requests.append(address)

        def sendall(self, data):
            pass

        def makefile(self, mode):
            return io.BytesIO(results.pop(0))

        def close(self):
            pass

    monkeypatch.setattr(transport.socket, 'socket', lambda *args: Socket())
    monkeypatch.setattr(transport.ssl, 'create_default_context',
                        lambda: fake_context(lambda sock, server_hostname: sock))
    monkeypatch.setattr(transport.socket, 'getaddrinfo',
                        lambda *args, **kw: addresses('198.18.0.143', '10.0.0.1'))
    results.append(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]')
    with pytest.raises(ValueError):
        transport.fetch_index(URL, 2)
    assert not requests


def _github_network(monkeypatch, results, hosts):
    requests, sent = [], []

    class Socket:
        def settimeout(self, timeout):
            assert timeout > 0

        def connect(self, address):
            requests.append((hosts[0], address))

        def sendall(self, data):
            sent.append(data)

        def makefile(self, mode):
            return io.BytesIO(results.pop(0))

        def close(self):
            pass

    def tls(sock, server_hostname):
        assert server_hostname == hosts[0]
        hosts.pop(0)
        return sock

    monkeypatch.setattr(transport.socket, 'socket', lambda *args: Socket())
    monkeypatch.setattr(transport.ssl, 'create_default_context', lambda: fake_context(tls))
    monkeypatch.setattr(transport.socket, 'getaddrinfo',
                        lambda *args, **kwargs: addresses('93.184.216.34'))
    return requests, sent


def test_github_release_artifact_redirect_to_official_cdn_keeps_query(monkeypatch):
    hosts = ['github.com', 'release-assets.githubusercontent.com']
    results = [
        b'HTTP/1.1 302 Found\r\nLocation: https://release-assets.githubusercontent.com/github-production-release-asset/1/2?sp=r&sig=abc\r\n\r\n',
        b'HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndata',
    ]
    requests, sent = _github_network(monkeypatch, results, hosts)
    url = 'https://github.com/owner/repo/releases/download/v1.0.0/pkg.mcdr'
    assert transport.fetch_artifact(url, 10) == b'data'
    assert [host for host, _ in requests] == ['github.com', 'release-assets.githubusercontent.com']
    assert sent[1].startswith(b'GET /github-production-release-asset/1/2?sp=r&sig=abc HTTP/1.1\r\n')
    assert b'Host: release-assets.githubusercontent.com\r\n' in sent[1]
    assert b'User-Agent: PF-MCDR-WebUI-PIM/2\r\n' in sent[0]


def test_github_release_artifact_rejects_other_cross_host_redirects(monkeypatch):
    hosts = ['github.com']
    results = [b'HTTP/1.1 302 Found\r\nLocation: https://evil.example/file\r\n\r\n']
    requests, _ = _github_network(monkeypatch, results, hosts)
    url = 'https://github.com/owner/repo/releases/download/v1.0.0/pkg.mcdr'
    with pytest.raises(ValueError):
        transport.fetch_artifact(url, 10)
    assert len(requests) == 1


def test_catalogue_fetch_still_rejects_cross_host_and_query(monkeypatch):
    hosts = ['catalogue.example']
    results = [b'HTTP/1.1 302 Found\r\nLocation: https://release-assets.githubusercontent.com/file\r\n\r\n']
    requests, _ = _github_network(monkeypatch, results, hosts)
    with pytest.raises(ValueError):
        transport.fetch_index(URL, 10)
    assert len(requests) == 1
    with pytest.raises(ValueError):
        transport.fetch_index('https://api.github.com/repos/o/r/releases?per_page=100', 10)
    with pytest.raises(ValueError):
        transport.fetch_github_artifact('https://github.com/owner/repo/archive/refs/heads/main.zip', 10)


def test_api_query_allowed_only_when_requested(monkeypatch):
    hosts = ['api.github.com']
    results = [b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n[]']
    requests, sent = _github_network(monkeypatch, results, hosts)
    url = 'https://api.github.com/repos/o/r/releases?per_page=100'
    assert transport.fetch_index(url, 10, allow_query=True) == b'[]'
    assert sent[0].startswith(b'GET /repos/o/r/releases?per_page=100 HTTP/1.1\r\n')
    assert len(requests) == 1
