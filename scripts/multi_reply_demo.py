#!/usr/bin/env python3

# ruff: noqa: E402, I001  —— 本脚本需要先注入仓库根目录到 sys.path 再导入项目模块，属有意为之
"""分句回复（SPLIT_REPLY_*）本地预演：不需要 QQ、不需要网络，验证一次回复拆成多条的全过程。

它用的是**真实模块**：parse_reply_content / plan_from_config / send_plan / ReplyDispatchMixin，
只把「发送」和「策略记录」换成会打印的假实现 —— 于是你能直接看到：

  1. 原始回复文本 → 按 SPLIT_REPLY_* 规则解析成几条（含长度/开关规则）
  2. 配置（开关 / 条数上限 / 分句阈值）如何影响 ReplyPlan
  3. 逐条发送的顺序与结果；超过上限的片段进入溢出缓存（真实运行时隔 4~6 秒补发）
  4. 拆出的多条作为同一轮逻辑发言如何进历史（连续回复只计一次，上下文合并记录）

旧的 MULTI_REPLY_* / STREAM_REPLY_* 已在 v2.18.0 删除；当前 AIClient.extract_multi_messages()
的多条 JSON 结构不再由 Core 展开，统一走本地分句规则。

用法（在仓库根目录）：
    python3 scripts/multi_reply_demo.py                       # 默认：开启分句 + 上限 3 条
    python3 scripts/multi_reply_demo.py --disabled            # 关闭分句：整条发送
    python3 scripts/multi_reply_demo.py --max-messages 2      # 上限 2 条，验证溢出补发
    python3 scripts/multi_reply_demo.py --lower 10            # 仅低于 10 字才尝试分句
    python3 scripts/multi_reply_demo.py --disable-at 20       # 高于 20 字整条发送
    python3 scripts/multi_reply_demo.py --fast                # 不真的等待（溢出立即发完）
    python3 scripts/multi_reply_demo.py --raw '纯文本回复'      # 自定义输入
"""
import argparse
import asyncio
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.core.reply_dispatch import ReplyDispatchMixin          # noqa: E402
from src.core.reply_plan import plan_from_config                 # noqa: E402
from src.services.reply_parser import parse_reply_content        # noqa: E402

DEFAULT_RAW = "你好呀 今天怎么样 感觉你今天有点不对劲喵"
OVERFLOW_MIN_DELAY = 4.0
OVERFLOW_MAX_DELAY = 6.0


class PrintSender:
    def __init__(self, fast: bool):
        self.fast = fast
        self.sent = []

    async def _send(self, kind, target_id, message):
        self.sent.append(message)
        print("    发送 → [%s %s] %s" % (kind, target_id, message))
        return True

    async def send_group_message(self, group_id, message):
        return await self._send("群", group_id, message)

    async def send_private_message(self, user_id, message):
        return await self._send("私聊", user_id, message)


class PrintPolicy:
    def __init__(self, limit: int):
        self.limit = limit
        self.count = 0
        self.context, self.recent = [], []

    def record_bot_reply(self, target):
        self.count += 1
        tail = "  ← 已达 MAX_CONSECUTIVE_REPLIES(%d)，下一条将进入冷却" % self.limit \
            if self.count >= self.limit else ""
        print("    记录连续回复 #%d%s" % (self.count, tail))

    def add_context(self, group_id, user_id, text, is_bot=False):
        self.context.append(text)
        print("    写入上下文: %s" % text)

    def add_recent_reply(self, group_id, text):
        self.recent.append(text)


class DemoHost(ReplyDispatchMixin):
    def __init__(self, config, sender, policy):
        self.config = config
        self.sender = sender
        self.policy_engine = policy

    async def _send_overflow(self, messages, *, group_id=None, user_id=None, record_key=None):
        """演示用溢出补发：真实运行隔 4~6 秒；--fast 注入 sleep(0) 立即完成。"""
        target = record_key if record_key is not None else (group_id if group_id else user_id)
        for msg in messages:
            if self.sender.fast:
                await asyncio.sleep(0)          # 注入 sleep=lambda _: asyncio.sleep(0)
            else:
                delay = random.uniform(OVERFLOW_MIN_DELAY, OVERFLOW_MAX_DELAY)
                print("    溢出等待 %.2fs → %s" % (delay, msg))
                await asyncio.sleep(delay)
            ok = (await self.sender.send_group_message(group_id, msg) if group_id
                  else await self.sender.send_private_message(user_id, msg))
            if ok:
                self.policy_engine.record_bot_reply(target)
                self.policy_engine.add_context(target, 0, msg, is_bot=True)
                self.policy_engine.add_recent_reply(target, msg)


