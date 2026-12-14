"""WeChat voice understanding and Moments capability gating.

Voice: transcription is an injected provider. When no provider is configured the
result says so (status "unsupported") instead of pretending the audio was read.
A failed transcription is reported as failed with the provider error, never
silently replaced by a placeholder.

Moments: a gateway either exposes the Moments endpoints or it does not. The
service probes once and then answers publish/read with an explicit capability
reason, so the UI can show why a button is absent rather than rendering a
placeholder page.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

VOICE_OK = "transcribed"
VOICE_UNSUPPORTED = "unsupported"
VOICE_FAILED = "failed"

MOMENTS_OK = "supported"
MOMENTS_PARTIAL = "partial"
MOMENTS_UNSUPPORTED = "unsupported"
MOMENTS_UNKNOWN = "unknown"


@dataclass(frozen=True)
class Transcription:
    """One voice message outcome. Text is present only when status is OK."""

    status: str
    text: str = ""
    reason: str = ""
    provider: str = ""

    @property
    def usable(self) -> bool:
        return self.status == VOICE_OK and bool(self.text.strip())


@dataclass(frozen=True)
class MomentsResult:
    ok: bool
    status: str
    reason: str = ""

    @property
    def supported(self) -> bool:
        return self.status == MOMENTS_OK


class VoiceTranscriber:
    """Wrap an optional transcription provider without ever faking a result."""

    def __init__(self, provider: Optional[Callable[[bytes, str], Awaitable[str]]] = None,
                 *, name: str = "", max_bytes: int = 10 * 1024 * 1024):
        self.provider = provider
        self.name = name or ("provider" if provider else "")
        self.max_bytes = int(max_bytes)

    @property
    def available(self) -> bool:
        return callable(self.provider)

    async def transcribe(self, audio: bytes, mime: str = "audio/silk") -> Transcription:
        if not self.available:
            return Transcription(VOICE_UNSUPPORTED, reason="未配置语音转写服务")
        if not audio:
            return Transcription(VOICE_FAILED, reason="空音频", provider=self.name)
        if len(audio) > self.max_bytes:
            return Transcription(VOICE_FAILED, reason="音频超过大小上限", provider=self.name)
        try:
            text = await self.provider(audio, mime)
        except Exception as exc:  # noqa: BLE001 - 供应商异常按失败回传
            return Transcription(VOICE_FAILED, reason="%s: %s" % (type(exc).__name__, exc),
                                 provider=self.name)
        cleaned = str(text or "").strip()
        if not cleaned:
            return Transcription(VOICE_FAILED, reason="转写结果为空", provider=self.name)
        return Transcription(VOICE_OK, text=cleaned, provider=self.name)


class MomentsGateway:
    """Capability-gated Moments access over an injected gateway.

    The gateway contract is intentionally tiny: publish(text, images) and
    list(limit). A gateway that does not implement one of them is reported as
    partially supported, not silently treated as fully capable.
    """

    def __init__(self, gateway=None, *, name: str = ""):
        self.gateway = gateway
        self.name = name or (type(gateway).__name__ if gateway is not None else "")
        self.status = MOMENTS_UNKNOWN
        self.reason = ""

    def probe(self) -> str:
        """Decide capability once. No network call: it only inspects the gateway."""
        if self.gateway is None:
            self.status, self.reason = MOMENTS_UNSUPPORTED, "当前网关未提供朋友圈接口"
            return self.status
        publish = callable(getattr(self.gateway, "publish_moment", None))
        read = callable(getattr(self.gateway, "list_moments", None))
        if publish and read:
            self.status, self.reason = MOMENTS_OK, ""
        elif publish or read:
            self.status = MOMENTS_PARTIAL
            self.reason = "部分支持：" + ("可发布" if publish else "") + ("可读取" if read else "")
        else:
            self.status, self.reason = MOMENTS_UNSUPPORTED, "网关未实现朋友圈方法"
        return self.status

    @property
    def can_publish(self) -> bool:
        supported = self.probe() in (MOMENTS_OK, MOMENTS_PARTIAL)
        return supported and callable(getattr(self.gateway, "publish_moment", None))

    @property
    def can_read(self) -> bool:
        supported = self.probe() in (MOMENTS_OK, MOMENTS_PARTIAL)
        return supported and callable(getattr(self.gateway, "list_moments", None))

    async def publish(self, text: str, images=()) -> MomentsResult:
        if not self.can_publish:
            return MomentsResult(False, MOMENTS_UNSUPPORTED, self.reason or "不可发布")
        body = str(text or "").strip()
        if not body and not images:
            return MomentsResult(False, MOMENTS_OK, "内容为空")
        if len(body) > 2000:
            return MomentsResult(False, MOMENTS_OK, "正文超过 2000 字")
        try:
            await self.gateway.publish_moment(body, list(images or ()))
        except Exception as exc:  # noqa: BLE001
            return MomentsResult(False, MOMENTS_OK, "%s: %s" % (type(exc).__name__, exc))
        return MomentsResult(True, MOMENTS_OK)

    async def read(self, limit: int = 20) -> tuple:
        if not self.can_read:
            return [], MomentsResult(False, MOMENTS_UNSUPPORTED, self.reason or "不可读取")
        try:
            count = int(limit)
        except (TypeError, ValueError):
            return [], MomentsResult(False, self.status, "limit 不是有效整数")
        if count < 1:
            return [], MomentsResult(False, self.status, "limit 必须大于 0")
        try:
            items = await self.gateway.list_moments(count)
        except Exception as exc:  # noqa: BLE001
            return [], MomentsResult(False, self.status, "%s: %s" % (type(exc).__name__, exc))
        return list(items or []), MomentsResult(True, self.status)
