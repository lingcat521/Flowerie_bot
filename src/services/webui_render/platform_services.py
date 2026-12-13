"""平台化工作区的服务装配（3.0 阶段四，纯新增模块）。

契约源：docs/3.0/design.md §9（组合根：AccountRepository / ConfigStore /
CredentialService 三库）与 §4（reverse_ws 多连接复用属阶段二，本阶段留缺口）。

本模块**不 import aiohttp**（架构 Gate P：services 层 aiohttp 使用基线锁定，
见 tests/test_architecture_gates.py）。它只做两件事：

1. 聚合 3.0 三库（账号库 / 配置库 / 凭据服务）为一个值对象，供平台工作区
   页面统一取数；构造参数与 main.py 组合根完全一致（同一个 config_store.db，
   WAL 多连接安全）。
2. 探测 MultiAccountWSServer 的存在与否，决定连接向导里反向 WS 选项是否可用
   （3.0.0.txt §2「传输和识别」+ design.md §4：服务端未启动时禁用并说明，
   不假装可用）。

对外契约：
- ``PlatformServices``：数据类 + ``open()`` 类方法（按与 main.py 相同的路径规则
  打开三库；模块级缓存避免每个请求重复建连接）。
- ``get_platform_services(request)``：handler 取数入口。优先读
  ``request.app["platform_services"]``（main 组合根 / 测试注入），未注入时回落
  到 ``request.app[WEBUI_SERVER_KEY].config`` 的 SETTINGS_DB_PATH 同目录规则。
  ``request.app["multi_account_ws_server"]``（可选，main 注入或测试注入）
  决定反向 WS 可用性。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from src.config_store.credentials import CredentialService
from src.config_store.store import ConfigStore
from src.repositories.account_repository import AccountRepository
from src.transport.webui_lifecycle import (
    APP_DEPLOY_ENGINE_KEY,
    BUSINESS_SERVICES_KEY,
    PLATFORM_SERVICES_KEY,
    WEBUI_SERVER_KEY,
)

from .platform_pages import account_page_url

# main.py 组合根的同一规则：与 settings.db 同目录的 config_store.db（[DOC] §9 第 1 条）
_STORE_DB_NAME = "config_store.db"

# 模块级缓存：同一 db 路径复用已打开的三库（sqlite 连接线程安全：RLock + WAL）
_open_cache: dict[str, "PlatformServices"] = {}


def store_db_path(settings_db_path: str) -> str:
    """按 main.py 组合根规则推导 config_store.db 路径。"""
    dirname = os.path.dirname(os.path.abspath(str(settings_db_path or "./data/settings.db")))
    return os.path.join(dirname, _STORE_DB_NAME)


def probe_reverse_ws_endpoint(server: Any) -> Optional[tuple[str, int]]:
    """探测 MultiAccountWSServer 是否在监听，返回 (host, port)；未启动返回 None。

    只读探测：``actual_port`` 为实际监听端口（port=0 自动分配后可读，未启动为
    None）。存在即认为反向 WS 可选；不存在则连接向导禁用该选项并说明
    （design.md §4：多连接复用属阶段二，本阶段不假装可用）。[CODE]
    """
    if server is None:
        return None
    port = getattr(server, "actual_port", None)
    if not isinstance(port, int) or port <= 0:
        return None
    host = str(getattr(server, "_host", "") or "127.0.0.1")
    return host, port


@dataclass
class PlatformServices:
    """平台工作区页面所需的全部数据源（三库 + 反向 WS 可用性）。"""

    account_repo: AccountRepository
    config_store: ConfigStore
    credential_service: CredentialService
    reverse_ws_server: Any = field(default=None, repr=False)

    @property
    def reverse_ws_endpoint(self) -> Optional[tuple[str, int]]:
        """反向 WS 接入点（host, port）；未注入 / 未启动为 None。"""
        return probe_reverse_ws_endpoint(self.reverse_ws_server)

    @classmethod
    def open(cls, settings_db_path: str, *, reverse_ws_server: Any = None) -> "PlatformServices":
        """按 main.py 组合根相同规则打开三库（同一路径只开一次）。"""
        db_path = store_db_path(settings_db_path)
        cached = _open_cache.get(db_path)
        if cached is not None:
            return cached
        services = cls(
            account_repo=AccountRepository(db_path),
            config_store=ConfigStore(db_path),
            credential_service=CredentialService(db_path),
            reverse_ws_server=reverse_ws_server,
        )
        _open_cache[db_path] = services
        return services


def get_platform_services(request: Any) -> PlatformServices:
    """handler 取数入口（约定 request.app 为 aiohttp Application 的字典式容器）。

    优先级：``app["platform_services"]``（组合根 / 测试注入，含反向 WS 句柄）
    > 由 ``app[WEBUI_SERVER_KEY].config`` 懒打开三库（生产默认路径，
    reverse_ws 不可用——main.py 尚未把 MultiAccountWSServer 注入 WebUI，
    属阶段二装配事项，如实禁用）。
    """
    injected = app_get(request, "platform_services")
    if isinstance(injected, PlatformServices):
        return injected
    server = app_get(request, "webui_server")
    settings_db_path = str(getattr(getattr(server, "config", None), "SETTINGS_DB_PATH", "./data/settings.db"))
    return PlatformServices.open(settings_db_path)


def get_reverse_ws_endpoint(request: Any) -> Optional[tuple[str, int]]:
    """从 app 容器读取反向 WS 接入点（注入的 server > PlatformServices 内置）。"""
    endpoint = app_get(request, "multi_account_ws_server")
    if endpoint is not None:
        return probe_reverse_ws_endpoint(endpoint)
    services = app_get(request, "platform_services")
    if isinstance(services, PlatformServices):
        return services.reverse_ws_endpoint
    return None


_APP_KEYS = {
    "webui_server": WEBUI_SERVER_KEY,
    "platform_services": PLATFORM_SERVICES_KEY,
    "business_services": BUSINESS_SERVICES_KEY,
    "app_deploy_engine": APP_DEPLOY_ENGINE_KEY,
}


def app_get(request: Any, key: str, default: Any = None) -> Any:
    """安全的 app 取值（兼容 aiohttp Application 与测试桩）。"""
    try:
        app_key = _APP_KEYS.get(key)
        if app_key is not None and app_key in request.app:
            return request.app[app_key]
        return request.app.get(key, default)
    except AttributeError:
        return default


# --- 取数聚合：全部从账号库真实记录推导，无数据则如实为空（不准假数据） ---

_CONN_STATUS_RANK = ("online", "degraded", "connecting", "disabled", "offline")


def account_connection_statuses(repo: AccountRepository, account_id: str) -> list[str]:
    """账号下所有绑定连接的真实状态列表（无绑定返回空列表）。"""
    statuses: list[str] = []
    for binding in repo.list_bindings(account_id):
        connection = repo.get_connection(binding.connection_id)
        if connection is not None:
            statuses.append(connection.status)
    return statuses


def account_status_map(repo: AccountRepository) -> dict[str, str]:
    """账号在线状态：绑定连接状态聚合；账号记录自身的 disabled/unclaimed 优先。

    聚合规则（design.md §1 连接状态机）：任一绑定连接 online → online；否则取
    degraded > connecting > offline；无任何绑定 → offline。账号若 disabled/unclaimed，
    连接状态不影响展示（语义首先是「禁用/待认领」）。
    """
    status_by_account: dict[str, str] = {}
    for account in repo.list():
        if account.status in ("disabled", "unclaimed"):
            status_by_account[account.account_id] = account.status
            continue
        statuses = account_connection_statuses(repo, account.account_id)
        for candidate in _CONN_STATUS_RANK:
            if candidate in statuses:
                status_by_account[account.account_id] = candidate
                break
        else:
            status_by_account[account.account_id] = "offline"
    return status_by_account


def collect_problems(repo: AccountRepository) -> list[dict]:
    """需要人工处理的问题：仅从账号库真实记录推导（待认领账号 / 掉线或降级连接 /
    在线但未上报身份的绑定）。无问题返回空列表——页面如实显示「暂无」。
    """
    problems: list[dict] = []
    for account in repo.list():
        workspace = account_page_url(account.platform_id, account.account_id, "diagnostics")
        if account.status == "unclaimed":
            problems.append({
                "severity": "warn",
                "text": f"{account.display_name}（{account.platform_id}）存在待认领数据，需人工补绑定",
                "url": workspace,
            })
        for binding in repo.list_bindings(account.account_id):
            connection = repo.get_connection(binding.connection_id)
            if connection is None:
                continue
            if connection.status in ("degraded",):
                problems.append({
                    "severity": "warn",
                    "text": f"{account.display_name} 的连接「{connection.label or connection.connection_id}」处于降级状态",
                    "url": workspace,
                })
            if connection.status == "online" and not binding.self_identity:
                problems.append({
                    "severity": "warn",
                    "text": f"{account.display_name} 的连接已上线但网关未上报账号身份，请补绑定",
                    "url": workspace,
                })
    return problems


def pending_event_counts(request: Any) -> dict[str, int]:
    """待处理事件计数：本阶段会话流尚未接入（[TODO]），仅读取注入的真实计数源。

    约定 ``request.app["platform_pending_events"]`` 为 account_id -> 计数的映射，
    由组合根在装配事件流后注入；未注入时返回空字典——页面如实显示「暂无待处理事件」。
    """
    injected = app_get(request, "platform_pending_events")
    if not isinstance(injected, dict):
        return {}
    return {str(k): int(v) for k, v in injected.items() if isinstance(v, (int, float))}


# --- B3-UI 账号会话页的业务服务（收件存储 + 发件出站 + 装配运行时） ---


@dataclass
class BusinessServices:
    """账号业务收件/发件服务（B3-UI 会话页取数入口；组合根注入，未注入为 None）。

    - ``repository``：B1 收件存储（``BusinessRepository``）——会话/消息/操作记录；
    - ``outbox``：B3 发件出站（``BusinessOutbox``）——文本回复出站 + 三态回执落库；
    - ``runtime_resolver``：``account_id -> AccountRuntime``（装配运行时；无装配或
      未上线返回 None——页面如实提示无法发送，不假装可用）。

    与 ``PlatformServices`` 同一注入风格：``app["business_services"]`` 优先，
    未注入时回落 ``webui_server`` 的组合根属性（main.py 装配设置）。
    """

    repository: Any = None
    outbox: Any = None
    runtime_resolver: Callable[[str], Optional[Any]] = field(default=lambda _aid: None, repr=False)
    #: 业务事实/决策/表情统计所在的工作库（洞察页读它；未注入为 None）。
    store: Any = None


def get_business_services(request: Any) -> Optional[BusinessServices]:
    """handler 取数入口：``app["business_services"]``（组合根 / 测试注入）>
    ``webui_server`` 属性回落（main.py 装配的 ``_business_repository`` 等）。

    两处都没有时返回 None——会话页渲染「业务收件流尚未装配」的诚实空态。
    """
    injected = app_get(request, "business_services")
    if isinstance(injected, BusinessServices):
        return injected
    server = app_get(request, "webui_server")
    repository = getattr(server, "_business_repository", None)
    outbox = getattr(server, "_business_outbox", None)
    store = getattr(server, "_business_store", None)
    if repository is None and outbox is None and store is None:
        return None
    resolver = getattr(server, "_business_runtime_resolver", None)
    return BusinessServices(
        repository=repository,
        outbox=outbox,
        runtime_resolver=resolver if callable(resolver) else (lambda _aid: None),
        store=store,
    )


__all__ = [
    "BusinessServices",
    "PlatformServices",
    "account_connection_statuses",
    "account_status_map",
    "collect_problems",
    "get_business_services",
    "get_platform_services",
    "get_reverse_ws_endpoint",
    "pending_event_counts",
    "probe_reverse_ws_endpoint",
    "store_db_path",
]
