"""EnvFileStore：`.env` 文件的可靠增量更新（Web UI 配置持久化核心）。

设计目标（对应任务要求）：
1. 保留原有变量 —— 只替换 KEY 所在行，其余行原样保留
2. 保留注释 —— 行内注释（`KEY=value  # 说明`）替换后重新接回新值后面
3. 尽量保持原有格式 —— 未触及的行逐字节保留（含空行/缩进/注释/行尾格式）
4. 正确处理特殊字符 —— dotenv 兼容编码：空格 / `#` / `=` / 引号 / 中文 /
   换行（`\n` 转义）/ 空字符串，都按 python-dotenv 规则编解码
5. 原子写入 —— 同目录临时文件 → flush + fsync → os.replace，绝不留半个 .env
6. 并发提交 —— 线程锁串行化，多个请求同时保存不会互相覆盖

编码约定（与 pydantic-settings / python-dotenv 一致）：
- 无特殊字符的值直接写 `KEY=value`
- 含特殊字符（空格/#/=/引号/中文/换行等）用双引号包裹并转义
- 多行值写为 `KEY="line1\nline2"`（dotenv 解析器会还原为真实换行）
- 列表/复杂类型（如 POKE_REPLIES）由调用方序列化为 JSON 数组字符串
"""
import io
import os
import re
import tempfile
import threading
from typing import Dict, List

from dotenv import dotenv_values
from dotenv.parser import parse_stream

# 行格式：可选缩进 + 可选 export + KEY = value
_BLANK_LINES = re.compile(r"(?:[^\S\r\n]*(?:\r\n|\r|\n))*")
_KEY_PREFIX = re.compile(r"[^\S\r\n]*(?:export[^\S\r\n]+)?(?:'[^']+'|[^=#\s]+)[^\S\r\n]*")
_QUOTED_VALUE = re.compile(r"""\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')""", re.DOTALL)
_WRITE_LOCK = threading.RLock()
# 无特殊字符、可安全不加引号直接写的值
_SAFE_UNQUOTED_RE = re.compile(r"^[A-Za-z0-9_./:@%+,\-]*$")


class EnvFileStore:
    def __init__(self, path: str = ".env"):
        self._path = path

    # ---------- 读取 ----------
    def read_values(self) -> Dict[str, str]:
        """解析当前 .env 的全部键值（dotenv 语义，不做 ${VAR} 插值）。文件不存在返回空。"""
        if not os.path.exists(self._path):
            return {}
        return dict(dotenv_values(self._path, encoding="utf-8-sig", interpolate=False))

    # ---------- 删除（注销账号用：只移除指定 key 的行，其他行与注释保留） ----------
    def delete(self, keys: List[str]) -> None:
        """从 .env 中移除指定键（整行删除，含其行内注释）；其余行逐字节保留。

        用于注销管理员账号：只清除 WEB_UI_USERNAME / WEB_UI_PASSWORD，
        不影响 DEEPSEEK_API_KEY 等其他环境配置。
        """
        if keys:
            self._rewrite({}, set(keys))

    def update(self, updates: Dict[str, str]) -> None:
        """增量保存，修改重复键时更新实际生效的最后一项。"""
        if updates:
            self._rewrite(updates, set())

    def _rewrite(self, updates: Dict[str, str], deleted: set[str]) -> None:
        with _WRITE_LOCK:
            content = self._read_text()
            bom = "\ufeff" if content.startswith("\ufeff") else ""
            bindings = list(parse_stream(io.StringIO(content.removeprefix(bom))))
            last = {b.key: i for i, b in enumerate(bindings) if b.key in updates}
            parts = [bom]
            for i, binding in enumerate(bindings):
                raw = binding.original.string
                key = binding.key
                if key not in deleted and last.get(key) != i:
                    parts.append(raw)
                    continue
                leading = _BLANK_LINES.match(raw).end()
                parts.append(raw[:leading])
                if key in deleted:
                    continue
                entry = raw[leading:]
                body = entry.rstrip("\r\n")
                prefix = _KEY_PREFIX.match(body).group()
                rhs = body[len(prefix):].removeprefix("=")
                quoted = _QUOTED_VALUE.match(rhs)
                suffix = rhs[quoted.end():] if quoted else rhs
                comment = re.search(r"[^\S\r\n]+#.*$", suffix)
                tail = comment.group() if comment else ""
                if (quoted or "=" not in body[len(prefix):]) and suffix.startswith("#"):
                    tail = " " + suffix
                parts.append(prefix + "=" + self._encode_value(updates[key]) + tail + entry[len(body):])
            result = "".join(parts)
            extra = [f"{key}={self._encode_value(value)}" for key, value in updates.items() if key not in last]
            if extra:
                newline = self._detect_newline(content)
                if result != bom and not result.endswith(("\r", "\n")):
                    result += newline
                result += newline.join(extra) + newline
            if result != content:
                self._atomic_write(result)

    # ---------- 内部实现 ----------
    def _read_text(self) -> str:
        if not os.path.exists(self._path):
            return ""
        # newline=""：禁用通用换行转换，保留原始 \r\n（否则 CRLF 文件会被转成 \n）
        with open(self._path, "r", encoding="utf-8", newline="") as f:
            return f.read()

    @staticmethod
    def _detect_newline(content: str) -> str:
        first = re.search(r"\r\n|\r|\n", content)
        return first.group() if first else "\n"

    @staticmethod
    def _encode_value(value: str) -> str:
        """dotenv 兼容编码：安全字符直接写；否则双引号包裹并转义。"""
        if value == "":
            return ""
        if _SAFE_UNQUOTED_RE.fullmatch(value):
            return value
        escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
                   .replace("\n", "\\n").replace("\r", "\\r"))
        return f'"{escaped}"'

    def _atomic_write(self, content: str) -> None:
        dirname = os.path.dirname(os.path.abspath(self._path)) or "."
        os.makedirs(dirname, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=dirname)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
