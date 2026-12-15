"""图片下载：每跳校验重定向（SSRF 不因跳转失守；NT CDN 3xx 图片可下载）。"""
import asyncio
from types import SimpleNamespace

import httpx

from src.services.vision import VisionService


class _Cfg:
    MAX_IMAGE_DOWNLOAD_BYTES = 5 * 1024 * 1024
    IMAGE_ALLOWED_HOSTS = None
    IMAGE_ALLOWED_REDIRECTS = 3
    IMAGE_DOWNLOAD_MAX_REDIRECTS = 3


class _NoImage:
    def _looks_like_image(self, b):
        return True


def _make(handler, ip="93.184.216.34"):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    svc = VisionService(_Cfg(), lambda: client)

    async def _resolve(host, port):
        return [ip]

    svc._resolve_ips = _resolve
    return svc, client


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 128


def test_redirect_followed_with_validation(tmp_path):
    seen = []

    def handler(request):
        seen.append((request.headers.get("host"), request.url.host, str(request.url)))
        if request.url.path.startswith("/img"):
            return httpx.Response(302, headers={"location": "https://cdn.example.com/real.png"})
        return httpx.Response(200, content=PNG)

    svc, client = _make(handler)
    out = asyncio.run(svc._download_image("https://multimedia.example.com/img?x=1", timeout=10))
    assert out == PNG
    # 连接 pin 到已校验 IP（保留原始 Host 头），重定向每一跳重新校验并 pin
    assert [(h, host) for h, host, _u in seen] == [
        ("multimedia.example.com", "93.184.216.34"),
        ("cdn.example.com", "93.184.216.34"),
    ]
    assert seen[0][2].endswith("/img?x=1") and seen[1][2].endswith("/real.png")
    asyncio.run(client.aclose())


def test_redirect_to_private_rejected():
    seen = []

    def handler(request):
        seen.append((request.headers.get("host"), request.url.host, str(request.url)))
        if request.url.path.startswith("/a"):
            return httpx.Response(302, headers={"location": "http://169.254.169.254/meta"})
        return httpx.Response(200, content=PNG)

    svc, client = _make(handler)
    out = asyncio.run(svc._download_image("https://pub.example.com/a", timeout=10))
    assert out is None            # 内网元数据跳转被拒 → 不下载
    assert seen == [("pub.example.com", "93.184.216.34", seen[0][2])]   # 只请求了第一跳
    assert seen[0][2].endswith("/a")
    asyncio.run(client.aclose())


def test_no_redirect_plain_download():
    def handler(request):
        return httpx.Response(200, content=PNG)

    svc, client = _make(handler)
    out = asyncio.run(svc._download_image("https://cdn.example.com/x.png", timeout=10))
    assert out == PNG
    asyncio.run(client.aclose())


async def test_describe_local_image_opens_resolved_file_uri(tmp_path, monkeypatch):
    path = tmp_path / "sticker.png"
    path.write_bytes(PNG)
    cfg = SimpleNamespace(MAX_IMAGE_DOWNLOAD_BYTES=len(PNG), VISION_MODEL="vision",
                          VISION_API_URL="https://example.com/vision", VISION_API_KEY="key",
                          VISION_TIMEOUT=5)
    service = VisionService(cfg, lambda: None)

    async def describe(data, model, url, key, timeout):
        assert data == PNG
        return "贴图"

    monkeypatch.setattr(service, "_describe_image_bytes", describe)
    assert await service.describe_image_file(path.as_uri()) == "贴图"
