"""Start the panel on the LAN for visual review with the built-in browser.

Not part of the product: it boots WebUIServer with a throwaway data dir, seeds a
demo account plus a few business rows so the insight/media pages show real
content instead of empty states, prints the URL, and waits.

Usage: python3 tools/preview_panel.py [port]
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

WORK = os.path.join(ROOT, "data", "preview")
SCOPE = "qq:10001"  # 预览默认作用域（无绑定时页面用 qq:<account_id>）


def seed_business(scope: str = SCOPE) -> None:
    """Write the rows the insight/media pages read, under the preview scope."""
    from src.business.fan_profile import FanProfiles
    from src.business.media_share import MediaLibrary
    from src.business.qq_relations import Relations
    from src.business.reply_plan import Signal, TraceLog, plan
    from src.business.sticker_feedback import StickerFeedback
    from src.business.store import Store

    store = Store(os.path.join(WORK, "workflows.db"))
    try:
        relations = Relations(store)
        for user, text in (("20001", "今天好开心"), ("20002", "有点难过"),
                           ("20003", "太累了"), ("20001", "哈哈哈笑死")):
            relations.record(scope, user, "bot" if user == "20001" else "room", "reply", 1.0)
            relations.record_mood(scope, user, text)

        stickers = StickerFeedback(store)
        for name, outcome in (("猫猫.png", "replied"), ("狗头.png", "negative"),
                              ("鼓掌.png", "reacted")):
            stickers.record_send(scope, name)
            stickers.record_outcome(scope, name, outcome)

        traces = TraceLog(store)
        for text, mentioned in (("在吗", True), ("今天吃什么", False)):
            signal = Signal(text=text, mentioned=mentioned, direct=mentioned)
            traces.record("r:" + scope, scope, signal, plan(signal))

        fans = FanProfiles(store)
        for fan, kind, text in (("ig_fan_1", "dm", "今天的照片很好看"),
                                ("ig_fan_2", "comment", "想去这家餐厅")):
            fans.record(scope, fan, kind, text)

        library = MediaLibrary(store)
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        library.register(png, kind="image", origin_platform="qq", origin_account=scope,
                         origin_room="", name="示例图片.png")
        library.register(b"draft-memo", kind="file", origin_platform="feishu",
                         origin_account=scope, origin_room="", name="会议纪要.pdf",
                         private=True)
    finally:
        store.close()


def seed_account() -> str:
    """One QQ account so the platform pages have somewhere to land."""
    from src.identity.models import AccountRecord
    from src.repositories.account_repository import AccountRepository

    repo = AccountRepository(os.path.join(WORK, "config_store.db"))
    account_id = "acc_" + uuid.uuid4().hex[:8]
    from src.identity.models import PlatformRecord

    repo.upsert_platform(PlatformRecord(platform_id="qq", display_name="QQ", icon="qq",
                                       kind="onebot", built_in=True))
    repo.upsert(AccountRecord(
        account_id=account_id, platform_id="qq", display_name="示例QQ",
        status="active", created_at=time.time(), updated_at=time.time()))
    repo.close()
    return account_id


def main() -> None:
    shutil.rmtree(WORK, ignore_errors=True)
    os.makedirs(WORK, exist_ok=True)
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18090

    from src.config import Settings
    from src.repositories.settings_repository import SettingsRepository
    from src.services.config_service import ConfigService
    from src.services.web_ui import WebUIServer

    cfg = Settings(
        _env_file=None, BOT_QQ=10001, DEEPSEEK_API_KEY="preview-key",
        SETTINGS_DB_PATH=os.path.join(WORK, "settings.db"),
        WEB_UI_PORT=port, WEB_UI_HOST="0.0.0.0", WEB_UI_ALLOW_LAN=True,
        WEB_UI_PASSWORD="preview123", WEB_UI_USERNAME="admin",
        MEMORY_PATH=os.path.join(WORK, "memory.json"),
        AUDIT_LOG_PATH=os.path.join(WORK, "audit.log"),
        PROFILE_DB_PATH=os.path.join(WORK, "profiles.db"),
    )
    repo = SettingsRepository(cfg.SETTINGS_DB_PATH)
    svc = ConfigService(cfg, repo, env_path=os.path.join(WORK, ".env"))

    account_id = seed_account()
    seed_business("qq:" + account_id)

    wui = WebUIServer(cfg, svc, data_dir=WORK)
    # 预览模式专用：内置浏览器无法提交表单，这里放行只读浏览。
    # 仅存在于 tools/ 预览脚本，产品代码与测试都不受影响。
    wui._check_token = lambda request: True
    wui._business_store = __import__("src.business.store", fromlist=["Store"]).Store(
        os.path.join(WORK, "workflows.db"))
    async def serve():
        await wui.start()
        print("preview ready: http://0.0.0.0:%d/panel" % port, flush=True)
        print("login: admin / preview123", flush=True)
        print("account: %s" % account_id, flush=True)
        # 事件循环必须一直活着，否则 aiohttp 只监听不应答
        await asyncio.Event().wait()

    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
