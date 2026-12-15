"""实现级能力台账（Implementation Registry）—— 需求 §2「通用 OneBot 接入与首批兼容对象」
与验收条件 2「清单中的每个扩展功能独立记录支持、部分支持、未知或不支持及证据」的清单机制落地。

## 为什么需要它

`capabilities.py` 的 `AdapterDescriptor` 是**按协议**登记的（onebot11/milky/onebot12），
回答的是「这个协议规范上有哪些能力」。验收条件 2 与 §2 的台账口径更细：**逐一登记
QQ、微信、IG、飞书的测试版本与能力**——即按**具体实现**（NapCat / onebots / Lagrange /
ComWeChat / Akasha-WeChat / reference-bridge …）记录「软件×账号类型×协议×实现/版本×传输
×入站文本×回执」。本模块补上这一层：

- `ImplementationProfile`：一个 OneBot 实现在一个软件目标上的登记条目（实现名、协议、
  传输、探测到的版本、逐能力覆盖、证据等级、证据备注、探测时间）。
- `ImplementationRegistry`：增删改查 + 把 `implementation_probe` 的只读探测结果落表
  （`record_probe`）+ 导出兼容台账行（`export_table`，列对齐 `docs/3.0/acceptance.md`
  的「兼容台账」模板：软件/账号类型/协议/实现·版本/传输模式/入站文本/回执/备注）。
- `known_descriptions()`：内置**文档级 [DOC]** 描述清单（上游 README/文档性质，本次无法
  核验上游版本行为）；`reference-bridge` 标注为本仓库参考实现 **[CODE]**。

## 证据纪律（design.md §0 的 FAKE PASS 禁令）

- 探测缺席一律 `unknown`：`record_probe` 收到 `evidence_level=unknown` 时**不覆盖**已有等级，
  只追加备注（「真机联调未做」）。
- **保守单调**：`verified` 只能被更新的 `verified` 覆盖——`partial`/`unknown` 探测结果
  不会把已登记的 `verified` 降级（有测试断言，见 `tests/test_implementation_registry.py`）。
- 探测派生的能力覆盖只写**有动作清单证据**的项（OB12 `get_supported_actions`）；
  OB11 没有动作清单接口，`supported_actions` 恒空 → 能力保持 `unknown`，不编造、
  也不把「清单里没有」当成 `unsupported`（unknown ≠ unsupported，见 capabilities.py Gate H）。
- `export_table` 的 BLOCKED 列：`evidence_level == unknown` 的行标
  `BLOCKED BY EXTERNAL DEPENDENCY` 且备注带「真机联调未做」——与 acceptance.md 的
  登记纪律一致（仅有上游文档/模拟端/回放数据的组合标明「待真机联调」）。

## 持久化

sqlite 为**独立库**（路径注入，默认 `data/impl_registry.db`），只 `CREATE TABLE IF NOT
EXISTS` 自己的表，绝不触碰既有库（`config_store.db` / `settings.db` 等）。进程内用
`threading.RLock` 保护读写（单进程线程安全；多进程协调属上层职责，此处不假装支持）。
"""
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Mapping, Optional, Tuple

from src.adapters.capabilities import Capability, CapState
from src.adapters.implementation_probe import EvidenceLevel, ImplementationReport

__all__ = [
    "ImplementationProfile",
    "ImplementationDescription",
    "ImplementationRegistry",
    "known_descriptions",
]

#: 默认独立库路径（仅常量；实际使用时由调用方注入路径，不隐写 data/）
DEFAULT_DB_PATH = os.path.join("data", "impl_registry.db")

#: 探测拿不到数据时的占位（与 implementation_probe 的 _UNKNOWN 同义）
_PROBE_UNKNOWN = "[UNKNOWN]"

#: 未真机探测行导出时的 BLOCKED 标记（design.md §0 / acceptance.md 登记纪律）
BLOCKED_MARKER = "BLOCKED BY EXTERNAL DEPENDENCY"

#: 未真机探测行导出时的备注
NOT_PROBED_NOTE = "真机联调未做"

#: 注册表接受的协议（与 design.md §1 ConnectionRecord.protocol 的 OneBot 族一致）
_PROTOCOLS = ("onebot11", "onebot12", "milky")

#: 证据等级保守序：verified(2) > partial(1) > unknown(0)。单调规则见模块 docstring。
_EVIDENCE_RANK: Dict[str, int] = {
    EvidenceLevel.VERIFIED: 2,
    EvidenceLevel.PARTIAL: 1,
    EvidenceLevel.UNKNOWN: 0,
}

