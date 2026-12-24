"""编排层：把节点连成图。LangGraph 在这里只做一件事——按我们画的边推进并落检查点。

双 Agent 模式（正式方案）：intake → summarize(总结员) → write(编写员) → review → draft_gate → send
单 Agent 模式（对照基线）：intake → single → review → draft_gate → send
两种模式共用 intake / review / 两个闸门 / send，只变"一个角色还是两个"。
"""

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from email_agent import nodes
from email_agent.state import AgentState

INTERRUPT_BEFORE = ("send",)  # 副作用节点之前先停下：人看过结构化参数才继续


def build_graph(checkpointer, agent_mode: str = "dual") -> CompiledStateGraph:
    dual = agent_mode != "single"
    reader, writer = ("summarize", "write") if dual else ("single", "single")

    g = StateGraph(AgentState)
    g.add_node("intake", nodes.intake)
    g.add_node("refuse", nodes.refuse)
    g.add_node("fetch_inbox", nodes.fetch_inbox)
    if dual:
        g.add_node("summarize", nodes.summarize)
        g.add_node("write", nodes.write)
    else:
        g.add_node("single", nodes.single)
    g.add_node("review", nodes.review)
    g.add_node("draft_gate", nodes.draft_gate)
    g.add_node("send", nodes.send)

    g.add_edge(START, "intake")
    g.add_conditional_edges("intake", nodes.route_intent,
                            {"refuse": "refuse", "digest": "fetch_inbox", "draft": reader})
    g.add_edge("refuse", END)
    g.add_edge("fetch_inbox", reader)

    if dual:
        g.add_conditional_edges("summarize", nodes.route_after_summarize, {"write": writer, END: END})
        g.add_conditional_edges("write", nodes.route_after_write,
                                {"review": "review", "summarize": reader, END: END})
    else:
        g.add_conditional_edges("single", nodes.route_after_single,
                                {"review": "review", "single": "single", END: END})

    # 回边都在这两段：审校未过退回重做；人工修改/驳回退回编写员
    g.add_conditional_edges("review", nodes.route_after_review(reader, writer),
                            {"draft_gate": "draft_gate", reader: reader, writer: writer, END: END})
    g.add_conditional_edges("draft_gate", nodes.route_after_gate,
                            {"send": "send", "write": writer, END: END})
    g.add_conditional_edges("send", nodes.route_after_send, {"write": writer, END: END})
    return g.compile(checkpointer=checkpointer, interrupt_before=list(INTERRUPT_BEFORE))


def mermaid(graph) -> str:
    """导出编排图（Mermaid），文档里的图与代码保持同源。"""
    return graph.get_graph().draw_mermaid()
