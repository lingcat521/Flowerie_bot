"""X 账号绑定与生命周期编排（design.md §5 / 需求 §3，阶段三胶水层）。

把 wave 1 的 X 原子能力（``x_oauth``）串成面向身份模型（``src/identity``）的完整流程：
OAuth2 PKCE 换 token → ``GET /2/users/me`` → platform/account/connection/binding 落库。

**字段裁决（identity 表，[DOC] design.md §1 + [INFERENCE] 现有词汇表取最接近值）**：
- ``platform``：``platform_id="x"``、``kind="x"``（design.md §1 明列 "x" = 官方 API）、``built_in=True``。
- ``account``：``platform_id="x"``、``status="active"``（绑定成功即可用）。
- ``connection``：``transport="x_api"``、``protocol="x_api"``。``protocol="x_api"`` 有 [DOC]
  design.md §1 明确支持（"onebot11 | onebot12 | milky | x_api"）；``transport`` 的文档取值只有
  OneBot 四种（forward_ws/reverse_ws/http_webhook/http_poll），X 走官方 HTTPS 请求-应答+轮询，
  与其中任何一种都不同——按阶段三任务约定填 ``"x_api"``（[INFERENCE]：若硬要从四选一，
  语义最接近的是 ``http_poll``，但那会与 OneBot 轮询连接混淆；``x_api`` 明确标识非 OneBot 通道）。
- ``binding``：``role="both"``（同一通道既收提及事件又发出站动作）、
  ``self_identity={"platform": "x", "user_id": "<X 用户 ID 字符串>"}``（design.md §1 的 self
  身份契约；``user_id`` 保持字符串，不做 int 转换）。

**存储裁决（[DOC] design.md §2/§3）**：
- **实际授予的 scopes** → config_store **账号作用域**键 ``x.granted_scopes``（``inheritable=False``）。
  理由：scopes 是「该账号已批准的授权范围」，属于账号（X 用户）而非连接通道；design.md §2
  明确「应用授权按已批准范围取交集，不能靠配置继承扩大权限」，故不可继承。
  （``connection_params`` 留给连接级传输参数：url / token ref。）
- **access/refresh token 明文** → 只进 ``CredentialService``（vault 后端）；身份表与配置库
  一律只存 ``ref_id``（``connection_params`` 的 ``x_access_token_ref`` / ``x_refresh_token_ref``，
  design.md §2 明列「url/token ref 等」走连接参数）。
- 应用级 ``client_id`` / ``client_secret`` 的 ref 存 config_store 全局键（不继承）。

安全纪律：本模块任何日志/返回值只有 ref_id、状态、X 用户元数据，绝不出现 token 明文。
全部 I/O 构造注入；不做真网络（真账号链路 = BLOCKED BY EXTERNAL DEPENDENCY）。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from src.config_store.credentials import CredentialService
from src.config_store.schema import SCOPE_ACCOUNT, SCOPE_GLOBAL, ConfigKey
from src.config_store.store import ConfigStore
from src.identity.models import (
    AccountBinding,
    AccountRecord,
    ConnectionRecord,
    PlatformRecord,
    new_account_id,
    new_binding_id,
    new_connection_id,
)
from src.repositories.account_repository import AccountRepository
from src.services.x_oauth import TokenResult, XOAuth, account_id_of
from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: X 平台记录标识（design.md §1 内置软件名）。
X_PLATFORM_ID = "x"
X_PLATFORM_DISPLAY = "X"
X_PLATFORM_ICON = "𝕏"
#: 连接通道标识（见模块 docstring 的 transport/protocol 裁决）。
X_TRANSPORT = "x_api"
X_PROTOCOL = "x_api"
X_IMPL_HINT = "x-api-v2"

#: config_store 键：账号作用域的实际授予 scopes（空格分隔，与 X 的 scope 表示一致）。
GRANTED_SCOPES_KEY = "x.granted_scopes"
#: config_store 键：连接参数里的 token ref（值 = credential_refs.ref_id）。
PARAM_ACCESS_TOKEN_REF = "x_access_token_ref"
PARAM_REFRESH_TOKEN_REF = "x_refresh_token_ref"
#: config_store 全局键：应用级 client 凭据 ref。
GLOBAL_CLIENT_ID_REF = "x.client_id_ref"
GLOBAL_CLIENT_SECRET_REF = "x.client_secret_ref"

#: account.note 里登记失效原因的最大留档长度（防反复失效无限增长）。
_NOTE_LIMIT = 500


class ConfigGrantedScopes:
    """``XOAuth.ScopeStore`` 的 config_store 账号作用域实现（决策见模块 docstring）。

    构造时幂等注册 ``x.granted_scopes``（account 作用域、``inheritable=False``：
    应用授权不参与继承，design.md §2）。值以空格分隔字符串存储——与 X token
    响应里 ``scope`` 字段的表示一致，避免再发明序列化格式。
    """

    def __init__(self, config: ConfigStore):
        self._config = config
        config.register_keys((
            ConfigKey(
                key=GRANTED_SCOPES_KEY,
                scope_kind=SCOPE_ACCOUNT,
                value_type="str",
                default_value="",
                inheritable=False,
                description="X OAuth 实际授予的 scopes（空格分隔；不参与继承："
                           "应用授权按已批准范围取交集，不能靠配置继承扩大）",
            ),
        ))

    def get_scopes(self, account_id: str) -> list[str]:
        raw = self._config.get(SCOPE_ACCOUNT, account_id, GRANTED_SCOPES_KEY)
        if not isinstance(raw, str) or not raw.strip():
            return []
        return raw.split()

    def set_scopes(self, account_id: str, scopes: list[str]) -> None:
        self._config.set(SCOPE_ACCOUNT, account_id, GRANTED_SCOPES_KEY,
                         " ".join(scopes), actor="x_binding")


def find_x_binding(repo: AccountRepository, account_id: str) -> AccountBinding | None:
    """取该账号的 X 连接绑定（connection.protocol == "x_api"）；未绑定返回 None。[CODE]"""
    for binding in repo.list_bindings(account_id):
        conn = repo.get_connection(binding.connection_id)
        if conn is not None and conn.protocol == X_PROTOCOL:
            return binding
    return None


def find_x_connection(repo: AccountRepository, account_id: str) -> ConnectionRecord | None:
    """取该账号的 X 连接记录；未绑定返回 None。"""
    binding = find_x_binding(repo, account_id)
    if binding is None:
        return None
    return repo.get_connection(binding.connection_id)


def _split_token_ref(ref_id: str) -> tuple[str, str] | None:
    """拆 ``x:{account_id}:{access_token|refresh_token}`` 形式的 ref；不匹配返回 None。"""
    parts = ref_id.split(":")
    if len(parts) == 3 and parts[0] == "x" and parts[2] in ("access_token", "refresh_token"):
        return parts[1], parts[2]
    return None


def _token_param(role: str) -> str:
    return PARAM_ACCESS_TOKEN_REF if role == "access_token" else PARAM_REFRESH_TOKEN_REF


class VaultCredentialStore:
    """XOAuth 凭据协议（``resolve``/``store``）→ ``CredentialService``（vault）桥接器。

    XOAuth 按 ``x:{account_id}:access_token`` / ``x:{account_id}:refresh_token`` /
    ``x_client_id`` / ``x_client_secret`` 这些 ref 存取明文；本桥接器把 ref 映射到
    ``CredentialService`` 注册的 ``cref_*`` 引用：

    - 明文只经 ``register`` / ``rotate`` 进 vault 后端（design.md §3）；
    - 库表（credential_refs / connection_params / config_values）只存 ref_id；
    - token ref_id 落 **connection_params**（design.md §2「url/token ref 等」），
      client 凭据 ref_id 落 config_store 全局键。

    首次绑定时身份记录尚未落库，``bind_account`` 会先调 ``claim_connection`` 预登记
    account→connection 映射，使 ``store()`` 能把 ref 写进正确的连接参数。
    """

    def __init__(self, creds: CredentialService, config: ConfigStore,
                 repo: AccountRepository | None = None):
        self._creds = creds
        self._config = config
        self._repo = repo
        self._claims: dict[str, str] = {}
        config.register_keys((
            ConfigKey(key=GLOBAL_CLIENT_ID_REF, scope_kind=SCOPE_GLOBAL, value_type="str",
                      default_value="", inheritable=False,
                      description="X OAuth 应用 client_id 的凭据引用（仅存 ref_id，明文在凭据库）"),
            ConfigKey(key=GLOBAL_CLIENT_SECRET_REF, scope_kind=SCOPE_GLOBAL, value_type="str",
                      default_value="", inheritable=False,
                      description="X OAuth 应用 client_secret 的凭据引用（仅存 ref_id，明文在凭据库）"),
        ))

    def claim_connection(self, account_id: str, connection_id: str) -> None:
        """绑定流程在身份落库前预登记 account→connection（原子能力层此时还查不到绑定行）。"""
        self._claims[account_id] = connection_id

    # ---------------------------------------------------------- XOAuth 协议

    def resolve(self, ref_id: str) -> str | None:
        cref = self._resolve_cref(ref_id)
        if not cref:
            return None
        return self._creds.resolve(cref)

    def store(self, ref_id: str, value: str) -> None:
        cref = self._resolve_cref(ref_id)
        if cref:
            self._creds.rotate(cref, value)
            return
        label, kind, metadata = self._describe(ref_id)
        new_ref = self._creds.register(label, kind, value, metadata=metadata)
        self._write_cref(ref_id, new_ref)

    # ---------------------------------------------------------- 内部方法

    def _resolve_cref(self, ref_id: str) -> str | None:
        """把 XOAuth 的 ref 翻译成 credential_refs 表里的 cref_id；未注册返回 None。"""
        if ref_id == "x_client_id":
            return self._global_ref(GLOBAL_CLIENT_ID_REF)
        if ref_id == "x_client_secret":
            return self._global_ref(GLOBAL_CLIENT_SECRET_REF)
        token_ref = _split_token_ref(ref_id)
        if token_ref is not None:
            return self._connection_ref(token_ref[0], _token_param(token_ref[1]))
        return None

    def _global_ref(self, key: str) -> str | None:
        raw = self._config.get(SCOPE_GLOBAL, None, key)
        return raw if isinstance(raw, str) and raw else None

    def _connection_ref(self, account_id: str, param: str) -> str | None:
        connection_id = self._claims.get(account_id)
        if connection_id is None and self._repo is not None:
            connection = find_x_connection(self._repo, account_id)
            connection_id = connection.connection_id if connection is not None else None
        if connection_id is None:
            return None
        return self._config.get_connection_param(connection_id, param)

    def _write_cref(self, ref_id: str, cref: str) -> None:
        if ref_id == "x_client_id":
            self._config.set(SCOPE_GLOBAL, None, GLOBAL_CLIENT_ID_REF, cref, actor="x_binding")
            return
        if ref_id == "x_client_secret":
            self._config.set(SCOPE_GLOBAL, None, GLOBAL_CLIENT_SECRET_REF, cref, actor="x_binding")
            return
        token_ref = _split_token_ref(ref_id)
        if token_ref is None:
            raise ValueError(f"未知的 X 凭据 ref 形式: {ref_id}")
        account_id, role = token_ref
        connection_id = self._claims.get(account_id)
        if connection_id is None and self._repo is not None:
            connection = find_x_connection(self._repo, account_id)
            connection_id = connection.connection_id if connection is not None else None
        if connection_id is None:
            logger.warning("无法为 ref %s 落 ref_id：账号 %s 尚无 X 连接", ref_id, account_id)
            return
        self._config.set_connection_param(connection_id, _token_param(role), cref)

    @staticmethod
    def _describe(ref_id: str) -> tuple[str, str, dict[str, Any]]:
        """ref → (label, kind, metadata)。kind 取 design.md §3 词表里最接近的：
        refresh token = ``oauth_refresh``（精确）；access token 无对应 kind，同样取
        ``oauth_refresh`` 并在 metadata/label 里用 ``token_role`` 区分（[INFERENCE]）；
        client 凭据 = ``oauth_client``（精确）。
        """
        if ref_id == "x_client_id":
            return "X OAuth client_id", "oauth_client", {"platform": "x", "role": "client_id"}
        if ref_id == "x_client_secret":
            return "X OAuth client_secret", "oauth_client", {"platform": "x", "role": "client_secret"}
        token_ref = _split_token_ref(ref_id)
        if token_ref is None:
            raise ValueError(f"未知的 X 凭据 ref 形式: {ref_id}")
        account_id, role = token_ref
        if role == "access_token":
            return (f"X access token ({account_id})", "oauth_refresh",
                    {"platform": "x", "token_role": "access", "account_id": account_id})
        return (f"X refresh token ({account_id})", "oauth_refresh",
                {"platform": "x", "token_role": "refresh", "account_id": account_id})


@dataclass
class BindResult:
    """bind_account 的结果（成功/失败/授权失效都不抛异常，与 wave 1 的结果对象同风格）。"""

    ok: bool
    account_id: str | None = None
    connection_id: str | None = None
    binding_id: str | None = None
    user: dict[str, Any] | None = None
    scopes: list[str] = field(default_factory=list)
    error: str = ""
    revoked: bool = False  # 本次操作导致授权失效（有效→失效翻转），需人工重绑


class XBinding:
    """X 账号绑定 + 刷新串行 + 失效标记的编排器。

    依赖全部构造注入：``oauth``（wave 1 的 XOAuth，已装好 credential_service 与
    scope_store）、身份仓库 ``repo``，以及可选的 ``vault``——当 oauth 的凭据服务是
    :class:`VaultCredentialStore` 时传入，用于绑定流程在身份落库前预登记
    account→connection 映射（注入桩凭据的测试可留空）。

    用法（组合根装配 / 测试）：::

        oauth = XOAuth(client, vault, ConfigGrantedScopes(config))
        binding = XBinding(oauth, repo, vault=vault)
        result = await binding.bind_account(code=..., redirect_uri=..., code_verifier=...)
    """

    def __init__(self, oauth: XOAuth, repo: AccountRepository, *,
                 vault: VaultCredentialStore | None = None):
        self._oauth = oauth
        self._repo = repo
        self._vault = vault
        self._refresh_locks: dict[str, asyncio.Lock] = {}

    # --------------------------------------------------------------- 绑定

    async def bind_account(self, *, code: str, redirect_uri: str, code_verifier: str,
                           account_id: str | None = None,
                           display_name: str = "") -> BindResult:
        """完成一次 OAuth2 PKCE 绑定（需求 §3「以 GET /2/users/me 绑定账号」）。

        流程：换 token（``XOAuth.exchange_code``，token/scopes 由原子能力层落 vault
        与 scope_store）→ ``users_me`` → 身份模型 upsert（platform/account/connection/
        binding）。任意一步失败都**不创建身份记录**（返回失败结果）。

        - ``account_id`` 给定时为**重绑**（沿用已有 X 连接与绑定，token ref 被 rotate 覆盖，
          account 状态恢复 active）；
        - ``display_name`` 留空时用 ``users/me`` 的 username 兜底。
        """
        aid = account_id or new_account_id()
        existing_binding = find_x_binding(self._repo, aid)
        existing_conn = (self._repo.get_connection(existing_binding.connection_id)
                         if existing_binding is not None else None)
        connection_id = existing_conn.connection_id if existing_conn is not None else new_connection_id()
        if self._vault is not None:
            self._vault.claim_connection(aid, connection_id)

        was_authorized = self._oauth.is_authorized(aid)
        token = await self._oauth.exchange_code(aid, code, redirect_uri, code_verifier)
        if not token.ok:
            # 仅在本次失败真正把有效授权翻转为失效时 revoked=True（exchange 400 不代表失效）
            revoked = bool(token.revoked and was_authorized and not self._oauth.is_authorized(aid))
            logger.warning("账号 %s 绑定失败（换 token）: %s", aid, token.error)
            return BindResult(ok=False, account_id=aid, error=token.error, revoked=revoked)

        token_authorized = self._oauth.is_authorized(aid)
        me = await self._oauth.users_me(aid)
        if not me.ok or not me.user or not me.user.get("id"):
            if me.revoked:
                self._oauth.mark_invalid(aid)
            revoked = bool(me.revoked and token_authorized and not self._oauth.is_authorized(aid))
            logger.warning("账号 %s 绑定失败（users/me）: %s", aid, me.error)
            return BindResult(ok=False, account_id=aid, error=me.error or "users/me 未返回用户信息",
                              revoked=revoked)

        user_id = str(me.user["id"])
        username = str(me.user.get("username") or me.user.get("name") or "")
        now = time.time()
        self._repo.upsert_platform(PlatformRecord(
            platform_id=X_PLATFORM_ID, display_name=X_PLATFORM_DISPLAY, icon=X_PLATFORM_ICON,
            kind=X_PLATFORM_ID, built_in=True))
        self._repo.upsert(AccountRecord(
            account_id=aid, platform_id=X_PLATFORM_ID,
            display_name=display_name or username or aid, status="active",
            created_at=now, updated_at=now))
        self._repo.upsert_connection(ConnectionRecord(
            connection_id=connection_id, transport=X_TRANSPORT, protocol=X_PROTOCOL,
            impl_hint=X_IMPL_HINT, label=f"X API v2 ({username or aid})", status="online",
            created_at=existing_conn.created_at if existing_conn is not None else now,
            updated_at=now))
        binding_id = existing_binding.binding_id if existing_binding is not None else new_binding_id()
        self._repo.upsert_binding(AccountBinding(
            binding_id=binding_id, account_id=aid, connection_id=connection_id, role="both",
            self_identity={"platform": X_PLATFORM_ID, "user_id": user_id}))

        logger.info("X 账号绑定成功: account=%s connection=%s x_user=%s", aid, connection_id, user_id)
        return BindResult(ok=True, account_id=aid, connection_id=connection_id,
                          binding_id=binding_id, user=me.user, scopes=list(token.scopes))

    # --------------------------------------------------------------- 刷新

    async def refresh_serial(self, account: Any) -> TokenResult:
        """同一账号的刷新**串行**进行（需求 §3 原文）。

        按 ``account_id`` 取编排锁：并发调用排队，防并发双刷新拿到不同 refresh token
        互相作废（X 会旋转 refresh token）。``XOAuth.refresh`` 自身也按账号持锁（wave 1），
        本层再加一道是因为刷新**失效时要做身份状态收尾**（``invalidate``），收尾同样
        必须排队，否则两个并发失败刷新会各触发一次状态改写。刷新结果 401/失效 →
        自动调 :meth:`invalidate` 并原样返回结果（不自动重试、不抛崩）。
        """
        aid = account_id_of(account)
        lock = self._refresh_locks.setdefault(aid, asyncio.Lock())
        async with lock:
            result = await self._oauth.refresh(aid)
            if result.revoked:
                self.invalidate(aid, reason=f"刷新失败: {result.error}")
            return result

    # --------------------------------------------------------------- 失效

    def invalidate(self, account_id: str, reason: str = "") -> None:
        """授权失效标记（design.md §5「授权失效提示重连」；x_rate 同款语义）。

        字段裁决（[INFERENCE]：现有词汇表无 "unauthorized"，取语义最接近的）：
        - ``account.status`` → ``"disabled"``：账号状态只有 active|disabled|unclaimed，
          授权失效后该账号在重新绑定前不可用，功能上等同停用；**成因写进 ``note``**
          （时间戳 + reason），与「管理员主动停用」可区分、可审计。
        - ``connection.status`` → ``"degraded"``：连接词汇表里的 degraded =
          「通道在但能力下降」，正是授权失效；``disabled`` 留给管理员主动停用连接。
        - 同时 ``oauth.mark_invalid``（进程内 401 快速短路）；记 warning 日志。
        - **不删 vault 令牌**（``revoke`` 不可逆且重绑时 ``rotate`` 会覆盖旧值）。
        """
        self._oauth.mark_invalid(account_id)
        now = time.time()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        account = self._repo.get(account_id)
        if account is not None:
            entry = f"[{stamp}] X 授权失效: {reason}" if reason else f"[{stamp}] X 授权失效"
            note = (account.note + "\n" + entry) if account.note else entry
            if len(note) > _NOTE_LIMIT:
                note = note[-_NOTE_LIMIT:]
            self._repo.upsert(AccountRecord(
                account_id=account.account_id, platform_id=account.platform_id,
                display_name=account.display_name, account_type=account.account_type,
                status="disabled", note=note, created_at=account.created_at, updated_at=now))
        connection = find_x_connection(self._repo, account_id)
        if connection is not None:
            self._repo.upsert_connection(ConnectionRecord(
                connection_id=connection.connection_id, transport=connection.transport,
                protocol=connection.protocol, impl_hint=connection.impl_hint,
                label=connection.label, status="degraded",
                created_at=connection.created_at, updated_at=now))
        logger.warning("X 账号 %s 授权失效（reason=%s）：account→disabled，connection→degraded",
                       account_id, reason)
