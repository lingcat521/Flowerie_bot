"""Code Scanning #51 (py/full-ssrf) 的证明性测试 —— 三层防线必须在网络请求之前。

背景：CodeQL 对 src/plugins/installer.py client.stream("GET", url) 报了 critical 级
py/full-ssrf（"整个 URL 都来自用户输入"）。审计结论是**误报**，理由：
    1. validate_mcp_server_url(url)      —— 字面量校验（scheme/userinfo/回环/私网/后缀）
    2. _check_dns(parts)                 —— 解析结果校验（抗 DNS rebinding）+ IP pin
    3. follow_redirects=False            —— 拒绝任何 3xx 二次跳转
三层都在 sink 之前，且任一层失败都会抛 PluginInstallError —— URL 无法带着不安全的目标走到请求处。

除结构与纯函数外，本文件用行为测试锁死：
- 各类 SSRF 字面量 / DNS 解析到私网时，httpx.AsyncClient 从未被创建；
- 公网主机被 pin 到已校验 IP（Host 头 + SNI 保留），3xx 直接抛错且只发一次请求；
- build_pinned_request_target 的 Host/SNI/连接目标正确。
"""
import asyncio
from pathlib import Path

import pytest

from src.core.sanitizer import build_pinned_request_target, validate_mcp_server_url
from src.plugins.installer import PluginInstaller, PluginInstallError

INSTALLER = "src/plugins/installer.py"


def _installer_source() -> str:
    return Path(INSTALLER).read_text(encoding="utf-8")


def test_both_ssrf_defenses_precede_the_network_call():
    """两个 sanitizer 必须出现在 client.stream(...) 之前（顺序错了防线就失效）。"""
    src = _installer_source()
    i_literal = src.find("validate_mcp_server_url(url)")
    i_dns = src.find("await self._check_dns(parts)")
    i_sink = src.find('client.stream("GET", url')
    assert i_literal > 0, "找不到字面量校验"
    assert i_dns > 0, "找不到 DNS 解析校验"
    assert i_sink > 0, "找不到网络请求"
    assert i_literal < i_sink and i_dns < i_sink, (
        "SSRF 防线必须在请求之前：literal=%d dns=%d sink=%d" % (i_literal, i_dns, i_sink))


def test_redirects_are_refused():
    """不做二次跳转（redirect SSRF 的关键）。"""
    src = _installer_source()
    assert "follow_redirects=False" in src
    assert "max_redirects=self.download_max_redirects" in src


def test_literal_sanitizer_rejects_classic_ssrf_payloads():
    """字面量校验：回环 / 私网 / 元数据地址 / userinfo / 非 http(s) / 内网后缀 全部拒绝。"""
    for bad in ("http://127.0.0.1/x.zip", "http://localhost/x.zip", "http://[::1]/x.zip",
                "http://0.0.0.0/x.zip", "http://10.0.0.1/x.zip", "http://192.168.1.1/x.zip",
                "http://172.16.0.1/x.zip", "http://169.254.169.254/latest/meta-data/",
                "http://user:pass@example.com/x.zip", "ftp://example.com/x.zip",
                "http://evil.local/x.zip", "file:///etc/passwd", ""):
        ok, reason = validate_mcp_server_url(bad)
        assert ok is False, "应拒绝：%s" % bad
        assert reason, bad


def test_literal_sanitizer_allows_public_https():
    """正常的公网 https 目标必须放行（避免为过扫描而破坏业务，任务书 §13）。"""
    ok, reason = validate_mcp_server_url("https://example.com/plugin.zip")
    assert ok is True, reason


class _ForbiddenAsyncClient:
    """如果被创建就说明 SSRF 防线没拦住，直接让测试失败。"""

    def __init__(self, *args, **kwargs):
        raise AssertionError("不应创建 httpx.AsyncClient：不安全 URL 走到了网络层")


class _FakeResponse:
    def __init__(self, status_code: int):
        self.status_code = status_code
        self.headers = {}
        self.text = ""

    async def aiter_bytes(self, size: int = 65536):
        if False:  # pragma: no cover - 保持异步生成器接口
            yield b""


