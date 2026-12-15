"""凭据引用（Credential Ref）存储 —— design.md §3 的实现。

契约要点：
- Secret **本体不落配置库**（config_store.db），库里只存引用与状态；明文由
  ``SecretBackend`` 负责（``KeyringSecretBackend`` / ``FileVaultBackend``）。
- 界面 / 日志 / 插件上下文 / 导出一律只看引用与状态（"已配置/到期/更换"），
  永远取不到明文；``resolve()`` 仅服务端内部调用。
- 本模块**自己开 sqlite 连接**（与 config_store/store.py 的连接相互独立），
  表 ``credential_refs`` 建在同一个 config_store.db 上。

⚠️ 平台限制（如实登记，见 design.md §3）：``FileVaultBackend`` **不是加密存储**，
信任模型与今天的 .env 等价（仅靠文件权限保护）。原因是 Python stdlib 没有
AES，且本项目不允许新增依赖（cryptography 等），所以在 Termux / 服务器等
keyring 不可用的环境里只能回落到它。``KeyringSecretBackend`` 在 ``keyring``
可导入时使用（桌面环境），不可导入时构造抛 ``BackendUnavailableError``。

状态机：``missing``（注册时未给值）→ ``configured``（有值）→
``expired``（check_expiry 标记）/ ``revoked``（revoke 撤销）。
"""
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Protocol

logger = logging.getLogger(__name__)

#: kind 合法取值（design.md §3）。
CREDENTIAL_KINDS = frozenset({
    "onebot_token",
    "oauth_refresh",
    "oauth_client",
    "api_key",
    "password",
})

