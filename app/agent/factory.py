"""Agent 组件装配：唯一决定"造哪些工具、用哪个决策器"的地方。"""
from app.agent.decider import build_decider
from app.agent.memory import build_session_store
from app.agent.runner import AgentRunner
from app.agent.tools import CalculatorTool, CurrentTimeTool, KnowledgeSearchTool, ToolRegistry
from app.config import settings
from app.factory import get_llm
from app.rag_service import RAGService


def build_agent(rag_service: RAGService | None = None, *, llm=None,
                session_store=None, max_iterations: int | None = None) -> AgentRunner:
    """组装一个可用 Agent：注册工具 -> 选决策器 -> 装记忆 -> 装护栏。

    依赖都可注入——测试能塞 mock service、假 decider，不用真调 LLM。
    """
    service = rag_service or RAGService()
    registry = ToolRegistry()
    registry.register(KnowledgeSearchTool(service))
    registry.register(CalculatorTool())
    registry.register(CurrentTimeTool())

    # LLM 显式传入优先；否则按配置造。mock 档零 key，api 档走真 Function Calling。
    # 统一走 app.factory.get_llm()：它读全局配置并按 LLM_CIRCUIT_ENABLED 包熔断，
    # 与 /ask 主链路同一套韧性保护（agent/factory 自己不再拼 api_key/base_url）。
    resolved_llm = llm
    if resolved_llm is None and settings.LLM_BACKEND == "api":
        resolved_llm = get_llm()

    return AgentRunner(
        registry=registry,
        llm=resolved_llm,
        session_store=session_store or build_session_store(),
        max_iterations=max_iterations or 5,
    )
