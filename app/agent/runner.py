"""Agent 运行引擎：ReAct 循环的编排 + 护栏 + 轨迹记录。

ReAct（Reasoning + Acting，Yao et al. 2022）的核心循环：
    Thought（想） -> Action（调工具） -> Observation（看结果） -> 重复
    -> Final Answer（收敛）

为什么必须有护栏（面试必答）：
Agent 把"下一步做什么"交给模型，模型可能不收敛——反复调同一个工具、
工具失败还一直重试、无限循环烧 token。所以生产 Agent 一定要有：
1. max_iterations：超过强制停，返回已有信息 + 标注 hit_limit
2. tool timeout：单工具执行超时（此处用执行层 Python 超时控制，API 调用另配）
3. 轨迹可观测：每步记下来，才能事后审计"它为什么这么做"

这个 runner 不依赖具体决策器和工具——依赖注入，单测可替换。
"""
import time
from typing import Optional

from app.agent.decider import Decision, build_decider
from app.agent.tools import ToolRegistry
from app.interfaces import AgentOutcome, AgentStep, SessionStore


class AgentRunner:
    """ReAct 循环执行器。

    max_iterations: 最多几轮 Thought-Action-Observation，防死循环。
    decider: 可注入，测试时塞假决策器验证"第 N 轮收敛"等边界。
    """

    def __init__(self, registry: ToolRegistry, *, llm=None,
                 session_store: Optional[SessionStore] = None,
                 max_iterations: int = 5):
        self.registry = registry
        self.llm = llm
        self.sessions = session_store
        self.max_iterations = max_iterations
        self.decider = build_decider(llm, [s for s in registry.specs()])

    def run(self, question: str, *, tenant_id: str = "default",
            session_id: Optional[str] = None) -> AgentOutcome:
        t0 = time.perf_counter()
        steps: list[AgentStep] = []
        observations: list = []
        history = self.sessions.get(tenant_id, session_id) if (self.sessions and session_id) else []

        iterations = 0
        hit_limit = False
        final_answer = ""

        for iteration in range(1, self.max_iterations + 1):
            iterations = iteration
            t1 = time.perf_counter()

            # ① Think + Decide：模型（或 mock 规则）决定下一步
            decision: Decision = self.decider.decide(
                question, history, observations, self.registry.specs())
            steps.append(AgentStep(
                kind="thought", content=decision.thought,
                elapsed_ms=(time.perf_counter() - t1) * 1000,
            ))

            # ② 收敛：模型给了最终答案，循环结束
            if decision.is_final:
                final_answer = decision.final_answer or ""
                steps.append(AgentStep(kind="final", content=final_answer))
                break

            # ③ Act：执行模型请求的工具（可能多个，支持并行调用的语义）
            for call in decision.tool_calls:
                steps.append(AgentStep(
                    kind="action", content=f"调用 {call.name}",
                    tool_name=call.name, arguments=call.arguments,
                ))
                t2 = time.perf_counter()
                result = self.registry.invoke(call, tenant_id=tenant_id)
                observations.append(result)
                steps.append(AgentStep(
                    kind="observation",
                    content=result.error or result.content,
                    tool_name=call.name,
                    elapsed_ms=(time.perf_counter() - t2) * 1000,
                ))
        else:
            # for-else：循环自然跑完（没 break）说明没收敛 —— 触发护栏
            hit_limit = True
            final_answer = (
                "达到最大推理轮次，未能得出确定答案。"
                "已收集的信息：" + "；".join(
                    (o.error or o.content)[:100] for o in observations[-3:]))
            steps.append(AgentStep(kind="final", content=final_answer))

        # ④ 把本轮写入会话记忆（用户问 + Agent 答），供下一轮带上下文
        if self.sessions and session_id:
            self.sessions.append(tenant_id, session_id, "user", question)
            self.sessions.append(tenant_id, session_id, "assistant", final_answer)

        return AgentOutcome(
            answer=final_answer,
            steps=steps,
            tool_results=observations,
            iterations=iterations,
            hit_limit=hit_limit,
            elapsed_ms=(time.perf_counter() - t0) * 1000,
        )
