"""X (Twitter) API v2 OAuth 2.0 客户端：Authorization Code + PKCE（design.md §5）。

承担职责：
- PKCE 材料：``code_verifier``（64 字节 urlsafe）/ ``code_challenge``（S256，base64url 无填充）；
- 授权 URL 拼装（``https://twitter.com/i/oauth2/authorize``）；
- 换 token、**每账号串行刷新**（每账号一把 ``asyncio.Lock``，避免并发刷新互相作废）、
  ``GET /2/users/me`` 绑定账号身份；
- 实际授予的 scopes 通过注入的 ``scope_store`` 持久化；refresh token 交注入的凭据库。

依赖全部**构造注入**：``client``（``httpx.AsyncClient``）、``credential_service``、``scope_store``。
凭据协议：``resolve(ref_id) -> str | None`` / ``store(ref_id, value) -> None``；
两个方法也允许是 ``async def``（本模块自动 await 协程结果），便于集成阶段接异步存储。
同步入口 ``authorization_url`` 遇到异步凭据服务会显式报错（不产生未 await 协程）；
异步凭据请使用 ``await authorization_url_async(...)``。
明文凭据只存在于凭据库，本模块只按 ref 引用，日志里绝不打印 token 原文。

失效处理：token 端点或 ``users_me`` 返回 401 → 标记该账号授权失效（``is_authorized`` 返回
False、结果对象带 ``revoked=True``），**不抛崩**；重绑由集成阶段人工触发——成功换 token
后失效标记自动清除，也可经 ``clear_invalid`` 手动清除（此前标记只增不减是已修缺口）。

未授权能力（design.md §5「可选 DM」）：DM 相关 scope（``dm.read`` / ``dm.write``）在本阶段
一律 ``UNSUPPORTED``，本模块不提供任何 DM 接口。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import secrets
from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

import httpx

from src.utils.logging_setup import get_logger

logger = get_logger(__name__)

#: OAuth 2.0 端点（X API v2 官方域名）。
AUTHORIZE_URL = "https://twitter.com/i/oauth2/authorize"
TOKEN_URL = "https://api.twitter.com/2/oauth2/token"
USERS_ME_URL = "https://api.twitter.com/2/users/me"

#: 凭据库中的默认 ref（client_id / client_secret 是应用级共享值）。
DEFAULT_CLIENT_ID_REF = "x_client_id"
DEFAULT_CLIENT_SECRET_REF = "x_client_secret"

#: 首发最小集（design.md §5：只读 + 人工发布所需）；实际授予以 scope_store 落库为准。
DEFAULT_SCOPES: tuple[str, ...] = ("offline.access", "users.read", "tweet.read", "like.read", "post.read")

#: refresh token 缺失/401 时统一标记的授权失效状态由本模块内存维护（进程级，重启后由
#: 凭据库/集成阶段重新判定）。


class CredentialService(Protocol):
    """凭据库协议：只按 ref 存取明文，调用方不应把明文写进日志或调用参数。"""

    def resolve(self, ref_id: str) -> str | None: ...

    def store(self, ref_id: str, value: str) -> None: ...


class ScopeStore(Protocol):
    """实际授予 scopes 的持久化协议（生产实现由集成阶段接 config_store）。"""

    def get_scopes(self, account_id: str) -> list[str]: ...

    def set_scopes(self, account_id: str, scopes: list[str]) -> None: ...


@dataclass(frozen=True)
class AuthorizationStart:
    """授权入口：授权 URL + 调用方需暂存的 PKCE code_verifier 与 state。"""

    url: str
    state: str
    code_verifier: str


@dataclass
class TokenResult:
    """换 token / 刷新的结果（成功/失败/失效都不抛异常）。"""

    ok: bool
    access_token: str | None = None
    refresh_token: str | None = None
    scopes: list[str] = field(default_factory=list)
    expires_in: int | None = None
    error: str = ""
    revoked: bool = False  # 401：授权已失效，需人工重绑


@dataclass
class UsersMeResult:
    """GET /2/users/me 的结果。"""

    ok: bool
    user: dict[str, Any] | None = None
    revoked: bool = False
    error: str = ""


def generate_code_verifier() -> str:
    """PKCE ``code_verifier``：64 字节 urlsafe 随机串（结果 86 个字符，落在 RFC 7636 的 43~128 区间）。"""
    return secrets.token_urlsafe(64)


def generate_code_challenge(verifier: str) -> str:
    """PKCE ``code_challenge``：S256 摘要做 base64url 编码并去掉 ``=`` 填充（RFC 7636 §4.2）。"""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def account_id_of(account: Any) -> str:
    """账号统一取 ``account_id``：接受字符串或带 ``account_id`` 属性的记录对象（src/identity/models.py）。"""
    if isinstance(account, str):
        return account
    account_id = getattr(account, "account_id", None)
    if not isinstance(account_id, str) or not account_id:
        raise ValueError(f"无法识别的账号对象: {type(account)!r}")
    return account_id


async def _coerce(value: Any) -> Any:
    """兼容同步与异步依赖方法：实现是 ``async def`` 时自动 await（集成阶段接异步存储）。"""
    if inspect.isawaitable(value):
        return await value
    return value


class XOAuth:
    """X OAuth 2.0 (Authorization Code + PKCE) 客户端。

    线程/任务模型：同一个账号的 token 刷新由一把 ``asyncio.Lock`` 串行——并发刷新会拿到
    不同的 refresh token 并互相作废（X 会旋转 refresh token）。不同账号互不阻塞。

    用法（集成阶段装配）：::

        oauth = XOAuth(client, credential_service, scope_store)
        start = await oauth.authorization_url(redirect_uri, scopes, state)
        # 浏览器跳 start.url；回调回来后：
        result = await oauth.exchange_code(account, code, redirect_uri, start.code_verifier)
        if result.ok:
            me = await oauth.users_me(account)
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        credential_service: CredentialService,
        scope_store: ScopeStore | None = None,
        *,
        client_id_ref: str = DEFAULT_CLIENT_ID_REF,
        client_secret_ref: str = DEFAULT_CLIENT_SECRET_REF,
        api_base: str = "https://api.twitter.com/2",
        authorize_url: str = AUTHORIZE_URL,
    ):
        self._client = client
        self._authorize_url = authorize_url
        self._token_url = api_base + "/oauth2/token"
        self._users_me_url = api_base + "/users/me"
        self._creds = credential_service
        self._scopes = scope_store
        self._client_id_ref = client_id_ref
        self._client_secret_ref = client_secret_ref
        self._locks: dict[str, asyncio.Lock] = {}
        self._invalid: set[str] = set()

    # ------------------------------------------------------------------ PKCE

    def _build_authorization_url(
        self,
        client_id: str,
        redirect_uri: str,
        scopes: Sequence[str],
        state: str,
        code_verifier: str | None = None,
    ) -> AuthorizationStart:
        verifier = code_verifier or generate_code_verifier()
        challenge = generate_code_challenge(verifier)
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        url = str(httpx.URL(self._authorize_url).copy_merge_params(params))
        return AuthorizationStart(url=url, state=state, code_verifier=verifier)

    def authorization_url(
        self,
        redirect_uri: str,
        scopes: Sequence[str],
        state: str,
        *,
        code_verifier: str | None = None,
        client_id_ref: str | None = None,
    ) -> AuthorizationStart:
        """拼装授权 URL（``response_type=code`` + PKCE ``code_challenge`` / ``S256``）。

        同步入口：仅支持同步 CredentialService；若 resolve 返回 awaitable 则关闭协程并
        抛出 TypeError，提示改用 ``await authorization_url_async(...)``，绝不把协程对象
        拼进 URL。每次调用内部生成一对 PKCE 材料；返回的 ``AuthorizationStart`` 里的
        ``code_verifier`` 必须由调用方在会话/缓存中暂存，换 token 时原样传回（state 同理）。
        """
        ref = client_id_ref or self._client_id_ref
        client_id = self._creds.resolve(ref)
        if inspect.isawaitable(client_id):
            close = getattr(client_id, "close", None)
            if callable(close):
                close()
            raise TypeError(
                "CredentialService.resolve 是异步的：请改用 await authorization_url_async(...)"
            )
        if not client_id:
            raise ValueError(f"凭据库缺少 client_id (ref={ref!r})")
        return self._build_authorization_url(client_id, redirect_uri, scopes, state, code_verifier)

    async def authorization_url_async(
        self,
        redirect_uri: str,
        scopes: Sequence[str],
        state: str,
        *,
        code_verifier: str | None = None,
        client_id_ref: str | None = None,
    ) -> AuthorizationStart:
        """``authorization_url`` 的异步版本：兼容 async CredentialService（_coerce）。"""
        ref = client_id_ref or self._client_id_ref
        client_id = await _coerce(self._creds.resolve(ref))
        if not client_id:
            raise ValueError(f"凭据库缺少 client_id (ref={ref!r})")
        return self._build_authorization_url(client_id, redirect_uri, scopes, state, code_verifier)

    # ------------------------------------------------------------- token 端点

    async def exchange_code(
        self,
        account: Any = None,
        code: str = "",
        redirect_uri: str = "",
        code_verifier: str = "",
        client_id_ref: str | None = None,
        client_secret_ref: str | None = None,
    ) -> TokenResult:
        """用授权码换 token（POST ``https://api.twitter.com/2/oauth2/token``）。

        ``account`` 可选：给了就把 access/refresh token 写回注入的凭据库、把**实际授予**的
        scopes 落 ``scope_store``（X 可能授予少于申请的 scope，以响应体 ``scope`` 字段为准）；
        不给则 token 只出现在返回值里，由调用方自行保管。confidential client 走 Basic 认证，
        无 secret（公开客户端）时退化成 form 里的 ``client_id``。
        """
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                "code_verifier": code_verifier}
        cid_ref = client_id_ref or self._client_id_ref
        csec_ref = client_secret_ref or self._client_secret_ref
        auth, result = await self._client_auth(cid_ref, csec_ref)
        if auth is None:
            client_id = await _coerce(self._creds.resolve(cid_ref))
            if client_id:
                form["client_id"] = client_id
        try:
            resp = await self._client.post(self._token_url, data=form, auth=auth)
        except httpx.HTTPError as exc:
            logger.warning("换 token 网络失败: %s", exc)
            return TokenResult(ok=False, error=f"网络错误: {exc}")
        return await self._handle_token_response(resp, account, action="exchange")

    async def refresh(self, account: Any) -> TokenResult:
        """刷新某账号的 access token（**同一账号串行**：并发调用排队，不会互相作废）。

        refresh token 从注入的凭据库按 ``x:{account_id}:refresh_token`` 取；X 会旋转 refresh
        token，成功时把新值写回。401/400（refresh token 已失效）→ ``revoked=True`` 并标记
        授权失效，等人工重绑，不抛崩、不自动重试。
        """
        aid = account_id_of(account)
        lock = self._locks.setdefault(aid, asyncio.Lock())
        async with lock:
            if aid in self._invalid:
                return TokenResult(ok=False, revoked=True, error="授权已失效，需重新绑定")
            refresh_token = await _coerce(self._creds.resolve(self._refresh_ref(aid)))
            if not refresh_token:
                self._invalid.add(aid)
                return TokenResult(ok=False, revoked=True, error="凭据库无 refresh token，需重新绑定")
            form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
            auth, _ = await self._client_auth(self._client_id_ref, self._client_secret_ref)
            if auth is None:
                client_id = await _coerce(self._creds.resolve(self._client_id_ref))
                if client_id:
                    form["client_id"] = client_id
            try:
                resp = await self._client.post(self._token_url, data=form, auth=auth)
            except httpx.HTTPError as exc:
                logger.warning("刷新 token 网络失败 (account=%s): %s", aid, exc)
                return TokenResult(ok=False, error=f"网络错误: {exc}")
            return await self._handle_token_response(resp, account, action="refresh")

    # ------------------------------------------------------------- users/me

    async def users_me(self, account: Any) -> UsersMeResult:
        """``GET /2/users/me``：绑定账号身份（user id / name / username）。

        401 → ``revoked=True`` 并标记授权失效；网络错误同样以结果返回，不抛崩。
        """
        aid = account_id_of(account)
        access_token = await _coerce(self._creds.resolve(self._access_ref(aid)))
        if not access_token:
            return UsersMeResult(ok=False, revoked=True, error="凭据库无 access token，需重新绑定")
        try:
            resp = await self._client.get(self._users_me_url, headers={"Authorization": f"Bearer {access_token}"})
        except httpx.HTTPError as exc:
            logger.warning("users_me 网络失败 (account=%s): %s", aid, exc)
            return UsersMeResult(ok=False, error=f"网络错误: {exc}")
        if resp.status_code == 401:
            self._invalid.add(aid)
            logger.info("账号 %s 授权失效（users_me 401），需重新绑定", aid)
            return UsersMeResult(ok=False, revoked=True, error="授权失效，需重新绑定")
        if resp.status_code >= 400:
            return UsersMeResult(ok=False, error=f"HTTP {resp.status_code}: {self._error_body(resp)}")
        return UsersMeResult(ok=True, user=resp.json().get("data"))

    # ------------------------------------------------------------- 状态查询

    def is_authorized(self, account: Any) -> bool:
        """该账号的授权在本进程内是否仍判定有效（401 后返回 False，直到重绑）。"""
        return account_id_of(account) not in self._invalid

    def mark_invalid(self, account: Any) -> None:
        """外部模块（mentions/posts 发现 401 时）也可以来标记。"""
        self._invalid.add(account_id_of(account))

    def clear_invalid(self, account_id: str) -> bool:
        """清除单个账号的进程内失效标记（人工重绑 / 成功换 token 后恢复 is_authorized）。

        返回是否**实际清除**：该账号本就没有失效标记时返回 False（无操作）。
        与 mark_invalid 对称的公开接口——3.0 阶段一缺口修复：此前标记集合只增不减，
        重绑后只能靠新实例（等价进程重启）恢复授权判定。

        并发安全：``set.add`` / ``set.remove`` 在 CPython 下是字节码级原子操作且
        本方法全程无 ``await``，asyncio 任务之间不会观察到半状态；同一账号的
        token 端点写操作另有 ``_locks[aid]`` 串行，无需在此再加锁。
        """
        return self._clear_invalid(account_id_of(account_id))

    # ------------------------------------------------------------- 内部方法

    def _clear_invalid(self, account_id: str) -> bool:
        """失效标记清除的内部实现（clear_invalid 与换 token 成功路径共用）。"""
        if account_id in self._invalid:
            self._invalid.remove(account_id)
            logger.info("账号 %s 的授权失效标记已清除", account_id)
            return True
        return False

    def _access_ref(self, account_id: str) -> str:
        return f"x:{account_id}:access_token"

    def _refresh_ref(self, account_id: str) -> str:
        return f"x:{account_id}:refresh_token"

    async def _client_auth(self, client_id_ref: str, client_secret_ref: str) -> tuple[httpx.Auth | None, None]:
        """confidential client → Basic 认证；无 secret 返回 None（公开客户端走 form client_id）。"""
        client_id = await _coerce(self._creds.resolve(client_id_ref))
        client_secret = await _coerce(self._creds.resolve(client_secret_ref))
        if client_id and client_secret:
            return httpx.BasicAuth(client_id, client_secret), None
        return None, None

    async def _handle_token_response(self, resp: httpx.Response, account: Any, *, action: str) -> TokenResult:
        aid = account_id_of(account) if account is not None else None
        if resp.status_code in (400, 401):
            error = f"HTTP {resp.status_code}: {self._error_body(resp)}"
            # exchange 的 400 是本次授权请求的 code/redirect_uri 错误，不代表已保存账号
            # 的 token 失效：只有 refresh 的 400/401 与 exchange 的 401 才标记授权失效。
            is_revoked = action == "refresh" or resp.status_code == 401
            if is_revoked and aid is not None:
                self._invalid.add(aid)
            return TokenResult(ok=False, revoked=is_revoked, error=error)
        if resp.status_code >= 400:
            return TokenResult(ok=False, error=f"HTTP {resp.status_code}: {self._error_body(resp)}")
        data = resp.json()
        access_token = data.get("access_token")
        if not access_token:
            return TokenResult(ok=False, error=f"token 响应缺少 access_token: {self._error_body(resp)}")
        scopes = str(data.get("scope", "")).split()
        refresh_token = data.get("refresh_token")
        if aid is not None:
            # 换 token 成功（含人工重绑）：自动清除同账号的失效标记，
            # 复用 clear_invalid 的同一逻辑（内部 _clear_invalid）。
            self._clear_invalid(aid)
            await _coerce(self._creds.store(self._access_ref(aid), access_token))
            if refresh_token:
                await _coerce(self._creds.store(self._refresh_ref(aid), refresh_token))
            if self._scopes is not None and scopes:
                await _coerce(self._scopes.set_scopes(aid, scopes))
            logger.info("账号 %s %s 成功，实际授予 scopes=%s", aid, action, scopes)
        return TokenResult(ok=True, access_token=access_token, refresh_token=refresh_token,
                           scopes=scopes, expires_in=data.get("expires_in"))

    @staticmethod
    def _error_body(resp: httpx.Response, limit: int = 200) -> str:
        """错误体摘要（截断，供日志与 UI 展示）。"""
        try:
            body = resp.text
        except Exception:  # pragma: no cover - 防御性：响应体不可读
            return "<unreadable>"
        return body[:limit].replace("\n", " ")
