"""同步函数的超时执行护栏。

为什么需要：
    Agent 的 Tool.invoke() 和 mock 档之外的 LLM 决策都是同步调用。一个卡住的
    工具（网络 IO、死循环）会永久占住 worker 线程——max_iterations 只限制循环
    轮数，不限制单步耗时，所以必须有独立的单步超时。

语义边界（必须说清，别误用）：
    CPython 无法安全地强杀线程。这里用 ThreadPoolExecutor + future.result(timeout)，
    效果是**调用方在超时后立刻拿到 TimeoutError 返回**，但后台线程会继续跑到结束
    （变成"孤儿线程"）。对"偶发慢调用"这是可接受的可用性取舍；对"必须真正中断"
    的场景（如 HTTP 请求），应在被调用方用原生机制（requests 的 timeout、
    OpenAI SDK 的 timeout 参数）——本项目的 LLM 调用就是这么做的。

    因此：工具超时是**兜底护栏**（防止无限等待），不是资源回收机制。若某工具
    频繁超时，说明它自身该加超时，而不是靠这里掩盖。
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from functools import partial
from typing import Callable, TypeVar

T = TypeVar("T")


class ToolTimeoutError(TimeoutError):
    """工具执行超时。单独类型便于上层区分"超时"与"工具自身报错"。"""

    def __init__(self, tool_name: str, seconds: float):
        self.tool_name = tool_name
        self.seconds = seconds
        super().__init__(f"工具 {tool_name} 执行超过 {seconds}s 超时")


def run_with_timeout(fn: Callable[[], T], *, seconds: float,
                     timeout_error: Callable[[], TimeoutError] = TimeoutError) -> T:
    """在守护线程池里执行 fn，超过 seconds 抛 timeout_error。

    Args:
        fn: 无参可调用体（调用方用 partial 绑定参数）。
        seconds: 超时秒数，<=0 时直接同步执行（便于测试/关闭护栏）。
        timeout_error: 超时时抛出的异常类型。
    Returns:
        fn 的返回值。
    Raises:
        timeout_error: 超过 seconds 仍未完成。
        fn 自身抛出的异常：原样向上传播。
    """
    if seconds <= 0:
        return fn()
    executor = ThreadPoolExecutor(max_workers=1)
    future: Future[T] = executor.submit(fn)
    try:
        return future.result(timeout=seconds)
    except FutureTimeout as exc:
        # timeout_error 是"零参工厂"：既接受异常类型（type 调用即构造），
        # 也接受 lambda（构造带参异常，如 ToolTimeoutError(name, seconds)）。
        raise timeout_error() from exc
    finally:
        # 不 wait：超时后后台线程可能仍在跑，shutdown(wait=True) 会再次阻塞调用方，
        # 违背"及时返回"的初衷。线程结束随进程；daemon 语义由 executor 线程继承。
        executor.shutdown(wait=False)
