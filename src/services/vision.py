"""VisionService：视觉识图（从 AIClient 拆分，防上帝类）。

职责：图片下载（SSRF/大小/魔数校验）→ 视觉模型描述。
client 通过 provider 惰性获取（AIClient 的 httpx.AsyncClient 生命周期由其管理）。
"""
import asyncio
import base64
import binascii
import os
from typing import Optional
from urllib.parse import urlsplit

import httpx

from src.core.sanitizer import (
    _literal_ip,
    build_pinned_request_target,
    check_image_url,
    validate_mcp_resolved_ips,
)
from src.utils.llm_headers import auth_headers
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

_DESCRIBE_PROMPT = "详细描述这张表情包图片（80-150字）：人物外观（发色/发型/服装/饰品）、动作与姿态、面部表情、画面氛围、可能的情绪含义，以及适合在什么聊天场景使用。自然流畅的一段话，不要分点，不要提这是一张图片之类的话。"


def _looks_like_image(data: bytes) -> bool:
    """MIME 嗅探：按魔数判断是否为常见图片格式（jpg/png/gif/webp/bmp）。"""
    if not data or len(data) < 8:
        return False
    # JPEG: FF D8 FF
    if data[:3] == b"\xff\xd8\xff":
        return True
    # PNG: 89 50 4E 47 0D 0A 1A 0A
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    # GIF: "GIF87a" / "GIF89a"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    # WebP: "RIFF" .... "WEBP"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    # BMP: "BM"
    if data[:2] == b"BM":
        return True
    return False


def _mime_from_magic(data: bytes) -> str:
    """按魔数返回 MIME（data: URL 的声明类型必须与真实内容一致，否则 400 invalid_media）。"""
    if not data:
        return "image/jpeg"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return "image/jpeg"


