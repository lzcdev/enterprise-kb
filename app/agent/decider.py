"""决策器：让模型根据当前上下文决定「调工具」还是「给最终答案」。

两种实现路线（面试高频追问，必须能讲差异）：

1. 原生 Function Calling（ApiDecider）
   - OpenAI/DeepSeek 的 chat/completions 支持 tools 参数，模型返回 message.tool_calls
   - 优点：结构化字段由服务端保证，不会输出半截 JSON；支持 parallel tool calls
   - 缺点：绑 SDK、要模型支持、不同厂商字段有差异

2. Prompt 描述工具 + 解析 JSON（本项目的 mock 档用规则代替）
   - 把工具 spec 塞进 system prompt，要求模型输出 {"tool":..., "arguments":...}
   - 优点：任何模型都能用（包括不支持 function calling 的），好调试
   - 缺点：模型可能输出非 JSON/幻觉工具名，要写容错解析

为什么 mock 档不用 LLM 而用规则：和项目一贯原则一致——原型档零依赖验证控制流，
真模型走 api 档。这样 CI 能跑（无 key），本地也能验证 ReAct 循环本身是对的。
"""
import json
import re
from dataclasses import dataclass
from typing import Optional

from app.interfaces import ToolSpec, ToolCall


@dataclass
class Decision:
    """一次决策的产物：要么调工具（可多个），要么给最终答案。"""
    thought: str
    tool_calls: list[ToolCall]
    final_answer: Optional[str] = None

    @property
    def is_final(self) -> bool:
        return self.final_answer is not None


class MockDecider:
    """零依赖确定性决策：用关键词规则模拟"模型选工具"。

    它能演示完整的 ReAct 循环（含多轮），但决策是 if/elif 写死的——
    这不是 Agent 的智能，只用于验证循环机制、护栏、记忆这些工程底座。
    真智能看 ApiDecider。
    """

    model_id = "mock-rule-decider-v1"

    def __init__(self, tool_names: list[str]):
        self.tool_names = tool_names

    def decide(self, question: str, history: list[dict],
               observations: list, specs: list[ToolSpec]) -> Decision:
        lower = question.lower()

        # 最终轮：已经拿到工具结果，就"综合回答"（这里做的是抽取式拼装）
        if observations:
            parts = []
            for obs in observations:
                if obs.error:
                    parts.append(f"[{obs.name}失败] {obs.error}")
                else:
                    parts.append(obs.content)
            return Decision(
                thought="已收集到工具结果，现在综合生成最终答案。",
                tool_calls=[],
                final_answer=f"综合结果：\n" + "\n".join(parts),
            )

        # 第一轮：按问题内容"选工具"——这就是模拟 Function Calling 的决策
        calls: list[ToolCall] = []
        # 中文运算符归一化："128乘0.8再加30" -> "128*0.8+30"。
        # 不做这步，正则只会抓到第一个数字 128，用户亲自试会以为计算器坏了。
        normalized = question
        for zh, op in [("乘以", "*"), ("乘", "*"), ("再加上", "+"), ("再加", "+"),
                       ("加上", "+"), ("加", "+"), ("减去", "-"), ("减", "-"),
                       ("除以", "/"), ("除", "/")]:
            normalized = normalized.replace(zh, op)
        if re.search(r"\d+\s*[\+\-\*/]\s*\d+", normalized):
            if "calculator" in self.tool_names:
                expr = re.search(r"[\d\s\+\-\*\(\)\./]+", normalized)
                expression = expr.group().strip() if expr else normalized
                calls.append(ToolCall(id="call_calc", name="calculator",
                                      arguments={"expression": expression}))
        if any(k in question for k in ["时间", "几点", "今天", "日期", "几号"]):
            if "current_time" in self.tool_names:
                calls.append(ToolCall(id="call_time", name="current_time", arguments={}))
        # 知识库类问题：没匹配到其它工具时默认检索（与真模型"看描述选型"对应）
        if not calls and "knowledge_search" in self.tool_names:
            calls.append(ToolCall(id="call_kb", name="knowledge_search",
                                  arguments={"question": question}))

        if calls:
            return Decision(
                thought=f"问题需要外部信息，决定调用 {[c.name for c in calls]}。",
                tool_calls=calls,
            )
        return Decision(thought="直接回答。", tool_calls=[], final_answer=question)


class ApiDecider:
    """真 Function Calling：OpenAI 兼容的 tools 参数 + tool_calls 解析。

    为什么单独一类而不是塞进 LLM 接口：
        LLM Protocol 只有 generate(prompt)，是"字符串进字符串出"的简单契约；
        Function Calling 需要 messages 数组、tools 数组、finish_reason 等结构化交互，
        语义完全不同。硬塞进 LLM 会让所有简单实现（MockLLM）都被迫实现假的工具方法。
        → 保持 LLM 契约干净，Agent 用独立的 ApiDecider 走专用 SDK 路径。
    """

    def __init__(self, llm, specs: list[ToolSpec]):
        self.llm = llm
        self.specs = specs

    def _tools_payload(self) -> list[dict]:
        """把 ToolSpec 转成 OpenAI tools 格式。"""
        return [{
            "type": "function",
            "function": {
                "name": s.name,
                "description": s.description,
                "parameters": s.parameters,
            },
        } for s in self.specs]

    def decide(self, question: str, history: list[dict],
               observations: list, specs: list[ToolSpec]) -> Decision:
        client = self.llm._load()
        messages = [
            {"role": "system", "content": (
                "你是一个使用工具回答问题的企业助手。\n"
                "规则：1) 需要外部信息时必须调用工具，不要凭空回答；"
                "2) 拿到工具结果后，综合结果给出最终答案；"
                "3) 最终答案要简洁、基于工具返回的事实。"
            )},
        ]
        # 多轮记忆：把历史对话注入（安全边界：历史由服务端存储，不信任前端传的数值）
        for turn in history[-6:]:
            messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": question})

        # 把上一轮的 Observation 回灌给模型——这就是 ReAct 的 "Observation"
        for obs in observations:
            messages.append({
                "role": "tool",
                "tool_call_id": obs.call_id,
                "content": f"[{obs.name}] {obs.error or obs.content}",
            })

        resp = client.chat.completions.create(
            model=self.llm.model,
            messages=messages,
            tools=self._tools_payload(),
            tool_choice="auto",  # 让模型自己决定调不调、调哪个 —— Agent 的本质
            max_tokens=1024,
            temperature=0.1,
        )
        msg = resp.choices[0].message
        thought = msg.content or ""

        if msg.tool_calls:
            calls = [ToolCall(
                id=tc.id,
                name=tc.function.name,
                arguments=json.loads(tc.function.arguments or "{}"),
            ) for tc in msg.tool_calls]
            return Decision(thought=thought, tool_calls=calls)

        return Decision(thought=thought, tool_calls=[], final_answer=msg.content or "")


def build_decider(llm, specs: list[ToolSpec]):
    """工厂：有真 LLM 就走原生 Function Calling，否则走确定性规则。"""
    if llm is not None and hasattr(llm, "_load"):
        return ApiDecider(llm, specs)
    return MockDecider([s.name for s in specs])
