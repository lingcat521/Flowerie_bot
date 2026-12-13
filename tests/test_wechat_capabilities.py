"""微信语音与朋友圈能力门控单测。

覆盖：
1. 未配置转写服务时返回 unsupported（不伪造文本）；
2. 转写成功/空结果/超限/异常四种结果；
3. 朋友圈探测：无网关 / 只有发布 / 都有；
4. 能力不足时 publish/read 明确拒绝且带原因；
5. 空内容与超长正文在本地拒绝。
"""

from __future__ import annotations

import pytest

from src.services.wechat_capabilities import (
    MOMENTS_OK,
    MOMENTS_UNSUPPORTED,
    VOICE_FAILED,
    VOICE_OK,
    VOICE_UNSUPPORTED,
    MomentsGateway,
    VoiceTranscriber,
)


@pytest.mark.asyncio
async def test_no_provider_reports_unsupported():
    result = await VoiceTranscriber().transcribe(b"audio")
    assert result.status == VOICE_UNSUPPORTED
    assert result.usable is False
    assert result.text == ""


@pytest.mark.asyncio
async def test_successful_transcription():
    async def provider(data, mime):
        return "  你好呀  "

    result = await VoiceTranscriber(provider, name="mock").transcribe(b"a")
    assert result.status == VOICE_OK and result.text == "你好呀"
    assert result.provider == "mock"


@pytest.mark.asyncio
async def test_empty_provider_output_is_failure():
    async def provider(data, mime):
        return "   "

    result = await VoiceTranscriber(provider).transcribe(b"a")
    assert result.status == VOICE_FAILED


@pytest.mark.asyncio
async def test_provider_exception_is_failure_not_crash():
    async def provider(data, mime):
        raise RuntimeError("boom")

    result = await VoiceTranscriber(provider).transcribe(b"a")
    assert result.status == VOICE_FAILED
    assert "boom" in result.reason


@pytest.mark.asyncio
async def test_oversized_audio_rejected():
    result = await VoiceTranscriber(lambda d, m: "x", max_bytes=10).transcribe(b"x" * 11)
    assert result.status == VOICE_FAILED


def test_moments_without_gateway_is_unsupported():
    gw = MomentsGateway(None)
    assert gw.probe() == MOMENTS_UNSUPPORTED
    assert gw.can_publish is False and gw.can_read is False


@pytest.mark.asyncio
async def test_moments_publish_requires_gateway():
    result = await MomentsGateway(None).publish("hello")
    assert result.ok is False and result.status == MOMENTS_UNSUPPORTED


@pytest.mark.asyncio
async def test_moments_publish_and_read_with_gateway():
    calls = []

    class GW:
        async def publish_moment(self, text, images):
            calls.append(("pub", text))

        async def list_moments(self, limit):
            calls.append(("read", limit))
            return [{"text": "x"}]

    gw = MomentsGateway(GW())
    assert gw.probe() == MOMENTS_OK
    assert (await gw.publish("hi")).ok
    items, result = await gw.read(5)
    assert result.ok and items == [{"text": "x"}]
    assert calls == [("pub", "hi"), ("read", 5)]


@pytest.mark.asyncio
async def test_moments_partial_gateway_reports_reason():
    class OnlyPublish:
        async def publish_moment(self, text, images):
            return None

    gw = MomentsGateway(OnlyPublish())
    assert gw.can_publish is True
    assert gw.can_read is False
    assert "部分支持" in gw.reason


@pytest.mark.asyncio
async def test_moments_rejects_empty_and_long():
    class GW:
        async def publish_moment(self, text, images):
            return None

    gw = MomentsGateway(GW())
    assert (await gw.publish("")).ok is False
    assert (await gw.publish("x" * 2001)).ok is False