#: OB12 `get_supported_actions` 的动作名 → 能力映射（只有动作清单里出现的才落覆盖）。
#: 不把「清单里没有」写成 unsupported：清单不可用（OB11 无此接口）与「不支持」
#: 是两件事（Gate H：unknown ≠ unsupported）。
_ACTION_CAPABILITY_MAP: Dict[str, Tuple[str, str, str]] = {
    "send_message": (Capability.MESSAGE_SEND, CapState.SUPPORTED,
                     "get_supported_actions 含 send_message [PROBE]"),
    "delete_message": (Capability.MESSAGE_RECALL, CapState.SUPPORTED,
                       "get_supported_actions 含 delete_message [PROBE]"),
    "upload_file": (Capability.FILE_SEND, CapState.PARTIAL,
                    "upload_file 只上传取 file_id，发送还需自行拼装段 [PROBE]"),
}

# acceptance.md 兼容台账模板的「软件」列显示名
_PLATFORM_DISPLAY: Dict[str, str] = {
    "qq": "QQ", "wechat": "微信", "instagram": "Instagram", "feishu": "飞书", "x": "X / Twitter",
}

#: CapState → 台账展示文案（验收条件 2：支持/部分支持/未知/不支持 独立记录）
_STATE_DISPLAY: Dict[str, str] = {
    CapState.SUPPORTED: "支持",
    CapState.PARTIAL: "部分支持",
    CapState.EMULATED: "模拟",
    CapState.UNSUPPORTED: "不支持",
    CapState.UNKNOWN: "未知",
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS implementation_profiles (
    impl_name TEXT PRIMARY KEY,
    platform_target TEXT NOT NULL,
    protocol TEXT NOT NULL,
    transports TEXT NOT NULL DEFAULT '[]',
    introspection_version TEXT,
    capability_overrides TEXT NOT NULL DEFAULT '{}',
    evidence_level TEXT NOT NULL DEFAULT 'unknown',
    evidence_notes TEXT NOT NULL DEFAULT '[]',
    probed_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_impl_profiles_platform ON implementation_profiles(platform_target);
CREATE INDEX IF NOT EXISTS idx_impl_profiles_protocol ON implementation_profiles(protocol);
"""


@dataclass(frozen=True)
class ImplementationProfile:
    """一个 OneBot 实现在一个软件目标上的登记条目（验收条件 2 的「实现/版本」列载体）。

    :param impl_name: 实现名（网关自报或管理员手填），如 "napcat" / "onebots" /
        "lagrange.onebot" / "com_wechat" / "akashawe_chat" / "reference-bridge"。
    :param platform_target: 软件目标（不透明字符串）：qq / wechat / instagram / feishu / …
    :param protocol: onebot11 | onebot12 | milky。
    :param transports: 传输模式元组（forward_ws / reverse_ws / http_webhook / http_poll …）。
    :param introspection_version: 探测到的 version 字符串；未探测过为 None（文档级）。
    :param capability_overrides: 逐能力覆盖（能力名 → CapState）。**未列出的能力一律按
        unknown 处理**（不自动降级，见 capabilities.py Gate H）。
    :param evidence_level: verified / partial / unknown——**只有探测才能给出
        verified/partial**；文档级条目恒为 unknown。
    :param evidence_notes: 证据备注（逐条，保留来源标注 [DOC]/[CODE]/[PROBE]/[UNKNOWN]）。
    :param probed_at: 最近一次探测时间戳；None = 文档级、从未探测。
    """

    impl_name: str
    platform_target: str
    protocol: str
    transports: Tuple[str, ...] = ()
    introspection_version: Optional[str] = None
    capability_overrides: Mapping[str, str] = field(default_factory=dict)
    evidence_level: str = EvidenceLevel.UNKNOWN
    evidence_notes: Tuple[str, ...] = ()
    probed_at: Optional[float] = None

    def __post_init__(self) -> None:
        if not str(self.impl_name).strip():
            raise ValueError("impl_name 不能为空")
        if not str(self.platform_target).strip():
            raise ValueError("platform_target 不能为空")
        if self.protocol not in _PROTOCOLS:
            raise ValueError("protocol 必须是 %s 之一，得到 %r" % ("/".join(_PROTOCOLS), self.protocol))
        if self.evidence_level not in _EVIDENCE_RANK:
            raise ValueError("evidence_level 必须是 %s 之一，得到 %r"
                             % ("/".join(_EVIDENCE_RANK), self.evidence_level))
        bad = {c: s for c, s in self.capability_overrides.items() if s not in CapState.VALID}
        if bad:
            raise ValueError("非法能力状态（Capability 使用字符串常量）: %s" % bad)
        if self.probed_at is not None and self.probed_at < 0:
            raise ValueError("probed_at 不能为负")

    def cap_state(self, capability: str) -> str:
        """单个能力的当前状态；未登记返回 unknown（不当 unsupported，Gate H）。"""
        return self.capability_overrides.get(capability, CapState.UNKNOWN)

    def to_row(self) -> Dict[str, Any]:
        """序列化（sqlite 落盘用）。"""
        return {
            "impl_name": self.impl_name,
            "platform_target": self.platform_target,
            "protocol": self.protocol,
            "transports": list(self.transports),
            "introspection_version": self.introspection_version,
            "capability_overrides": dict(self.capability_overrides),
            "evidence_level": self.evidence_level,
            "evidence_notes": list(self.evidence_notes),
            "probed_at": self.probed_at,
        }

    @staticmethod
    def from_row(row: Mapping[str, Any]) -> "ImplementationProfile":
        return ImplementationProfile(
            impl_name=str(row["impl_name"]),
            platform_target=str(row["platform_target"]),
            protocol=str(row["protocol"]),
            transports=tuple(json.loads(row["transports"] or "[]")),
            introspection_version=row["introspection_version"],
            capability_overrides=json.loads(row["capability_overrides"] or "{}"),
            evidence_level=str(row["evidence_level"]),
            evidence_notes=tuple(json.loads(row["evidence_notes"] or "[]")),
            probed_at=row["probed_at"],
        )


@dataclass(frozen=True)
class ImplementationDescription:
    """`known_descriptions()` 的条目：实现的一句话描述 + 证据性质 + 已知限制。"""

    impl_name: str
    summary: str
    evidence_tag: str
    source: str
    known_limits: Tuple[str, ...] = ()


# ---------------------------------------------------------------- 文档级描述清单
_DOC = "[DOC]"
_CODE = "[CODE]"

_KNOWN_DESCRIPTIONS: Tuple[ImplementationDescription, ...] = (
    # —— 需求 §2 表「QQ」行点名：NapCat、LLBot ——
    ImplementationDescription(
        "napcat", "QQ 的 OneBot 11 实现（NapCatQQ），本仓库 2.x 既有主链路的默认协议端",
        _DOC, "上游 NapCatQQ README/文档（github.com/NapNeko/NapCatQQ）",
        ("QQ 专属；version_info 用 impl_name/version 字段（非规范默认键），"
         "本次仅按上游文档登记，未核验上游版本行为")),
    ImplementationDescription(
        "lagrange.onebot", "QQ 的 Lagrange（SSOL 协议）OneBot 11 实现",
        _DOC, "上游 Lagrange.Core/Lagrange.OneBot README（github.com/LagrangeDev/Lagrange.Core）",
        ("QQ 专属、走 SSOL；上游版本行为未核验",)),
    ImplementationDescription(
        "llbot", "QQ 的 OneBot 11 实现之一，另提供 Milky 接入（§2 表点名）",
        _DOC, "上游 LLBot README/文档",
        ("QQ 专属；与 Lagrange.Milky 共同构成仓库 Milky 协议的互证来源（见 capabilities.py）",)),
    # —— 需求 §2 表「微信」「公众号/企微」「Instagram」「飞书」行点名的多平台适配框架 ——
    ImplementationDescription(
        "onebots", "多平台 OneBot 适配框架：微信 ClawBot/iLink、微信公众号、企业微信、"
        "Instagram Messaging、飞书等适配器（§2 多行点名）",
        _DOC, "上游 onebots 平台清单（github.com/lc-cn/onebots）与平台文档（onebots.pages.dev）",
        ("一个实现承载多个软件目标，注册时须分别按 platform_target 登记；"
         "version_info 用 impl_name/impl_version 字段；上游各适配器版本行为未核验",)),
    ImplementationDescription(
        "com_wechat", "ComWeChatBotClient：微信个人消息的 OneBot 12 实现",
        _DOC, "上游 README（github.com/JustUndertaker/ComWeChatBotClient）",
        ("上游 README 所列桌面微信版本为 3.7.0.30（§2 指定的旧实现样本）；"
         "新版客户端需另行实测",)),
    ImplementationDescription(
        "akashawe_chat", "Akasha-WeChat：微信个人消息的 OneBot 11 桥（与 WeFlow 客户端桥接）",
        _DOC, "上游 README（github.com/alingalingling/Akasha-WeChat 的 wechat-weflow-bridge-ob11）",
        ("桥接形态：依赖 WeFlow 微信客户端；上游版本行为未核验",)),
    ImplementationDescription(
        "weflow", "WeFlow 微信客户端（经 Akasha-WeChat 桥输出 OneBot 11）",
        _DOC, "上游 Akasha-WeChat 桥 README（同 akashawe_chat 来源）",
        ("单独不构成 OneBot 端，需配合 Akasha-WeChat 桥",)),
    ImplementationDescription(
        "onebot_woap", "微信公众号的独立 OneBot 实现（onebot-woap）",
        _DOC, "上游 README（github.com/crazywhalecc/onebot-woap）",
        ("上游自述处于早期阶段（§2 记录）；仅公众号场景",)),
    # —— 本仓库参考实现（纵向原型/通用接入验收用）——
    ImplementationDescription(
        "reference-bridge", "本仓库参考实现网关（tests/fixtures/reference_gateway/gateway.py），"
        "刻意不在任何上游实现名单里，用于验收「未知实现」的通用接入路径",
        _CODE, "本仓库 tests/fixtures/reference_gateway/gateway.py",
        ("仅 [FIXTURE] 级进程内回环验收，绝不是真机协议端；"
         "其字段形态/时序/quirks 与 NapCat/Lagrange 等真机无对应关系",)),
)


def known_descriptions() -> Dict[str, ImplementationDescription]:
    """内置文档级描述清单（impl_name → 描述）。

    覆盖需求 §2 与验收条件 2 点名的实现：NapCat、LLBot、Lagrange（QQ）；
    onebots（微信/IG/飞书多平台适配）；ComWeChat、Akasha-WeChat/WeFlow（微信）；
    onebot-woap（微信公众号）；reference-bridge（本仓库参考实现，[CODE]）。
    除 reference-bridge 外一律 **[DOC]**：来源是上游 README/文档性质，本次无法核验
    上游版本行为（真机核验属验收条件 1/2 的 BLOCKED 项）。
    """
    return {d.impl_name: d for d in _KNOWN_DESCRIPTIONS}


# ---------------------------------------------------------------- 注册表
def _report_view(report: Any) -> Mapping[str, Any]:
    """统一读取探测报告：ImplementationReport 对象 / 带 to_dict 的对象 / dict。"""
    if isinstance(report, ImplementationReport):
        return report.to_dict()
    if isinstance(report, Mapping):
        return report
    to_dict = getattr(report, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    raise TypeError("report 必须是 ImplementationReport、dict 或带 to_dict 的对象，得到 %r"
                    % type(report).__name__)


def _clean_probe_str(value: Any) -> Optional[str]:
    """探测字段的清洗：None/空/[UNKNOWN] → None；其余 strip 成字符串。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == _PROBE_UNKNOWN:
        return None
    return text


def _dedup(items: List[str]) -> Tuple[str, ...]:
    """保序去重（证据备注可能来自多次探测）。"""
    seen: set = set()
    out: List[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


class ImplementationRegistry:
    """实现级能力台账：增删改查 + 探测落表 + 兼容台账导出。

    :param db_path: sqlite 独立库路径；``None`` 为纯内存（测试与临时登记用）。
        传路径时只建自己的表（``implementation_profiles``），不触碰既有库。
    """

    def __init__(self, db_path: Optional[str] = None):
        self._lock = threading.RLock()
        self._memory: Dict[str, ImplementationProfile] = {}
        self._db_path = db_path
        self._conn: Optional[sqlite3.Connection] = None
        if db_path is not None:
            dirname = os.path.dirname(db_path)
            if dirname:
                os.makedirs(dirname, exist_ok=True)
            self._conn = sqlite3.connect(db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._init_schema()
            with self._lock:
                try:
                    self._conn.execute("PRAGMA journal_mode=WAL")
                    self._conn.execute("PRAGMA busy_timeout=5000")
                except sqlite3.Error:
                    pass
                self._load_all()

    # -- 生命周期 -----------------------------------------------------------
    def _init_schema(self) -> None:
        assert self._conn is not None
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def _load_all(self) -> None:
        assert self._conn is not None
        for row in self._conn.execute("SELECT * FROM implementation_profiles"):
            profile = ImplementationProfile.from_row(row)
            self._memory[profile.impl_name] = profile

    def close(self) -> None:
        """关闭 sqlite 连接（内存条目不丢失，重开同一库可恢复）。

        关闭后此实例只读：任何写操作（register/unregister/record_probe）抛
        RuntimeError，不会出现“内存返回成功但没落盘”的静默丢数据。
        """
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "ImplementationRegistry":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _ensure_writable(self) -> None:
        """已关闭的持久化注册表拒绝写入（纯内存模式 db_path=None 不受影响）。"""
        if self._db_path is not None and self._conn is None:
            raise RuntimeError("ImplementationRegistry 已关闭，不能写入")

    def _persist(self, profile: ImplementationProfile) -> None:
        self._ensure_writable()
        if self._conn is None:
            return
        row = profile.to_row()
        self._conn.execute(
            "INSERT OR REPLACE INTO implementation_profiles "
            "(impl_name, platform_target, protocol, transports, introspection_version, "
            " capability_overrides, evidence_level, evidence_notes, probed_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (row["impl_name"], row["platform_target"], row["protocol"],
             json.dumps(row["transports"]), row["introspection_version"],
             json.dumps(row["capability_overrides"]), row["evidence_level"],
             json.dumps(row["evidence_notes"]), row["probed_at"], time.time()))
        self._conn.commit()

    def _delete_row(self, impl_name: str) -> None:
        self._ensure_writable()
        if self._conn is None:
            return
        self._conn.execute("DELETE FROM implementation_profiles WHERE impl_name = ?", (impl_name,))
        self._conn.commit()

    # -- 增删改查 -----------------------------------------------------------
    def register(self, profile: ImplementationProfile) -> ImplementationProfile:
        """登记（upsert）一个实现条目。**注意**：本方法是管理员显式写入，全量替换；
        探测结果的保守合并请走 `record_probe`（unknown 永不升 verified、verified 不降级）。
        """
        with self._lock:
            self._ensure_writable()
            self._memory[profile.impl_name] = profile
            self._persist(profile)
            return profile

    def unregister(self, impl_name: str) -> bool:
        """移除一个实现条目；返回是否曾存在。"""
        with self._lock:
            self._ensure_writable()
            existed = self._memory.pop(impl_name, None) is not None
            if existed:
                self._delete_row(impl_name)
            return existed

    def get(self, impl_name: str) -> Optional[ImplementationProfile]:
        with self._lock:
            return self._memory.get(impl_name)

    def list_all(self) -> List[ImplementationProfile]:
        """全部条目（按 软件→实现名 排序，便于台账展示）。"""
        with self._lock:
            return sorted(self._memory.values(), key=lambda p: (p.platform_target, p.impl_name))

    def list_by_platform(self, platform_target: str) -> List[ImplementationProfile]:
        """按软件目标过滤（qq / wechat / instagram / feishu / …）。"""
        with self._lock:
            return [p for p in self.list_all() if p.platform_target == platform_target]

    def list_by_protocol(self, protocol: str) -> List[ImplementationProfile]:
        """按协议过滤（onebot11 / onebot12 / milky）。"""
        with self._lock:
            return [p for p in self.list_all() if p.protocol == protocol]

    # -- 探测落表 -----------------------------------------------------------
    def record_probe(self, impl_name: str, report: Any) -> ImplementationProfile:
        """把 `implementation_probe` 的只读探测结果落成 profile 字段。

        **保守单调规则**（FAKE PASS 禁令的落地，有测试断言）：

        1. 新探测 ``evidence_level=unknown``（超时/失败/无传输）→ **不覆盖**已有等级，
           只追加备注（含「真机联调未做」）；原本 unknown 保持 unknown。
        2. 已登记 ``verified`` 只能被更新的 ``verified`` 覆盖——`partial` 不足以降级。
        3. ``partial`` 可以把 unknown 升级为 partial（这是**探测到**的证据，不是文档升级）。

        能力覆盖只从 OB12 ``get_supported_actions`` 派生（OB11 无此接口，恒不落覆盖）；
        动作清单里** absent** 的能力保持原状（unknown ≠ unsupported）。探测自报的实现名
        与登记名不一致时只追加备注，不改登记名（impl_name 只能由管理员显式改）。

        :raises KeyError: 实现未登记（探测不猜实现名，见 implementation_probe）。
        """
        view = _report_view(report)
        with self._lock:
            self._ensure_writable()
            profile = self._memory.get(impl_name)
            if profile is None:
                raise KeyError("实现未登记，请先 register()：%r（当前已登记 %s）"
                               % (impl_name, sorted(self._memory)))
            new_level = str(view.get("evidence_level") or EvidenceLevel.UNKNOWN).strip()
            if new_level not in _EVIDENCE_RANK:
                new_level = EvidenceLevel.UNKNOWN
            current = profile.evidence_level
            notes = list(profile.evidence_notes)

            if new_level == EvidenceLevel.UNKNOWN:
                # 探测缺席：一律不改变证据等级（unknown 永不升 verified，verified 不降级）
                next_level = current
                notes.append("探测未取得数据（evidence=unknown），证据级别保持 %s；%s"
                             % (current, NOT_PROBED_NOTE))
            elif current == EvidenceLevel.VERIFIED and new_level != EvidenceLevel.VERIFIED:
                # 保守单调：verified 只能被更新的 verified 覆盖
                next_level = EvidenceLevel.VERIFIED
                notes.append("新探测证据 %s 弱于已登记 verified，按保守单调不降级" % new_level)
            else:
                next_level = new_level

            # 版本与能力：只有探测到才写（[UNKNOWN] 视为没拿到）
            version = _clean_probe_str(view.get("impl_version")) or profile.introspection_version
            actions = view.get("supported_actions") or []
            action_set = {str(a) for a in actions} if isinstance(actions, (list, tuple)) else set()
            overrides = dict(profile.capability_overrides)
            probed_caps: List[str] = []
            for action, (capability, state, note) in _ACTION_CAPABILITY_MAP.items():
                if action in action_set:
                    overrides[capability] = state
                    probed_caps.append(note)

            # 探测自报实现名不一致：只登记备注，不改名
            reported_name = _clean_probe_str(view.get("impl_name"))
            if reported_name is not None and reported_name != impl_name:
                notes.append("探测自报实现名 %r 与登记名 %r 不一致，保留登记名 [UNKNOWN]"
                             % (reported_name, impl_name))

            if probed_caps:
                notes.extend(probed_caps)
            probed_at = view.get("probed_at") or time.time()
            if not isinstance(probed_at, (int, float)) or probed_at < 0:
                probed_at = time.time()

            updated = replace(
                profile,
                introspection_version=version,
                capability_overrides=overrides,
                evidence_level=next_level,
                evidence_notes=_dedup(notes),
                probed_at=float(probed_at),
            )
            self._memory[impl_name] = updated
            self._persist(updated)
            return updated

    # -- 兼容台账导出 -----------------------------------------------------------
    def export_table(self) -> List[Dict[str, str]]:
        """导出兼容台账行（给 acceptance.md 的「兼容台账」表格填充与 WebUI 展示用）。

        列对齐模板（``软件 | 账号类型 | 协议 | 实现/版本 | 传输模式 | 入站文本 | 回执 | 备注``），
        另附结构化列：``platform``（软件 key）、``impl``、``impl_version``、
        ``evidence_level``、``blocked``。

        BLOCKED 标记列：``evidence_level == unknown``（未真机探测）的行 ``blocked``
        标 `BLOCKED BY EXTERNAL DEPENDENCY`，备注带「真机联调未做」——
        「仅有上游文档、模拟端或回放数据的组合标明待真机联调」（验收条件 2）。
        """
        rows: List[Dict[str, str]] = []
        with self._lock:
            for profile in self.list_all():
                note = "；".join(profile.evidence_notes)
                blocked = ""
                if profile.evidence_level == EvidenceLevel.UNKNOWN:
                    blocked = BLOCKED_MARKER
                    note = (note + "；" if note else "") + NOT_PROBED_NOTE
                rows.append({
                    "software": _PLATFORM_DISPLAY.get(profile.platform_target, profile.platform_target),
                    "platform": profile.platform_target,
                    "account_type": "",
                    "protocol": profile.protocol,
                    "impl": profile.impl_name,
                    "impl_version": profile.introspection_version or "",
                    "transports": "/".join(profile.transports) or "待定",
                    "inbound_text": _STATE_DISPLAY.get(profile.cap_state(Capability.MESSAGE_RECEIVE), "未知"),
                    "receipt": _STATE_DISPLAY.get(profile.cap_state(Capability.MESSAGE_SEND), "未知"),
                    "evidence_level": profile.evidence_level,
                    "blocked": blocked,
                    "note": note,
                })
        return rows
