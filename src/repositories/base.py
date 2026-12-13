"""存储仓库抽象接口。

业务层（MemoryManager）只依赖本接口，不感知任何 SQL / 存储引擎细节。

记忆版本化（3.1）：每条记忆归属一个统一 attribute（偏好主语 / 画像字段 / kv key），
同 (user_id, group_id, attribute) 的多条记录按 created_at 构成版本链；
status=current 表示当前事实，status=expired 表示被新值顶替的历史版本。
历史版本永久保留、按 created_at 可追溯，任何路径都不删除数据。
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional, Tuple


@dataclass
class MemoryNote:
    """一条记忆记录（存储无关的数据载体）。"""

    text: str
    user_id: int
    group_id: int
    note_id: Optional[int] = None
    source_user: Optional[int] = None
    source_group: Optional[int] = None
    source_message_id: Optional[int] = None
    created_at: Optional[float] = None
    confidence: str = "model"
    #: 统一属性 key（版本链归属）；None = 自由记忆（不参与版本链）
    attribute: Optional[str] = None
    #: current=当前事实；expired=被新值顶替的历史版本（永久保留、可追溯）
    status: str = "current"


class MemoryRepository(ABC):
    """记忆仓库抽象：CRUD + 检索 + 版本链 + kv。"""

    @abstractmethod
    def list_notes(self, user_id: int, group_id: int, limit: Optional[int] = None) -> List[MemoryNote]:
        """按时间顺序列出某用户在群的**全部**记忆，含 expired（历史追溯用）。

        LLM 检索请改用 list_current_notes（只取当前事实）。
        """

    @abstractmethod
    def list_current_notes(self, user_id: int, group_id: int, limit: Optional[int] = None) -> List[MemoryNote]:
        """列出某用户在群的 current 记忆（LLM 检索用）。"""

    @abstractmethod
    def list_attribute_history(self, user_id: int, group_id: int, attribute: str,
                               limit: Optional[int] = None) -> List[MemoryNote]:
        """按 created_at 倒序列出某属性的历史版本（current 与 expired 都返回）。"""

    @abstractmethod
    def search_notes(self, user_id: int, group_id: int, keyword: str) -> List[MemoryNote]:
        """按关键词（子串包含）检索某用户在群的记忆。"""

    @abstractmethod
    def list_all_notes(self) -> List[MemoryNote]:
        """列出全部记忆（兼容旧入口；自动清理已移除，记忆永久保留）。"""

    @abstractmethod
    def iter_user_groups(self) -> List[Tuple[int, int]]:
        """遍历所有存在数据的 (user_id, group_id) 组合。"""

    @abstractmethod
    def insert_note(self, note: MemoryNote) -> int:
        """插入一条记忆（status/attribute 按 note 字段落库），返回 note_id。"""

    @abstractmethod
    def expire_note(self, note_id: int) -> None:
        """把一条记忆标记为 expired（历史版本保留，不删除）。"""

    @abstractmethod
    def delete_note(self, note_id: int) -> None:
        """按 id 删除一条记忆（仅手工管理用；业务层不再自动调用）。"""

    @abstractmethod
    def delete_user_notes(self, user_id: int, group_id: int) -> int:
        """删除某用户在群的全部记忆（仅手工管理用），返回删除条数。"""

    @abstractmethod
    def count_notes(self, user_id: int, group_id: int) -> int:
        """统计某用户在群的记忆条数（含 expired）。"""

    @abstractmethod
    def trim_notes(self, user_id: int, group_id: int, keep: int) -> int:
        """只保留最近 keep 条，删除更旧的（仅手工管理用；业务层不再自动调用）。"""

    @abstractmethod
    def kv_set(self, user_id: int, group_id: int, key: str, value: str) -> None:
        """写入通用键值（同 key 不同值时，旧值挪进历史再替换；同值跳过）。"""

    @abstractmethod
    def kv_list(self, user_id: int, group_id: int) -> List[Tuple[str, str]]:
        """列出通用键值（仅当前值）。"""

    @abstractmethod
    def list_kv_history(self, user_id: int, group_id: int, key: str,
                        limit: Optional[int] = None) -> List[Tuple[str, float]]:
        """按写入时间倒序列出某 key 的历史值 (value, written_at)。"""

    @abstractmethod
    def commit(self) -> None:
        """持久化未提交的写入（事务提交）。"""

    @abstractmethod
    def close(self) -> None:
        """释放底层资源（连接等）。"""
