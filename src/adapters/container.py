"""组合根（Composition Root）：Adapters 容器（Phase 4）。

依赖关系（明确标注，无隐藏路径）：

    Settings(config)
      └─ Sender(config)                  # 现有实现（HTTP/Token/超时/重试/熔断 全部不变）
           └─ make_adapters(BOT_QQ, sender)
                ├─ OneBotEventParser(bot_qq=BOT_QQ)   # 新：OneBot raw → InternalEvent
                └─ Adapters{parser, sender}           # 容器（组合根，供未来 Router 接入）

- sender 复用 main 已创建的共享实例（不重复构造、不复制 HTTP/Token 逻辑）
- parser 在组合根构造（生命周期与 sender 同步；Phase 5 接入 router 消费）
- 业务层（core/services/repositories）不 import 本模块（反向依赖测试保障）
"""
import inspect
from dataclasses import dataclass, field
from typing import Any, Optional

from src.adapters.capabilities import get_descriptor
from src.adapters.proto import EventParser, MessageSender


@dataclass
class Adapters:
    """已组装的消息边界（parser 供事件接入；sender 即现有出口）。"""

    parser: EventParser
    sender: MessageSender = field(repr=False)
    bot_qq: Optional[int] = None
    # 预留：未来 adapter 实现（QQ 官方/Telegram 等）在此注册
    transport: str = "onebot"
    # 能力描述符（Gate G/H）：由本组合根按协议装配，业务层按能力查询而非猜协议
    descriptor: Optional[Any] = None


def make_instance_registry(config: Any, *, parser: Any, instance_id: str = "primary",
                           sender: Any = None):
    """生产装配层（road.txt §三）：把当前配置装成 InstanceRegistry（当前 = 单实例）。

    约束（与任务书的非目标一致）：

    - `parser` 复用调用方已有的实例（默认与 `make_adapters` 同源）——MessageRouter 看到的
      InternalEvent 一字不变，本层不重复解析、不复制发送逻辑；
    - registry 由**组合根持有**，不是全局单例；生命周期由组合根显式 connect_all/disconnect_all；
    - 将来加第二个实例 = 再注册一个 AdapterInstance（各自的 parser/描述符/配置），
      Core 仍然只见 InternalEvent / MessageSender，不需要任何改动；
    - 可选 `sender` 注入共享 Sender：AdapterInstance.send() 在无独立 channel 时回退到
      `sender.call_api`/`sender.send_msg_raw`（不再永久「未接线发送出口」）。
    """
    from src.adapters.capabilities import get_descriptor
    from src.adapters.instance import AdapterInstance, InstanceRegistry

    protocol = str(getattr(config, "QQ_PROTOCOL", "onebot") or "onebot").lower()
    protocol = "milky" if protocol == "milky" else "onebot"
    registry = InstanceRegistry()
    registry.register(AdapterInstance(
        instance_id=str(instance_id),
        protocol=protocol,
        parser=parser,
        descriptor=get_descriptor("milky" if protocol == "milky" else "onebot11"),
        config=config,
        bot_qq=getattr(config, "BOT_QQ", None),
        # 发送出口仍是组合根共享的那个 Sender：本层不构造通道、不复制发送逻辑；
        # sender 注入后 instance.send() 无 channel 时回退到共享 Sender（不借用别的实例通道）
        channel=None,
        sender=sender,
    ))
    return registry


def _missing_sender_methods(sender: Any) -> list:
    """MessageSender 契约方法面逐一核对（Python 3.9 兼容；不用 runtime_checkable）。"""
    missing = []
    for name, _vv in inspect.getmembers(MessageSender):
        if name.startswith("_"):
            continue
        if not hasattr(sender, name):
            missing.append(name)
    return missing


def make_parser(protocol: str, bot_qq: Optional[int]) -> EventParser:
    """按协议构造解析器（组合根唯一入口）。

    `make_adapters` 与多实例装配（`src/adapters/instance.py`，Gate S）共用这里，
    避免"第二种装配方式"各写一份协议分支。
    """
    if str(protocol or "onebot").lower() == "milky":
        from src.adapters.milky_parser import MilkyEventParser

        return MilkyEventParser(bot_qq=bot_qq)
    from src.adapters.onebot_parser import OneBotEventParser

    return OneBotEventParser(bot_qq=bot_qq)


def make_adapters(bot_qq: Optional[int], sender: Any, protocol: str = "onebot") -> Adapters:
    """组装组合根：解析器 + 现有 Sender（不重复构造任何网络资源）。

    - sender 必须满足 MessageSender 契约（启动期校验，失败即 RuntimeError）
    - protocol=onebot → OneBotEventParser；protocol=milky → MilkyEventParser
    """
    missing = _missing_sender_methods(sender)
    if missing:
        raise RuntimeError(f"sender 不满足 MessageSender 契约（缺 {missing}）")
    transport = "milky" if str(protocol or "onebot").lower() == "milky" else "onebot"
    parser = make_parser(transport, bot_qq)
    # 能力描述符随解析器一起装配（Gate G/H）：上层用 capabilities.supports(...) 判断，不去猜协议
    descriptor = get_descriptor("milky" if transport == "milky" else "onebot11")
    return Adapters(parser=parser, sender=sender, bot_qq=bot_qq, transport=transport,
                    descriptor=descriptor)