class VisionService:
    """视觉识图服务：describe_image / describe_image_file。"""

    def __init__(self, config, client_provider):
        self.config = config
        self._client_provider = client_provider  # () -> httpx.AsyncClient
        self.last_error = ""  # 最近一次下载/描述失败原因（供上层日志）

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client_provider()


    @staticmethod
    def _url_for_log(url: str) -> str:
        """日志用 URL：只保留 scheme://host/path，去掉 query（CDN 直链的签名参数不入日志）。"""
        try:
            from urllib.parse import urlsplit
            p = urlsplit(url or "")
            return f"{p.scheme}://{p.netloc}{p.path}"[:80] or (url or "")[:60]
        except Exception:
            return (url or "")[:60]

    async def describe_image(self, image_url: str) -> Optional[str]:
        """下载图片并调用视觉模型识别，返回一句话描述；失败返回 None。

        视觉模型/网址/key 由环境变量 VISION_MODEL / VISION_API_URL / VISION_API_KEY
        独立配置，留空时回退用 DeepSeek 的 key/网址，默认模型 deepseek-flash。
        """
        if not image_url:
            return None
        model = self.config.VISION_MODEL or "deepseek-flash"
        api_url = self.config.VISION_API_URL or self.config.DEEPSEEK_API_URL
        api_key = self.config.VISION_API_KEY or self.config.DEEPSEEK_API_KEY
        timeout = self.config.VISION_TIMEOUT or 30

        # 1) 获取图片字节（支持 http(s) url 与 data: URI），下载失败重试 1 次
        # P2-7 SSRF/资源防线：scheme 白名单、大小上限、MIME 嗅探、重定向上限。
        try:
            image_bytes = await self._download_image(image_url, timeout)
        except Exception as e:  # noqa: BLE001 - 公开契约：失败返回 None
            logger.error(f"Vision download error: {e}")
            image_bytes = None
        if not image_bytes:
            if not self.last_error:
                self.last_error = "下载返回空或非图片"
            logger.warning(f"Vision download failed ({self.last_error}): {self._url_for_log(image_url)}")
            return None
        return await self._describe_image_bytes(image_bytes, model, api_url, api_key, timeout)

    async def _resolve_ips(self, host: str, port: int):
        """解析主机名 → IP 列表（可被测试覆写，避免真实 DNS）。"""
        infos = await asyncio.get_running_loop().getaddrinfo(host, port)
        return [info[4][0] for info in infos]

    async def _resolve_pinned_target(self, url: str):
        """字面量校验 + DNS 校验，并把连接目标 pin 到已校验 IP（防 DNS rebinding TOCTOU）。

        返回 (ok, reason, (pinned_url, host_headers, extensions))；data: 返回 target=None。
        """
        allowed_hosts = getattr(self.config, "IMAGE_ALLOWED_HOSTS", None)
        ok, reason = check_image_url(url, allowed_hosts)
        if not ok:
            return False, reason, None
        if str(url).startswith("data:"):
            return True, "", None
        try:
            parts = urlsplit(str(url))
            host = (parts.hostname or "").lower().rstrip(".")
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False, "host_parse_failed", None
        if not host:
            return False, "host_missing", None
        literal = _literal_ip(host)
        ip = str(literal) if literal is not None else ""
        if not ip:
            if host in ("localhost", "localhost.localdomain"):
                ip = "127.0.0.1"
            else:
                try:
                    ips = await self._resolve_ips(host, port)
                except Exception as exc:  # noqa: BLE001
                    return False, "dns_failed:%s" % type(exc).__name__, None
                ok2, reason2 = validate_mcp_resolved_ips(host, ips, allowed_hosts)
                if not ok2:
                    return False, reason2, None
                ip = next((str(x) for x in ips if x), "")
        if not ip:
            return False, "dns_empty", None
        try:
            pinned, host_headers, extensions = build_pinned_request_target(url, ip)
        except ValueError:
            return False, "host_parse_failed", None
        return True, "", (pinned, host_headers, extensions)

    async def _image_url_allowed(self, url: str) -> tuple[bool, str]:
        """字面量校验 + 主机名 DNS 解析结果校验（配置白名单除外）。"""
        ok, reason, _target = await self._resolve_pinned_target(url)
        return ok, reason

    async def _download_image(self, image_url: str, timeout: float = 10.0) -> Optional[bytes]:
        """下载图片字节（http(s)/data: URI；SSRF/大小/魔数校验 + 每跳校验重定向）。"""
        self.last_error = ""
        # P2-7 SSRF/资源防线：scheme 白名单、大小上限、MIME 嗅探、重定向上限。
        # 注：NapCat 本地图片 url 是 127.0.0.1 loopback，因此故意放行 loopback。
        if image_url.startswith("data:"):
            if not image_url.lower().startswith("data:image/"):
                logger.error(f"Image data: URI not an image type: {self._url_for_log(image_url)}")
                return None
            size_cap = self.config.MAX_IMAGE_DOWNLOAD_BYTES
            b64_cap = int(size_cap * 1.4) + 1024
            b64_part = image_url.split(",", 1)[1] if "," in image_url else ""
            if not b64_part or len(b64_part) > b64_cap:
                logger.error(f"Image data: URI too large (> {size_cap} bytes): {self._url_for_log(image_url)}")
                return None
            try:
                image_bytes = base64.b64decode(b64_part, validate=True)
            except (binascii.Error, ValueError) as e:
                logger.error(f"Image data: URI invalid base64 ({type(e).__name__}): {self._url_for_log(image_url)}")
                return None
            if len(image_bytes) > size_cap:
                logger.error(f"Image data: URI decoded too large (> {size_cap} bytes): {self._url_for_log(image_url)}")
                return None
            if not _looks_like_image(image_bytes):
                logger.error(f"Image data: URI content is not an image: {self._url_for_log(image_url)}")
                return None
            return image_bytes
        ok, reason, target = await self._resolve_pinned_target(image_url)
        if not ok or target is None:
            logger.error(f"Image url rejected ({reason}): {self._url_for_log(image_url)}")
            return None
        size_cap = self.config.MAX_IMAGE_DOWNLOAD_BYTES
        from urllib.parse import urljoin
        current_url = image_url
        request_url, pin_headers, extensions = target
        redirects = 0
        for attempt in range(2):
            try:
                body = b""
                rejected = False
                while True:
                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                        "Referer": "https://q.qq.com/",
                        **pin_headers,
                    }
                    async with self.client.stream("GET", request_url, timeout=timeout,
                                                  follow_redirects=False,
                                                  headers=headers,
                                                  extensions=extensions) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location", "")
                            if not loc or redirects >= 3:
                                return None
                            nxt = urljoin(str(current_url), loc)
                            ok2, reason2, target2 = await self._resolve_pinned_target(nxt)
                            if not ok2 or target2 is None:
                                logger.error(f"Image redirect rejected ({reason2}): {self._url_for_log(nxt)}")
                                return None
                            current_url = nxt
                            request_url, pin_headers, extensions = target2
                            redirects += 1
                            continue
                        if resp.status_code != 200:
                            logger.error(f"Image fetch failed HTTP {resp.status_code} (attempt {attempt + 1}): {self._url_for_log(image_url)}")
                            break
                        cl = resp.headers.get("content-length")
                        if cl and cl.isdigit() and int(cl) > size_cap:
                            logger.error(f"Image content-length too large: {cl} bytes > {size_cap}")
                            rejected = True
                            break
                        async for chunk in resp.aiter_bytes():
                            body += chunk
                            if len(body) > size_cap:
                                rejected = True
                                body = b""
                                break
                        break
                if rejected:
                    logger.error(f"Image too large (> {size_cap} bytes), download aborted: {self._url_for_log(image_url)}")
                    return None
                if body and _looks_like_image(body):
                    return body
                if body:
                    logger.error(f"Downloaded content is not an image: {self._url_for_log(image_url)}")
            except Exception as e:
                logger.error(f"Image fetch error (attempt {attempt + 1}): {e}")
            if attempt == 0:
                await asyncio.sleep(2)
        return None


    async def _describe_image_bytes(self, image_bytes: bytes, model: str, api_url: str,
                                        api_key: str, timeout: float) -> Optional[str]:
        """把图片字节交给视觉模型，返回一句话描述（describe_image 与本地文件共用）。"""
        if not image_bytes:
            return None
        b64 = base64.b64encode(image_bytes).decode("ascii")

        payload = {
            "model": model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:{_mime_from_magic(image_bytes)};base64,{b64}"}},
                    {"type": "text", "text": "详细描述这张表情包图片（80-150字）：人物外观（发色/发型/服装/饰品）、动作与姿态、面部表情、画面氛围、可能的情绪含义，以及适合在什么聊天场景使用。自然流畅的一段话，不要分点，不要提'这是一张图片'之类的话。"},
                ],
            }],
            "temperature": 0.3,
            "max_tokens": 1200,
        }
        # 本机回环模型免密钥：空 key 时不发 Authorization（见 utils/llm_headers）
        headers = auth_headers(api_key)
        try:
            r = await self.client.post(api_url, headers=headers, json=payload, timeout=timeout)
            if r.status_code != 200:
                logger.error(f"Vision API HTTP {r.status_code}: {r.text[:200]}")
                return None
            data = r.json()
            if "choices" in data and len(data["choices"]) > 0:
                content = (data["choices"][0].get("message") or {}).get("content")
                content = (content or "").strip()
                return content or None
            logger.error(f"Vision API unexpected response: {str(data)[:200]}")
        except Exception as e:
            logger.error(f"Vision API error: {e}")
        return None

    async def describe_image_native(self, file_path: str) -> Optional[str]:
        """主聊天模型直接描述本地图片（multimodal image_url，base64 内联）。

        与外部视觉模型走同一描述规范（80-150 字详细描述）。
        """
        from pathlib import Path

        from src.services.multimodal import load_local_image_part

        part = load_local_image_part(Path(str(file_path or "").removeprefix("file://")))
        if not part:
            return None
        payload = {
            "model": self.config.DEEPSEEK_MODEL,
            "messages": [{
                "role": "user",
                "content": [
                    part,
                    {"type": "text", "text": _DESCRIBE_PROMPT},
                ],
            }],
            "temperature": 0.3,
            "max_tokens": int(getattr(self.config, "VISION_CHAT_MAX_TOKENS", 4000) or 4000),
        }
        try:
            client = self._client()
            if client is None:
                return None
            r = await client.post(self.config.DEEPSEEK_API_URL,
                                  headers=auth_headers(self.config.DEEPSEEK_API_KEY),
                                  json=payload,
                                  timeout=int(getattr(self.config, "VISION_TIMEOUT", 30) or 30))
            if r.status_code != 200:
                logger.warning("native describe HTTP %s", r.status_code)
                return None
            d = r.json()
            content = None
            try:
                content = (d.get("choices") or [{}])[0].get("message", {}).get("content")
            except Exception:  # noqa: BLE001
                content = None
            return str(content).strip() if content else None
        except Exception as e:  # noqa: BLE001 - 描述失败不阻断主流程
            logger.warning("native describe failed: %s", e)
            return None

    async def describe_image_file(self, file_path: str) -> Optional[str]:
        """描述本地图片文件（表情包/群消息图），失败返回 None。"""
        try:
            fp = str(file_path or "")
            if fp.startswith("file://"):
                fp = fp[len("file://"):]
            if not os.path.isabs(fp):
                # 相对路径：先试 CWD，再试 NapCat 默认图目录（实现差异兜底）
                for base in (os.getcwd(), "/storage/emulated/0/Android/data"):
                    candidate = os.path.join(base, fp.lstrip("/"))
                    if os.path.exists(candidate):
                        fp = candidate
                        break
            size = os.path.getsize(fp)
            cap = self.config.MAX_IMAGE_DOWNLOAD_BYTES
            if size <= 0 or size > cap:
                logger.error("Sticker file size out of range: %s (%s bytes)", file_path, size)
                return None
            with open(fp, "rb") as f:
                data = f.read(cap + 1)
            if len(data) > cap:
                logger.error("Sticker file exceeded size limit while reading: %s", file_path)
                return None
            if not _looks_like_image(data):
                logger.error("Sticker file is not an image: %s", file_path)
                return None
        except OSError as e:
            logger.error("Sticker file read error: %s err=%s", file_path, e)
            return None
        model = self.config.VISION_MODEL or "deepseek-flash"
        api_url = self.config.VISION_API_URL or self.config.DEEPSEEK_API_URL
        api_key = self.config.VISION_API_KEY or self.config.DEEPSEEK_API_KEY
        timeout = self.config.VISION_TIMEOUT or 30
        return await self._describe_image_bytes(data, model, api_url, api_key, timeout)
