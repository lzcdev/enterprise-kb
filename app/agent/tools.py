"""工具实现 + 注册表。

设计要点：
1. Function Calling 不是"模型执行函数"——模型只输出 {name, arguments}，
   真正的执行在 ToolRegistry.invoke()。这个边界必须说清，很多人答错。
2. 工具描述（spec.description + parameters）是给模型看的 prompt，写清楚
   "什么时候用/什么时候别用"比罗列参数更重要。
3. 注册表的 validate：模型会幻觉出不存在的工具名、漏必填参数，
   执行前必须校验，否则运行时 KeyError 会让整个 Agent 崩掉。
"""
from datetime import datetime
import json
from typing import Optional

from app.agent.timeout import ToolTimeoutError, run_with_timeout
from app.config import settings
from app.interfaces import Tool, ToolSpec, ToolResult


class KnowledgeSearchTool:
    """把现成的 RAGService 包装成工具——这是"RAG 是 Agent 的一个工具"的落地点。

    注意：工具内部仍然走完整的租户校验、阈值短路、引用溯源，
    Agent 层不重复实现这些，只是加了一层 LLM 可调用的壳。
    """

    def __init__(self, service):
        self.service = service
        self.spec = ToolSpec(
            name="knowledge_search",
            description=(
                "在企业知识库中检索资料回答问题。当用户问到产品政策、退款规则、"
                "密码重置、产品规格等公司资料里的信息时使用。"
                "如果问题与知识库无关（如闲聊、算数、问时间），不要调用此工具。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "要检索的问题，用用户的原话"},
                },
                "required": ["question"],
            },
        )

    def invoke(self, arguments: dict, *, tenant_id: str = "default") -> str:
        question = arguments.get("question", "")
        if not question:
            return json.dumps({"error": "缺少 question 参数"}, ensure_ascii=False)
        answer = self.service.answer(question, tenant_id=tenant_id)
        # 把结构化结果序列化成 LLM 读得懂的 JSON：答案 + 来源文件名 + 是否真的找到
        return json.dumps({
            "found": bool(answer.sources),
            "answer": answer.answer,
            "sources": [s.filename for s in answer.sources],
        }, ensure_ascii=False)


class CalculatorTool:
    """演示"工具不只是检索"：Agent 能调用外部能力，这是和纯 RAG 的分水岭。

    安全要点：绝不用 eval()——那会让模型输出的代码在服务器执行（远程代码执行漏洞）。
    用受限 AST 白名单只支持 +-*/ 和括号，超出范围直接拒绝。
    """

    def __init__(self):
        self.spec = ToolSpec(
            name="calculator",
            description="计算数学表达式，如 (128*0.8)+30。只支持 +-*/ 和括号，不支持函数。",
            parameters={
                "type": "object",
                "properties": {
                    "expression": {"type": "string", "description": "合法的数学表达式"},
                },
                "required": ["expression"],
            },
        )

    def invoke(self, arguments: dict, *, tenant_id: str = "default") -> str:
        import ast
        expr = arguments.get("expression", "")
        try:
            tree = ast.parse(expr, mode="eval")

            def evaluate(node):
                if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
                    return node.value
                if isinstance(node, ast.BinOp):
                    left, right = evaluate(node.left), evaluate(node.right)
                    if isinstance(node.op, ast.Add):
                        return left + right
                    if isinstance(node.op, ast.Sub):
                        return left - right
                    if isinstance(node.op, ast.Mult):
                        return left * right
                    if isinstance(node.op, ast.Div):
                        if right == 0:
                            raise ZeroDivisionError
                        return left / right
                raise ValueError(f"不支持的表达式: {ast.dump(node)}")

            result = evaluate(tree.body)
            return json.dumps({"result": round(result, 6)}, ensure_ascii=False)
        except (ValueError, SyntaxError, ZeroDivisionError, TypeError) as exc:
            return json.dumps({"error": f"计算失败: {exc}"}, ensure_ascii=False)


class CurrentTimeTool:
    """最简单的工具：展示"无参数工具"和"确定性工具"怎么写。"""

    def __init__(self):
        self.spec = ToolSpec(
            name="current_time",
            description="获取当前日期和时间。当用户问今天几号、现在几点时使用。",
            parameters={"type": "object", "properties": {}},
        )

    def invoke(self, arguments: dict, *, tenant_id: str = "default") -> str:
        return json.dumps({"now": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
                          ensure_ascii=False)


class ToolRegistry:
    """工具注册表：LLM 看到的工具清单 + 执行入口。

    为什么用注册表而不是 if/elif：
    加新工具只注册一次，prompt 描述和执行逻辑都从 spec/invoke 自动取，
    不会出现"prompt 里写了但没实现"或"实现了但没告诉模型"的漂移。
    """

    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.spec.name] = tool

    def specs(self) -> list[ToolSpec]:
        return [t.spec for t in self._tools.values()]

    def invoke(self, call, *, tenant_id: str = "default",
               timeout_seconds: float | None = None) -> ToolResult:
        """执行前校验：模型幻觉的工具名/缺失参数都在这里拦住，转成 Observation 回灌。

        timeout_seconds: 单工具超时；None 用配置默认值。超时转成 ToolResult.error
        回灌给模型（而非抛异常崩掉 Agent），让模型知道这个工具失败了可换策略。
        """
        tool = self._tools.get(call.name)
        if tool is None:
            return ToolResult(call_id=call.id, name=call.name, content="",
                              error=f"未知工具: {call.name}。可用工具: {list(self._tools)}")
        required = tool.spec.parameters.get("required", [])
        missing = [k for k in required if k not in call.arguments]
        if missing:
            return ToolResult(call_id=call.id, name=call.name, content="",
                              error=f"缺少必填参数: {missing}")
        seconds = (settings.TOOL_TIMEOUT_SECONDS if timeout_seconds is None
                   else timeout_seconds)
        try:
            content = run_with_timeout(
                lambda: tool.invoke(call.arguments, tenant_id=tenant_id),
                seconds=seconds,
                timeout_error=lambda: ToolTimeoutError(call.name, seconds),
            )
            return ToolResult(call_id=call.id, name=call.name, content=content)
        except TimeoutError as exc:
            return ToolResult(call_id=call.id, name=call.name, content="",
                              error=f"工具执行超时: {exc}")
        except Exception as exc:  # 工具异常不能让整个 Agent 崩——转成 Observation 让模型自己处理
            return ToolResult(call_id=call.id, name=call.name, content="",
                              error=f"工具执行异常: {type(exc).__name__}: {exc}")

    def get(self, name: str) -> Optional[Tool]:
        return self._tools.get(name)
