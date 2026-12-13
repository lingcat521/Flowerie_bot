"""StickerManager：表情包目录扫描、Vision 索引、模型选择辅助、发送防刷屏。

核心机制：
- SHA-256(file bytes) 作为图片身份：hash 相同 → 复用缓存描述（重启不重复 Vision）；
  文件被替换（同名不同 hash）→ 重新 Vision
- Vision 失败：记录 failed 状态，不阻塞启动；超过 24h 允许自动重试，绝不每次消息重试
- 选择：聊天时把"可用表情包描述列表"（文字）交给模型，模型通过回复标记
  [STICKER:<filename>] 选择；只传描述，不传图片本体
"""
import asyncio
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Optional

from src.config import Settings
from src.core.conversation import skip_decoration, sticker_cues, terms
from src.repositories.sticker_repository import StickerRepository
from src.services.ai_client import AIClient
from src.services.multimodal import native_vision_active
from src.utils.expiring_map import ExpiringMap
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

# 图片扩展名白名单
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
# 模型回复中的表情包选择标记：[STICKER:filename]
_STICKER_PATTERN = re.compile(r"\[STICKER:([^\]]+?)\]")
_FAILED_RETRY_AFTER = 86400  # 失败状态超过 24h 允许重新 Vision


class StickerManager:
    def __init__(self, config: Settings, repository: StickerRepository, ai_client: AIClient):
        self.config = config
        self.repository = repository
        self.ai_client = ai_client
        self._scan_lock = asyncio.Lock()
        self._recent = ExpiringMap(ttl_seconds=1800)
        self._sending = set()
        # 每群表情包冷却（ExpiringMap 自治 TTL）
        self._cooldown = ExpiringMap(ttl_seconds=max(1, config.STICKER_COOLDOWN))

    # ---------- 扫描与索引 ----------
    def is_enabled(self) -> bool:
        return bool(self.config.STICKER_ENABLED and self.config.STICKER_DIR)

    async def scan_and_index(self) -> int:
        """扫描 STICKER_DIR：新图片 Vision 索引；hash 缓存复用；失败记录待重试。

        返回本次新索引的数量。任何单文件失败不影响整体。
        """
        if not self.is_enabled():
            return 0
        async with self._scan_lock:
            base = self.config.STICKER_DIR
            try:
                files = await asyncio.to_thread(self._inventory, base)
            except OSError as exc:
                logger.warning("无法扫描表情包目录 %s: %s", base, exc)
                return 0
            self.repository.sync_files(files)
            budget = int(getattr(self.config, "STICKER_INDEX_LIMIT", 0) or 0)
            workers = max(1, int(getattr(self.config, "STICKER_INDEX_WORKERS", 4) or 4))
            # One analysis per distinct content, even when several filenames use it.
            pending = {}
            for path, (_, digest) in files.items():
                if digest in pending:
                    continue
                existing = self.repository.get_by_hash(digest)
                if existing and (existing["status"] == "ok" or
                                 time.time() - existing["updated_at"] < _FAILED_RETRY_AFTER):
                    continue
                pending[digest] = path
                if budget > 0 and len(pending) == budget:
                    break
            indexed = 0
            work = list(pending.items())
            for i in range(0, len(work), workers):
                indexed += sum(await asyncio.gather(*(self._analyze(digest, path)
                                                      for digest, path in work[i:i + workers])))
            return indexed

    @staticmethod
    def _inventory(base: str) -> dict[str, tuple[str, str]]:
        files = {}
        root = Path(base).resolve()
        for name in sorted(os.listdir(base)):
            path = Path(base) / name
            if path.suffix.lower() not in _IMAGE_EXTS:
                continue
            try:
                if not path.is_file() or not path.resolve().is_relative_to(root):
                    continue
                with path.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
            except (OSError, RuntimeError):
                continue
            files[os.path.join(base, name)] = (name, digest)
        return files

    async def _analyze(self, digest: str, path: str) -> int:
        filename = os.path.basename(path)
        try:
            description = (await self.ai_client.describe_image_file(path) or "").strip()
        except Exception as exc:
            logger.warning("sticker_analysis_failed file=%s err=%s", filename, exc)
            description = ""
        if not description:
            self.repository.upsert(digest, filename, path, status="failed", error="vision_failed", scanned=True)
            return 0
        self.repository.upsert(digest, filename, path, description=description, scanned=True)
        return 1

    # ---------- 模型选择辅助 ----------
    def recommend(self, group_id, text, limit, *, automatic=False):
        """在有界目录里按语境和最近发送记录排序。同图不同文件名只留一份。"""
        if limit <= 0 or not self.is_enabled() or not self.can_send(group_id) or skip_decoration(text):
            return []
        tags = sticker_cues(text)
        tokens = terms(text)
        recent = self._recent.get(group_id, ())
        scored = []
        for row in self.repository.list_ok(limit=max(500, limit)):
            name = row["filename"]
            description = name + " " + (row.get("description") or "")[:240]
            matches = sum(tag in description for tag in tags)
            # 明确的情绪场景只选同类图。安慰场景拒绝带嘲笑或幸灾乐祸的图。
            if tags and not matches:
                continue
            if "安慰" in tags and any(t in description for t in ("嘲笑", "幸灾乐祸", "大笑", "讽刺")):
                continue
            shared = len(terms(description) & tokens)
            if automatic and not matches and not shared:
                continue
            digest = row.get("file_hash") or name
            penalty = (len(recent) - recent.index(digest)) if digest in recent else 0
            scored.append((matches * 4 + min(4, shared) - penalty * 3, digest, row))
        result, seen = [], set()
        for _, digest, row in sorted(scored, key=lambda item: item[0], reverse=True):
            if digest in seen or not self.extract_sticker(f"[STICKER:{row['filename']}]"):
                continue
            seen.add(digest)
            result.append(row)
            if len(result) >= limit:
                break
        return result

    def suggest_for_message(self, group_id, text, image_paths=None):
        if not getattr(self.config, "STICKER_MARKER_ENABLED", True):
            return ""
        candidates = self.recommend(group_id, text, max(1, self.config.STICKER_MAX_LIST))
        # 不能让候选目录把聊天记录挤出输入窗口。只传入能完整列出文件名的候选。
        budget = max(500, int(getattr(self.config, "MAX_AI_INPUT_CHARS", 8000))) // 4
        remaining = budget - 60
        selected = []
        native = image_paths is not None and native_vision_active(self.config)
        for row in candidates:
            cost = len(row["filename"]) + (12 if native else 4 + len(row["description"][:120]))
            if cost <= remaining:
                selected.append(row)
                remaining -= cost
        return self.build_sticker_context(image_paths, candidates=selected)

    async def deliver(self, sender, group_id, text, path):
        """同一群的在途图片互斥，收到成功回执后才进入冷却。"""
        if not self.can_send(group_id):
            return False
        self._sending.add(group_id)
        try:
            if not await sender.send_group_message_with_image(group_id, text, path):
                return False
            self.mark_sent(group_id)
            try:
                row = self.repository.get_by_path(path) or {}
                digest = row.get("file_hash") or os.path.basename(path)
                others = [item for item in self._recent.get(group_id, ()) if item != digest]
                self._recent.set(group_id, [digest, *others[:2]])
            except Exception:
                logger.debug("sticker_history_unavailable group=%s", group_id)
            return True
        finally:
            self._sending.discard(group_id)

    def build_sticker_context(self, image_paths: list[str | Path] | None = None, *, candidates=None) -> str:
        """提供候选表情包的文字上下文，原生识图时可单独收集本地图片。"""
        if not self.is_enabled():
            return ""
        stickers = (self.repository.list_ok(limit=max(1, self.config.STICKER_MAX_LIST))
                    if candidates is None else candidates)
        if not stickers:
            return ""
        lines = ["可用表情包（如语境合适，可在回复中附加 [STICKER:文件名] 选择，最多一张）："]
        if image_paths is not None and native_vision_active(self.config):
            root = Path(self.config.STICKER_DIR).resolve()
            max_imgs = max(1, int(getattr(self.config, "STICKER_NATIVE_MAX_IMAGES", 4) or 4))
            for s in stickers[:max_imgs]:
                path = Path(s["file_path"]).resolve()
                if path.is_relative_to(root) and path.suffix.lower() in _IMAGE_EXTS and path.is_file():
                    image_paths.append(path)
                    lines.append(f"[STICKER:{s['filename']}]")
        else:
            for s in stickers:
                lines.append(f"[{s['filename']}] {s['description'][:120]}")
        return chr(10).join(lines)

    # ---------- 回复解析与发送 ----------
    def extract_sticker(self, reply: str) -> Optional[str]:
        """从模型回复中提取 [STICKER:filename] 标记，返回文件路径；无则 None。"""
        if not self.is_enabled():
            return None
        m = _STICKER_PATTERN.search(reply)
        if not m:
            return None
        filename = m.group(1).strip()
        base = self.config.STICKER_DIR
        if os.path.basename(filename) != filename or Path(filename).suffix.lower() not in _IMAGE_EXTS:
            return None
        path = os.path.join(base, filename)
        try:
            if os.path.isfile(path) and Path(path).resolve().is_relative_to(Path(base).resolve()):
                return path
        except (OSError, RuntimeError, ValueError):
            pass
        return None

    def strip_sticker_marker(self, reply: str) -> str:
        return re.sub(r"\s+", " ", _STICKER_PATTERN.sub("", reply)).strip()

    def can_send(self, group_id: int) -> bool:
        """每群冷却检查（防刷屏）。"""
        return group_id not in self._sending and self._cooldown.get(group_id) is None

    def mark_sent(self, group_id: int) -> None:
        self._cooldown.set(group_id, 1.0)

    def close(self) -> None:
        self.repository.close()
