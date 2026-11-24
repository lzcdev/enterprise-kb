"""Agent 层测试：验证 ReAct 循环、工具边界、护栏、记忆隔离。

测试策略：用假 service/假 decider 替代真 LLM，零 key 也能验证控制流。
真 Function Calling 的 API 路径在 api 档单独验证（需 key）。
"""
import json

import pytest

from app.agent.decider import Decision, MockDecider
from app.agent.factory import build_agent
from app.agent.memory import InMemorySessionStore
from app.agent.runner import AgentRunner
from app.agent.tools import CalculatorTool, KnowledgeSearchTool, ToolRegistry
from app.interfaces import ToolCall
from app.models import Answer, Source


class FakeRAGService:
    def __init__(self, found=True):
        self.found = found
        self.calls = []

    def answer(self, question, *, tenant_id="default", **kwargs):
        self.calls.append((question, tenant_id))
        if not self.found:
            return Answer(answer="知识库中没有相关信息", sources=[], question=question)
        return Answer(
            answer=f"答案：{question}",
            sources=[Source(doc_id="d1", filename="手册.md", text="原文")],
            question=question,
        )


def registry_with(service=None):
    r = ToolRegistry()
    r.register(KnowledgeSearchTool(service or FakeRAGService()))
    r.register(CalculatorTool())
    return r


# ===== 工具边界 =====

def test_calculator_uses_ast_whitelist_not_eval():
    """安全硬要求：模型输出的代码不能在服务器执行（RCE）。"""
    calc = CalculatorTool()
    assert json.loads(calc.invoke({"expression": "(128*0.8)+30"}))["result"] == 132.4
    malicious = calc.invoke({"expression": '__import__("os").system("touch /tmp/pwned")'})
    assert "error" in json.loads(malicious)


def test_calculator_rejects_zero_division():
    out = json.loads(CalculatorTool().invoke({"expression": "2/0"}))
    assert "error" in out


def test_tool_registry_validates_hallucinated_tool():
    """模型幻觉出不存在的工具名 → 转成 Observation，不能让 Agent 崩。"""
    result = registry_with().invoke(ToolCall(id="1", name="drop_table", arguments={}))
    assert result.error and "未知工具" in result.error


def test_tool_registry_validates_missing_argument():
    result = registry_with().invoke(ToolCall(id="1", name="calculator", arguments={}))
    assert "缺少必填参数" in result.error


def test_tool_exception_becomes_observation():
    """工具抛异常时 Agent 应继续，把异常作为 Observation 回灌让模型自己处理。"""
    class BrokenTool:
        spec = __import__("app.interfaces", fromlist=["ToolSpec"]).ToolSpec(
            name="broken", description="x", parameters={"type": "object", "properties": {}})

        def invoke(self, arguments, *, tenant_id="default"):
            raise RuntimeError("boom")

    r = ToolRegistry()
    r.register(BrokenTool())
    result = r.invoke(ToolCall(id="1", name="broken", arguments={}))
    assert "boom" in result.error


def test_knowledge_tool_passes_tenant_id():
    """Agent 调工具必须透传租户身份——否则工具层绕过 JWT 隔离。"""
    svc = FakeRAGService()
    KnowledgeSearchTool(svc).invoke({"question": "退款政策"}, tenant_id="corp_a")
    assert svc.calls == [("退款政策", "corp_a")]


# ===== ReAct 循环 =====

class ScriptedDecider:
    """按脚本依次返回决策，用于精确验证循环轮数与收敛行为。"""

    def __init__(self, decisions):
        self.decisions = list(decisions)
        self.calls = 0

    def decide(self, question, history, observations, specs):
        d = self.decisions[min(self.calls, len(self.decisions) - 1)]
        self.calls += 1
        return d


def test_react_loop_terminates_on_final():
    decider = ScriptedDecider([
        Decision(thought="要算数", tool_calls=[ToolCall("1", "calculator", {"expression": "2+3"})]),
        Decision(thought="有结果了", tool_calls=[], final_answer="答案是5"),
    ])
    runner = AgentRunner(registry_with(), max_iterations=5)
    runner.decider = decider
    out = runner.run("2+3")
    assert out.answer == "答案是5" and not out.hit_limit
    assert [s.kind for s in out.steps] == ["thought", "action", "observation", "thought", "final"]
    assert out.iterations == 2


def test_max_iterations_guardrail():
    """模型死循环时必须在 max_iterations 停下，并返回已有信息（不能无限烧 token）。"""
    decider = ScriptedDecider([
        Decision(thought="再想想", tool_calls=[ToolCall("1", "calculator", {"expression": "1+1"})])
    ])
    runner = AgentRunner(registry_with(), max_iterations=3)
    runner.decider = decider
    out = runner.run("1+1")
    assert out.hit_limit is True
    assert out.iterations == 3
    assert "最大推理轮次" in out.answer


def test_multiple_tool_calls_in_one_decision():
    """模型可一次请求多个工具（parallel tool calls 语义）。"""
    decider = ScriptedDecider([
        Decision(thought="两个都要", tool_calls=[
            ToolCall("1", "calculator", {"expression": "2+3"}),
            ToolCall("2", "calculator", {"expression": "3*4"}),
        ]),
        Decision(thought="汇总", tool_calls=[], final_answer="done"),
    ])
    runner = AgentRunner(registry_with(), max_iterations=5)
    runner.decider = decider
    out = runner.run("算两个")
    assert len([s for s in out.steps if s.kind == "action"]) == 2
    assert len(out.tool_results) == 2


# ===== 会话记忆 =====

def test_session_memory_tenant_isolation():
    """同 session_id 不同租户不能互相看到历史——这是越权漏洞的高发点。"""
    store = InMemorySessionStore()
    store.append("corp_a", "s1", "user", "A 的秘密")
    store.append("corp_b", "s1", "user", "B 的秘密")
    assert store.get("corp_a", "s1")[0]["content"] == "A 的秘密"
    assert store.get("corp_b", "s1")[0]["content"] == "B 的秘密"
    store.clear("corp_a", "s1")
    assert store.get("corp_a", "s1") == []
    assert store.get("corp_b", "s1")


def test_session_memory_trims_old_turns():
    store = InMemorySessionStore(max_turns=2)
    for i in range(5):
        store.append("t", "s", "user", str(i))
    history = store.get("t", "s")
    assert len(history) == 4
    assert history[0]["content"] == "1"  # 保留最后 4 条：[1,2,3,4]


def test_agent_writes_session_after_run():
    store = InMemorySessionStore()
    decider = ScriptedDecider([Decision(thought="直接答", tool_calls=[], final_answer="hi")])
    runner = AgentRunner(registry_with(), session_store=store, max_iterations=3)
    runner.decider = decider
    runner.run("你好", tenant_id="t1", session_id="s1")
    history = store.get("t1", "s1")
    assert [(h["role"], h["content"]) for h in history] == [("user", "你好"), ("assistant", "hi")]


# ===== 工厂 =====

def test_build_agent_registers_all_tools():
    agent = build_agent(FakeRAGService())
    assert {s.name for s in agent.registry.specs()} == {
        "knowledge_search", "calculator", "current_time"}
    assert agent.max_iterations == 5