class DemoConfig:
    def __init__(self, args):
        self.SPLIT_REPLY_ENABLED = not args.disabled
        self.SPLIT_REPLY_LOWER = args.lower
        self.SPLIT_REPLY_DISABLE_AT = args.disable_at
        self.SPLIT_REPLY_MAX_MESSAGES = args.max_messages
        self.MAX_REPLY_LENGTH = 40
        self.MAX_CONSECUTIVE_REPLIES = args.consecutive
        self.STICKER_MARKER_ENABLED = True


def main() -> int:
    ap = argparse.ArgumentParser(description="分句回复（SPLIT_REPLY_*）本地预演（不需要 QQ）")
    ap.add_argument("--raw", default=DEFAULT_RAW, help="模拟 AI 给出的原始回复文本")
    ap.add_argument("--disabled", action="store_true", help="关闭 SPLIT_REPLY_ENABLED（整条发送）")
    ap.add_argument("--max-messages", type=int, default=3, help="SPLIT_REPLY_MAX_MESSAGES")
    ap.add_argument("--lower", type=int, default=40, help="SPLIT_REPLY_LOWER（低于此长度才分句）")
    ap.add_argument("--disable-at", type=int, default=100,
                    help="SPLIT_REPLY_DISABLE_AT（高于此长度整条发送）")
    ap.add_argument("--consecutive", type=int, default=3, help="MAX_CONSECUTIVE_REPLIES")
    ap.add_argument("--fast", action="store_true", help="不真的等待（溢出补发也立即执行）")
    args = ap.parse_args()

    print("=" * 72)
    print("分句回复（SPLIT_REPLY_*）本地预演（真实解析/计划/分发模块 + 假发送器）")
    print("=" * 72)
    print("[1] 原始输出（模拟 AI）:")
    print("    %s" % args.raw)
    print("    长度: %d 字符" % len(args.raw))

    cfg = DemoConfig(args)
    reply, memory_update = parse_reply_content(args.raw, cfg)
    if reply is None:
        print("[2] 解析结果: 空回复（不发任何消息）")
    elif isinstance(reply, list):
        print("[2] 解析结果: SplitSegments，共 %d 条 → %s" % (len(reply), list(reply)))
    else:
        print("[2] 解析结果: 单条字符串 → %r" % reply)
    if memory_update:
        print("    附带记忆指令（已从回复中剥离）: %s" % memory_update)

    print("[3] 配置: SPLIT_REPLY_ENABLED=%s LOWER=%d DISABLE_AT=%d MAX_MESSAGES=%d "
          "MAX_CONSECUTIVE_REPLIES=%d 规则=低于 LOWER 且不超过 DISABLE_AT 才分句" % (
              cfg.SPLIT_REPLY_ENABLED, cfg.SPLIT_REPLY_LOWER, cfg.SPLIT_REPLY_DISABLE_AT,
              cfg.SPLIT_REPLY_MAX_MESSAGES, cfg.MAX_CONSECUTIVE_REPLIES))

    async def run():
        plan = plan_from_config(reply, cfg)
        total = len(reply) if isinstance(reply, list) else (1 if reply else 0)
        overflow = max(0, total - len(plan)) if isinstance(reply, list) else 0
        print("[4] 计划: 共 %d 条（上限 %d，解析共 %d 条，溢出待补发 %d 条）" % (
            len(plan), cfg.SPLIT_REPLY_MAX_MESSAGES, total, overflow))
        if not plan:
            print("    空计划 → 不发送")
            return
        delays = [plan.delay_before(i, random.Random(20260918)) for i in range(len(plan))]
        print("[5] 计划间隔（第 1 条不等）: %s" % (
            ", ".join("%.2fs" % d for d in delays) if any(delays) else "无间隔（分句计划立即连发）"))
        policy = PrintPolicy(cfg.MAX_CONSECUTIVE_REPLIES)
        sender = PrintSender(args.fast)
        host = DemoHost(cfg, sender, policy)
        print("[6] 逐条发送%s:" % ("（--fast：跳过等待）" if args.fast else ":"))
        ok = await host._send_reply(reply, group_id=10001)
        if overflow:
            await host._drain_overflow(timeout=1.0 if args.fast else 20.0)
        print("[7] 结果: 成功=%s 实际发出 %d 条（计划 %d + 溢出补发 %d）" % (
            ok, len(sender.sent), len(plan), overflow))
        print("    历史: 上下文 %d 条 / 最近回复 %d 条 / 连续回复计数 %d" % (
            len(policy.context), len(policy.recent), policy.count))

    asyncio.run(run())
    print()
    print("提示：这就是线上同一条链路（AI 文本 → parse_reply_content → ReplyPlan → send_plan → sender）。")
    print("      真实运行时 sender 换成 Sender，协议由适配层决定（OneBot / Milky 共用）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
