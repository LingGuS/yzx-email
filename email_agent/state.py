"""贯穿全流程的状态：8 个字段，逐个标注覆盖 / 追加。

追加型字段的合并规则（reducer）在这里显式声明，LangGraph 在每个超步结束、
每个节点写入时调用它们。规则都做成"重跑不重复累计"——恢复时重跑节点不会让状态变脏。
"""

from typing import Annotated, TypedDict


def merge_materials(old, new) -> list:
    """materials 合并规则：按 ref 去重后追加。同一材料被读两次只留一条引用。"""
    out = list(old or [])
    seen = {m.get("ref") for m in out}
    for m in new or []:
        if m.get("ref") not in seen:
            out.append(m)
            seen.add(m.get("ref"))
    return out


def max_round(old, new) -> int:
    """rounds 合并规则：取最大值。节点带着"第 n 版"重跑时结果不变。"""
    return max(old or 0, new or 0)


class AgentState(TypedDict, total=False):
    request: dict                        # 覆盖
    intent: str                          # 覆盖：draft / digest / refuse
    brief: dict                          # 覆盖：总结员的产出
    materials: Annotated[list, merge_materials]   # 追加（按 ref 去重）
    draft: dict                          # 覆盖：编写员的产出
    feedback: dict                       # 覆盖：审校问题 / 人工意见，pending 表示待编写员处理
    rounds: Annotated[int, max_round]    # 追加（取 max）：编写轮次
    receipt: dict                        # 覆盖：发送回执或流程结果


# 字段表：文档、status 输出共用同一份定义
STATE_FIELDS = [
    ("request", "覆盖", "用户原始请求与显式参数（text / to / files / style / attach / days）"),
    ("intent", "覆盖", "意图路由：draft 写邮件 / digest 收件箱总结 / refuse 拒答"),
    ("brief", "覆盖", "总结员产出的结构化 Brief（收件人、主题、风格、必写要点、事实、缺失信息）"),
    ("materials", "追加·按 ref 去重", "材料引用 {kind, ref, title, chars}；正文落盘 data/materials，状态不存全文"),
    ("draft", "覆盖", "编写员产出的草稿 {to, subject, body, attachments, version, path}"),
    ("feedback", "覆盖", "审校问题或人工意见；pending=true 表示需要编写员重写，redo_brief=true 表示要总结员重读"),
    ("rounds", "追加·取 max", "编写轮次，用作终止条件；节点重跑不重复累加"),
    ("receipt", "覆盖", "发送回执 {status, message_id, dedup_key, sent_at} 或流程结果 {status, layer, reason}"),
]