class _StreamCtx:
    def __init__(self, status_code: int):
        self.status_code = status_code

    async def __aenter__(self):
        return _FakeResponse(self.status_code)

    async def __aexit__(self, *exc):
        return False


class _SpyAsyncClient:
    """记录 httpx.AsyncClient 构造参数与 stream 调用，不产生真实网络。"""

    instances = []
    next_status = 302

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.stream_calls = []
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, **kwargs):
        self.stream_calls.append((method, url, kwargs))
        return _StreamCtx(type(self).next_status)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/plugin.zip",
    "http://localhost/plugin.zip",
    "http://[::1]/plugin.zip",
    "http://10.0.0.1/plugin.zip",
    "http://192.168.1.1/plugin.zip",
    "http://169.254.169.254/latest/meta-data/a.zip",
    "http://user:pass@example.com/plugin.zip",
    "ftp://example.com/plugin.zip",
    "http://evil.local/plugin.zip",
    "file:///etc/passwd.zip",
])
async def test_ssrf_literals_rejected_before_httpx_client(monkeypatch, tmp_path, url):
    import httpx

    monkeypatch.setattr(httpx, "AsyncClient", _ForbiddenAsyncClient)
    installer = PluginInstaller(str(tmp_path / "plugins"))
    with pytest.raises(PluginInstallError):
        await installer.install_from_url(url)


async def test_dns_resolving_to_private_ip_rejected_before_httpx_client(monkeypatch, tmp_path):
    import httpx

    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, *args, **kwargs):
        return [
            (2, 1, 6, "", ("93.184.216.34", port)),
            (2, 1, 6, "", ("127.0.0.1", port)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(httpx, "AsyncClient", _ForbiddenAsyncClient)
    installer = PluginInstaller(str(tmp_path / "plugins"))
    with pytest.raises(PluginInstallError) as excinfo:
        await installer.install_from_url("http://rebind.example/plugin.zip")
    assert "DNS" in str(excinfo.value) or "dns" in str(excinfo.value), excinfo.value


async def test_public_host_is_pinned_and_3xx_refused_without_second_request(monkeypatch, tmp_path):
    import httpx

    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, *args, **kwargs):
        assert host == "example.com"
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    _SpyAsyncClient.instances = []
    _SpyAsyncClient.next_status = 302
    monkeypatch.setattr(httpx, "AsyncClient", _SpyAsyncClient)
    installer = PluginInstaller(str(tmp_path / "plugins"))
    with pytest.raises(PluginInstallError) as excinfo:
        await installer.install_from_url("http://example.com/plugin.zip")
    assert "302" in str(excinfo.value) or "重定向" in str(excinfo.value), excinfo.value
    assert len(_SpyAsyncClient.instances) == 1
    client = _SpyAsyncClient.instances[0]
    assert client.kwargs.get("follow_redirects") is False
    assert client.kwargs.get("max_redirects") == installer.download_max_redirects
    assert len(client.stream_calls) == 1, "3xx 后不得发起第二次请求"
    method, url, kwargs = client.stream_calls[0]
    assert method == "GET"
    assert url == "http://93.184.216.34/plugin.zip"  # 固定连接到已校验 IP
    assert kwargs["headers"]["Host"] == "example.com"


def test_build_pinned_request_target_sets_host_header_and_sni():
    pinned, headers, ext = build_pinned_request_target(
        "https://example.com:8443/plugin.zip?x=1", "93.184.216.34")
    assert pinned == "https://93.184.216.34:8443/plugin.zip?x=1"
    assert headers == {"Host": "example.com:8443"}
    assert ext == {"sni_hostname": "example.com"}

    pinned6, headers6, ext6 = build_pinned_request_target(
        "https://[2606:2800:220:1:248:1893:25c8:1946]/a.zip", "2001:db8::1")
    assert pinned6 == "https://[2001:db8::1]/a.zip"
    assert headers6 == {"Host": "[2606:2800:220:1:248:1893:25c8:1946]"}
    assert ext6 == {"sni_hostname": "2606:2800:220:1:248:1893:25c8:1946"}
