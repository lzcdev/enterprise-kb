"""熔断器状态机：防止上游 LLM 故障时把整个 worker 池拖垮。

为什么需要熔断（而不只是 timeout + retry）？
    timeout 保护单请求，retry 保护瞬时抖动——但如果上游整体挂了（比如模型服务
    宕机、API key 超额），每个请求仍会等满 timeout 再重试 N 次。并发进来时，
    几十个 worker 线程全卡在等 LLM，后续健康请求也拿不到线程 → 雪崩。
    熔断的做法：连续失败到阈值就"跳闸"，之后的请求直接失败（不等 timeout），
    冷却一段时间后放少量试探请求，成功则恢复、失败则继续熔断。

状态机：
    CLOSED（正常）──连续失败 N 次──> OPEN（跳闸，快速失败）
        ^                                │
        │                            冷却时间到
        │                                v
        └──试探成功── HALF_OPEN <────────┘
                          │ 试探失败
                          └──────> OPEN

设计要点：
    - 线程安全：API 路由跑在线程池，用 Lock 保护状态迁移和计数。
    - 纯逻辑、无 IO：不依赖具体 LLM，异常类型由调用方定义，便于测试。
    - CircuitOpenError：调用方（RAGService）捕获它做降级（返回检索片段）。
"""
from __future__ import annotations

import threading
import time
from typing import Callable, TypeVar

T = TypeVar("T")


class CircuitOpenError(Exception):
    """熔断打开时抛出：调用方据此降级，不走真实 LLM 调用。"""


class CircuitBreaker:
    """轻量熔断器——生产可换 pybreaker/tenacity，接口保持不变。

    failure_threshold: 连续失败多少次后跳闸（只计连续，成功会清零）。
    cooldown_seconds: OPEN 后多久允许进入 HALF_OPEN 试探。
    half_open_calls: HALF_OPEN 态放几个试探请求（全部成功才 CLOSE）。
    """

    def __init__(self, *, failure_threshold: int = 5,
                 cooldown_seconds: float = 60.0,
                 half_open_calls: int = 1,
                 clock: Callable[[], float] | None = None,
                 on_change: Callable[[str], None] | None = None):
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown = max(0.0, cooldown_seconds)
        self.half_open_calls = max(1, half_open_calls)
        self._clock = clock or time.monotonic
        self._on_change = on_change or (lambda _s: None)
        self._lock = threading.Lock()
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._half_open_successes = 0

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def _transition(self, new_state: str) -> None:
        self._state = new_state
        self._on_change(new_state)

    def _before_call(self) -> str:
        """调用前检查：返回本请求应处的状态，必要时迁移。必须在锁内调。"""
        if self._state == "open":
            if self._clock() - self._opened_at >= self.cooldown:
                self._half_open_successes = 0
                self._transition("half_open")
            else:
                raise CircuitOpenError("LLM 熔断中：上游连续失败，请稍后重试")
        return self._state

    def call(self, fn: Callable[[], T]) -> T:
        """包裹一次 LLM 调用：熔断打开时快速失败，不执行 fn。"""
        with self._lock:
            state = self._before_call()

        try:
            result = fn()
        except Exception:
            with self._lock:
                if state == "half_open":
                    # 试探失败：立刻重新跳闸，重新开始冷却
                    self._opened_at = self._clock()
                    self._transition("open")
                else:
                    self._failures += 1
                    if self._failures >= self.failure_threshold:
                        self._opened_at = self._clock()
                        self._transition("open")
            raise

        with self._lock:
            if state == "half_open":
                self._half_open_successes += 1
                if self._half_open_successes >= self.half_open_calls:
                    self._failures = 0
                    self._transition("closed")
            else:
                # 成功即清零连续失败计数（只计连续失败，不累计历史）
                self._failures = 0
        return result

    def reset(self) -> None:
        """手动复位（运维解封 / 测试隔离）。"""
        with self._lock:
            self._failures = 0
            self._half_open_successes = 0
            self._state = "closed"
