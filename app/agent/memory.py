"""会话记忆实现。

面试要点：
1. 为什么不在前端传历史：前端传的历史可被篡改（伪造 assistant 消息注入 prompt），
   必须由服务端存。这也是为什么 SessionStore 的 key 带 tenant_id。
2. 为什么要截断：token 窗口有限、成本随历史线性增长。保留最近 N 轮是标准做法，
   生产还会做摘要压缩（把老对话压成一段 summary）。
3. 这里用 memory 档，和项目其它组件一样留持久化扩展位（见 TIER 设计）。
"""
from collections import defaultdict
from threading import Lock

from app.interfaces import SessionStore


class InMemorySessionStore(SessionStore):
    """进程内会话存储。key = (tenant_id, session_id) 复合键强制租户隔离。"""

    def __init__(self, max_turns: int = 6):
        self._data: dict[tuple[str, str], list[dict]] = defaultdict(list)
        self.max_turns = max_turns
        self._lock = Lock()

    def get(self, tenant_id: str, session_id: str) -> list[dict]:
        with self._lock:
            return list(self._data.get((tenant_id, session_id), []))

    def append(self, tenant_id: str, session_id: str, role: str, content: str) -> None:
        with self._lock:
            key = (tenant_id, session_id)
            self._data[key].append({"role": role, "content": content})
            # 截断：user+assistant 算一轮，保留最近 max_turns 轮 = 2*max_turns 条
            limit = self.max_turns * 2
            if len(self._data[key]) > limit:
                self._data[key] = self._data[key][-limit:]

    def clear(self, tenant_id: str, session_id: str) -> None:
        with self._lock:
            self._data.pop((tenant_id, session_id), None)

    def count(self) -> int:
        """仅用于测试可观测。"""
        with self._lock:
            return len(self._data)
