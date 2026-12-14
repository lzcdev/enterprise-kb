"""P2 超时护栏测试：工具单步超时 + LLM 原生 timeout/retry 配置。"""
import time

from app.agent.timeout import ToolTimeoutError, run_with_timeout
from app.agent.tools import CalculatorTool, ToolRegistry
from app.interfaces import ToolCall


class SlowTool:
    """模拟卡住的工具：sleep 超过超时阈值。"""

    def __init__(self, sleep_seconds: float):
        self.sleep_seconds = sleep_seconds
        self.spec = type("Spec", (), {
            "name": "slow_tool", "description": "慢工具",
            "parameters": {"type": "object", "properties": {}, "required": []},
        })()

    def invoke(self, arguments, *, tenant_id="default"):
        time.sleep(self.sleep_seconds)
        return "done"


def test_run_with_timeout_returns_on_time():
    """够快的函数正常返回。"""
    assert run_with_timeout(lambda: 42, seconds=1.0) == 42


def test_run_with_timeout_raises_custom_error():
    """超时抛自定义异常类型，携带工具名和阈值。"""
    def factory():
        return ToolTimeoutError("slow_tool", 0.05)

    try:
        run_with_timeout(lambda: time.sleep(0.5), seconds=0.05, timeout_error=factory)
        assert False, "应当超时"
    except ToolTimeoutError as exc:
        assert exc.tool_name == "slow_tool"
        assert exc.seconds == 0.05


def test_run_with_timeout_disabled_runs_sync():
    """seconds<=0 关闭护栏，同步执行（便于测试/显式关闭）。"""
    assert run_with_timeout(lambda: "ok", seconds=0) == "ok"


def test_slow_tool_becomes_error_observation():
    """卡住的工具转成 ToolResult.error 回灌，不抛异常崩掉 Agent。"""
    reg = ToolRegistry()
    reg.register(SlowTool(sleep_seconds=0.5))
    call = ToolCall(id="c1", name="slow_tool", arguments={})
    result = reg.invoke(call, timeout_seconds=0.05)
    assert result.error and "超时" in result.error
    assert result.content == ""


def test_normal_tool_unaffected_by_timeout():
    """正常工具在超时护栏下仍能正确执行。"""
    reg = ToolRegistry()
    reg.register(CalculatorTool())
    call = ToolCall(id="c2", name="calculator", arguments={"expression": "6*7"})
    result = reg.invoke(call, timeout_seconds=2.0)
    assert result.error is None or result.error == ""
    assert '"result": 42' in result.content


def test_llm_client_uses_configured_timeout_and_retries(monkeypatch):
    """OpenAILikeLLM._load 用配置的 timeout/max_retries 构造 SDK client。"""
    import openai
    import app.generation.generator as gen

    captured = {}

    class FakeOpenAI:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    # _load() 内部是 `from openai import OpenAI`，所以 patch 源模块的属性
    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(gen.settings, "LLM_TIMEOUT_SECONDS", 12.5)
    monkeypatch.setattr(gen.settings, "LLM_MAX_RETRIES", 4)

    llm = gen.OpenAILikeLLM(api_key="k")
    llm._load()
    assert captured["timeout"] == 12.5
    assert captured["max_retries"] == 4
