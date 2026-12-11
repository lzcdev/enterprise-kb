# Agent 层：从 RAG 系统到 Agent 系统

> 这篇是整个项目最该细读的一篇。前面做的 RAG 是"固定流水线"，这一层才真正回答
> 你最初的问题——"什么是 Agent 开发"。读完你应该能独立讲清四个官方概念、
> 画出 ReAct 循环、说出一个 Agent 系统生产上必须有的护栏。

## 一、四个核心概念与官方定义

### 1. Agent（智能体）
**官方定义**（OpenAI/Anthropic 通用表述）：Agent 是**能够感知环境、自主决策、调用工具以达成目标的系统**。
工程上可拆成五个要素：

| 要素 | 含义 | 本项目落点 |
|---|---|---|
| LLM | 推理引擎 | `OpenAILikeLLM` / `MockLLM` |
| Loop | 自主循环，自己决定下一步 | `AgentRunner.run()` 的 for 循环 |
| Tools | 调用外部能力 | `ToolRegistry` + 3 个工具 |
| State/Memory | 跨轮次的状态与记忆 | `InMemorySessionStore` |
| Guardrails | 防失控的护栏 | `max_iterations` + 工具白名单 + AST 校验 |

**关键判断句**：RAG 只覆盖 LLM + Guardrails，缺 Loop/Tools/Memory。所以"做了 RAG"≠"做了 Agent"。

### 2. Function Calling（工具调用）
**官方定义**（OpenAI API 文档）：模型不执行函数，它输出一个**结构化的调用请求**——
`{name: "get_weather", arguments: {"city": "北京"}}`。**执行权在应用代码，不在模型。**

调用流程分四步：
1. 应用把工具描述（JSON Schema）随请求发给模型
2. 模型判断要不要调、调哪个、参数填什么，返回 `tool_calls`
3. 应用解析请求、**自己执行**函数
4. 应用把执行结果作为新消息回灌，模型继续推理

### 3. ReAct（Reasoning + Acting）
**出处**：Yao et al., 2022, *ReAct: Synergizing Reasoning and Acting in Language Models*。
核心循环：`Thought → Action → Observation → Thought → ... → Final Answer`。

为什么比"直接让模型回答"强：模型能在看到工具结果后修正自己的判断。
比如先检索知识库发现没有 → 改用计算器 → 再综合。流程不是人写死的，是模型涌现的。

### 4. Agent vs Workflow（Anthropic 官方区分）
- **Workflow**：代码写死路径（`if A then B else C`），可预测、低延迟、便宜。
- **Agent**：模型动态决定路径，灵活、能处理开放问题，但慢、贵、行为不确定。

**选型原则**：能用 Workflow 解决就别用 Agent。你项目里 `/ask` 是 Workflow，
`/agent/chat` 是 Agent —— **两者并存供不同场景选用，这才是成熟的架构判断**。

## 二、本项目代码如何映射这些概念

```
用户问题
   │
   ▼
AgentRunner.run()                    ← ReAct 循环（runner.py）
   │
   ├─ decider.decide()               ← 模型决策：调工具 or 给答案
   │     ├─ ApiDecider               ← 原生 Function Calling（真 key）
   │     └─ MockDecider              ← 确定性规则（零 key 验证控制流）
   │
   ├─ registry.invoke(call)          ← 应用执行工具（tools.py）
   │     ├─ knowledge_search → RAGService.answer()   ← 你的 RAG 成了工具
   │     ├─ calculator       → AST 白名单求值
   │     └─ current_time     → datetime.now()
   │
   ├─ Observation 回灌 → 下一轮 decide()
   │
   └─ max_iterations 护栏 → AgentOutcome(answer + steps 轨迹)
```

## 三、三个工程决策

### 决策 1：为什么 `LLM` Protocol 不加工具方法？
`LLM` 契约是"字符串进字符串出"，很干净。Function Calling 需要 messages 数组、
tools 数组、finish_reason 等结构化交互。硬塞进去会逼 `MockLLM` 实现假的工具方法。
→ 用独立的 `ApiDecider` 走专用 SDK 路径。**保持接口单一职责。**

### 决策 2：为什么计算工具用 AST 白名单而不是 `eval()`？
模型输出的字符串会被执行——如果它输出 `__import__("os").system("rm -rf /")`，
`eval()` 就直接执行了（远程代码执行漏洞，RCE）。
→ 用 `ast.parse` 只接受 Constant/BinOp/加减乘除，其它节点一律拒绝。
测试 `test_calculator_uses_ast_whitelist_not_eval` 固化了这一点。

### 决策 3：为什么必须有 `max_iterations`？
Agent 把"下一步"交给模型，模型可能不收敛——反复调同一工具、失败还重试、
无限循环烧 token（真金白银）。所以生产 Agent 必须有轮次上限、工具超时、
成本上限。我的 runner 超限后返回"已达最大轮次"+ 已收集信息，并标记 `hit_limit`。

## 四、真模型路径怎么跑

`.env` 配 `LLM_BACKEND=api` + `LLM_API_KEY` 后，`build_agent()` 走 `ApiDecider`：
把 `ToolSpec` 转成 OpenAI `tools` 数组，`tool_choice="auto"` 让模型自己选，
解析 `msg.tool_calls`，把结果以 `role=tool` 回灌。

**没 key 时**走 `MockDecider`，用关键词规则模拟决策——它不智能，但能验证
循环机制、护栏、记忆、API、前端轨迹这些工程底座是对的。CI 就是这么跑的。

> 诚实边界：当前真模型路径的端到端验证还没跑（需要 key 且要花 token）。
> 边界说明：控制流全链路已验证；真模型 tool_calls 解析代码已就位，但端到端尚未实测。

## 五、实测输出（可复现）

```
POST /api/agent/chat  {"question":"128乘0.8再加30等于多少？"}
→ iterations: 2, hit_limit: false
→ steps: [thought, action(calculator), observation, thought, final]
→ answer: 综合结果：{"result": 132.4}
```

前端 Agent 工作台把轨迹渲染成时间线（思考紫/工具橙/观察绿/答案蓝），
用户能点开看"模型每一步在想什么"——这是 to B 场景的可解释性硬需求。
