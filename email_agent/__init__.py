"""邮件助手 Agent（模块四）。

分层：模型接入(llm) → 工具接入(gateway + tools_*) → 编排(graph, LangGraph)
      → 记忆与持久化(storage) → 人机协同(两级中断) → 观测(metrics / security.audit)。
框架只占编排一层，其余都是自有代码。
"""