#: status 合法取值（design.md §3）。
CREDENTIAL_STATUSES = frozenset({"configured", "expired", "missing", "revoked"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS credential_refs (
    ref_id      TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    backend     TEXT NOT NULL,
    status      TEXT NOT NULL,
    expires_at  REAL,
    created_at  REAL NOT NULL,
    rotated_at  REAL,
    metadata    TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_credential_refs_status ON credential_refs(status);
"""


class BackendUnavailableError(RuntimeError):
    """请求的 SecretBackend 在当前环境不可用（如 keyring 未安装）。"""


class SecretBackend(Protocol):
    """Secret 后端协议（design.md §3）：明文的实际存放处，按 ref_id 存取。"""

    @property
    def name(self) -> str:
        """后端名（登记进 credential_refs.backend，用于展示与诊断）。"""
        ...

    def get(self, ref_id: str) -> Optional[str]:
        """取回明文；ref_id 不存在时返回 None。"""
        ...

    def put(self, ref_id: str, value: str) -> None:
        """写入明文（覆盖已有值）。"""
        ...

    def delete(self, ref_id: str) -> None:
        """删除明文；ref_id 不存在时不应报错。"""
        ...


class KeyringSecretBackend:
    """走系统钥匙串的 SecretBackend（桌面环境；Termux/服务器一般不可用）。

    构造时 lazy import ``keyring``：不可导入即抛 ``BackendUnavailableError``，
    由 CredentialService 决定是否回落到 FileVaultBackend。
    """

    SERVICE_NAME = "flowerie-bot"

    def __init__(self) -> None:
        try:
            import keyring  # noqa: PLC0415 - 故意 lazy：不可导入时走回落逻辑
        except ImportError as exc:
            raise BackendUnavailableError("keyring 不可导入（桌面环境以外通常如此）") from exc
        self._keyring = keyring

    @property
    def name(self) -> str:
        return "keyring"

    def get(self, ref_id: str) -> Optional[str]:
        return self._keyring.get_password(self.SERVICE_NAME, ref_id)

    def put(self, ref_id: str, value: str) -> None:
        self._keyring.set_password(self.SERVICE_NAME, ref_id, value)

    def delete(self, ref_id: str) -> None:
        try:
            self._keyring.delete_password(self.SERVICE_NAME, ref_id)
        except Exception:  # noqa: BLE001 - 各后端对"不存在"抛的异常不一，删除是幂等语义
            pass


class FileVaultBackend:
    """明文 JSON 文件后端：``{ref_id: secret}`` 单文件，posix 下 0600 权限。

    ⚠️ **非加密存储**：信任模型与 .env 等价（仅文件权限保护），是平台限制下
    的回落方案——stdlib 无 AES 且项目不允许新增依赖（见 design.md §3）。

    权限说明：posix 下文件以 ``0o600`` 创建并维护（put 时校正一次）；Windows
    上 ``os.open`` 的模式位被忽略，只能做到"尽力而为"——文件继承父目录 ACL，
    生产环境应另设目录 ACL 或改用 keyring。
    """

    def __init__(self, vault_path: str) -> None:
        self._path = vault_path
        self._lock = threading.RLock()

    @property
    def name(self) -> str:
        return "file_vault"

    @property
    def vault_path(self) -> str:
        return self._path

    def get(self, ref_id: str) -> Optional[str]:
        with self._lock:
            return self._load().get(ref_id)

    def put(self, ref_id: str, value: str) -> None:
        with self._lock:
            data = self._load()
            data[ref_id] = value
            self._dump(data)

    def delete(self, ref_id: str) -> None:
        with self._lock:
            data = self._load()
            if ref_id not in data:
                return
            del data[ref_id]
            self._dump(data)

    # ---------- 内部 ----------
    def _load(self) -> Dict[str, str]:
        """读取整个 vault；文件不存在视为空。文件损坏时抛错（不静默丢秘密）。"""
        if not os.path.exists(self._path):
            return {}
        with open(self._path, encoding="utf-8") as fh:
            return json.load(fh)

    def _dump(self, data: Dict[str, str]) -> None:
        """原子写：同目录 tmp 文件 + os.replace，避免半写损坏。"""
        dirname = os.path.dirname(self._path) or "."
        os.makedirs(dirname, exist_ok=True)
        tmp_path = f"{self._path}.tmp"
        # O_CREAT 时就带 0o600，避免"先建可读文件再 chmod"的竞态窗口
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)  # 复用已存在 tmp 时校正权限
        os.replace(tmp_path, self._path)
        if os.name == "posix" and os.path.exists(self._path):
            os.chmod(self._path, 0o600)  # 老文件权限不对时顺手校正


def _default_backend(db_path: str) -> SecretBackend:
    """默认后端选择（design.md §3）：keyring 可用时用它，否则回落 FileVault。"""
    try:
        return KeyringSecretBackend()
    except BackendUnavailableError:
        vault_path = os.path.join(os.path.dirname(db_path) or ".", "vault.json")
        return FileVaultBackend(vault_path)


class CredentialService:
    """凭据引用服务：管 credential_refs 表 + 委派明文给 SecretBackend。

    本服务持有**独立的 sqlite 连接**（与 config_store/store.py 互不干扰），
    两边共用同一个 config_store.db 文件（WAL 模式下读写不互斥）。

    安全纪律：任何日志/返回值都只有 ref_id、label、kind、status 等元数据，
    绝不包含 secret 值；明文只能通过 ``resolve()``（仅服务端内部调用）取得。
    """

    def __init__(self, db_path: str, backend: Optional[SecretBackend] = None) -> None:
        dirname = os.path.dirname(db_path)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._pragma()
        self._backend: SecretBackend = backend or _default_backend(db_path)

    # ---------- 生命周期 ----------
    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def _pragma(self) -> None:
        # WAL：读写不互斥（与 store.py 的连接共存）；busy_timeout：并发写等待
        with self._lock:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
            except sqlite3.Error:
                pass  # 只读介质/权限不足时静默降级（不影响功能）

    @property
    def backend_name(self) -> str:
        return self._backend.name

    @property
    def backend(self) -> SecretBackend:
        """当前后端（只读引用；仅供诊断/测试，不得用于绕过 resolve 打日志）。"""
        return self._backend

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001 - 关闭失败无副作用
                pass

    # ---------- 写入 ----------
    def register(
        self,
        label: str,
        kind: str,
        value: Optional[str] = None,
        *,
        expires_at: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """注册一条凭据引用，返回 ref_id（"cref_" + 8 位 hex，全库唯一）。

        value 非空 → 存 backend 且 status="configured"；为空 → status="missing"
        （先占位、之后再 rotate / register 补值）。
        """
        if kind not in CREDENTIAL_KINDS:
            raise ValueError(f"kind 非法: {kind!r}，合法值: {sorted(CREDENTIAL_KINDS)}")
        if not label or not isinstance(label, str):
            raise ValueError("label 不能为空")
        if expires_at is not None and not isinstance(expires_at, (int, float)):
            raise ValueError("expires_at 必须是 unix 时间戳（数字）或 None")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata 必须是 dict 或 None")
        try:
            metadata_json = json.dumps(metadata, ensure_ascii=False) if metadata else "{}"
        except (TypeError, ValueError):
            raise ValueError("metadata 必须可 JSON 序列化") from None

        ref_id = f"cref_{secrets.token_hex(4)}"
        now = time.time()
        status = "configured" if value else "missing"
        with self._lock:
            try:
                # 先落库再写 vault；任一步失败都清理另一侧，避免留下孤立明文
                self._conn.execute(
                    "INSERT INTO credential_refs (ref_id, label, kind, backend, status, expires_at, created_at, metadata)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (ref_id, label, kind, self._backend.name, status,
                     float(expires_at) if expires_at is not None else None, now,
                     metadata_json),
                )
                if value:
                    self._backend.put(ref_id, value)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                if value:
                    try:
                        self._backend.delete(ref_id)
                    except Exception:  # noqa: BLE001 - 清理失败不掩盖原始错误
                        pass
                raise
        logger.info("credential registered: ref_id=%s label=%s kind=%s status=%s", ref_id, label, kind, status)
        return ref_id

    def rotate(self, ref_id: str, new_value: str) -> None:
        """轮换明文：写 backend，status → configured，rotated_at 更新。

        expires_at 清空（新值的新生命周期由调用方重新设置）；此前若已被标记
        expired，轮换后自动回到 configured。
        """
        if not new_value:
            raise ValueError("new_value 不能为空")
        with self._lock:
            row = self._require_row(ref_id)
            if row["status"] == "revoked":
                raise ValueError("已撤销的凭据不可轮换（revoked 为终态，需重新注册）")
            self._backend.put(ref_id, new_value)
            self._conn.execute(
                "UPDATE credential_refs SET status='configured', rotated_at=?, expires_at=NULL WHERE ref_id=?",
                (time.time(), ref_id),
            )
            self._conn.commit()
        logger.info("credential rotated: ref_id=%s kind=%s", ref_id, row["kind"])

    def revoke(self, ref_id: str) -> None:
        """撤销凭据：删 backend 明文，status → revoked（状态机终点之一）。"""
        with self._lock:
            row = self._require_row(ref_id)
            self._backend.delete(ref_id)
            self._conn.execute(
                "UPDATE credential_refs SET status='revoked' WHERE ref_id=?", (ref_id,))
            self._conn.commit()
        logger.info("credential revoked: ref_id=%s kind=%s", ref_id, row["kind"])

    def delete(self, ref_id: str) -> None:
        """彻底删除：backend 明文与表记录一起删（幂等，不存在不报错）。"""
        with self._lock:
            self._backend.delete(ref_id)
            self._conn.execute("DELETE FROM credential_refs WHERE ref_id=?", (ref_id,))
            self._conn.commit()
        logger.info("credential deleted: ref_id=%s", ref_id)

    # ---------- 读取 ----------
    def resolve(self, ref_id: str) -> Optional[str]:
        """取回明文（仅服务端内部调用）。

        仅 status="configured" 的 ref 返回值；missing / revoked / expired
        一律返回 None。返回值不得进入日志、界面、插件上下文或导出。
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM credential_refs WHERE ref_id=?", (ref_id,)).fetchone()
            if row is None:
                logger.warning("resolve missed: ref_id=%s (no such ref)", ref_id)
                return None
            if row["status"] != "configured":
                # 只记状态，绝不记值
                logger.warning("resolve refused: ref_id=%s status=%s", ref_id, row["status"])
                return None
            expires_at = row["expires_at"]
            if expires_at is not None and expires_at <= time.time():
                # 惰性过期：调用方无需先手动跑 check_expiry，过期明文绝不返回
                self._conn.execute(
                    "UPDATE credential_refs SET status='expired' WHERE ref_id=?", (ref_id,))
                self._conn.commit()
                logger.info("credential expired lazily: ref_id=%s label=%s", ref_id, row["label"])
                return None
            return self._backend.get(ref_id)

    def status(self, ref_id: str) -> Dict[str, Any]:
        """单条引用的状态视图：**不含 secret**（界面/导出安全）。"""
        with self._lock:
            row = self._require_row(ref_id)
            return self._row_to_dict(row)

    def list(self) -> List[Dict[str, Any]]:
        """全部引用的状态视图（按 created_at）：**不含 secret**。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM credential_refs ORDER BY created_at").fetchall()
            return [self._row_to_dict(r) for r in rows]

    def check_expiry(self) -> List[Dict[str, Any]]:
        """把已过期（expires_at <= 现在）且仍 configured 的 ref 标为 expired。

        返回本轮刚被标记为过期的引用列表（状态视图，**不含 secret**）。
        """
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM credential_refs"
                " WHERE expires_at IS NOT NULL AND expires_at <= ? AND status='configured'",
                (now,),
            ).fetchall()
            expired_ids = []
            for row in rows:
                self._conn.execute(
                    "UPDATE credential_refs SET status='expired' WHERE ref_id=?", (row["ref_id"],))
                logger.info("credential expired: ref_id=%s label=%s", row["ref_id"], row["label"])
                expired_ids.append(row["ref_id"])
            if rows:
                self._conn.commit()
            return [self._row_to_dict(self._require_row(ref_id)) for ref_id in expired_ids]

    # ---------- 内部 ----------
    def _require_row(self, ref_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM credential_refs WHERE ref_id=?", (ref_id,)).fetchone()
        if row is None:
            raise KeyError(f"未知 ref_id: {ref_id}")
        return row

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        """行 → 状态视图字典：只有元数据，永远不含 secret。"""
        try:
            metadata = json.loads(row["metadata"]) if row["metadata"] else {}
        except (ValueError, TypeError):
            metadata = {}
        return {
            "ref_id": row["ref_id"],
            "label": row["label"],
            "kind": row["kind"],
            "backend": row["backend"],
            "status": row["status"],
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
            "rotated_at": row["rotated_at"],
            "metadata": metadata,
        }
