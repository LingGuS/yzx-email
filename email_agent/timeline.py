"""把一个线程的状态、审计、审批记录拼成对话时间线。网页端中间栏按它渲染。

命令行的 replay 是同一批数据的纯文本版；这里多做了三件事：把工具调用翻译成人话、
把每版草稿放在它产生的那一刻、把等待中的闸门变成一张可操作的卡片。
"""

from pathlib import Path

from email_agent import app
from email_agent.config import get_settings, rt_path
from email_agent.errors import LAYER_NAMES

TOOL_NAMES = {"read_local_file": "读取文件", "list_inbox": "列出收件箱", "read_email": "读取邮件",
              "search_inbox": "检索邮件", "verify_sent": "核对已发送", "save_draft": "保存草稿",
              "send_email": "发送邮件"}
STATUS_NAMES = {"running": "进行中", "sent": "已发送", "aborted": "已放弃", "rejected": "已驳回",
                "refused": "已拒答", "needs_clarification": "需要补充信息", "failed": "失败",
                "digest_done": "简报已生成", "crashed": "异常终止"}
TERMINAL = {"sent", "aborted", "refused", "needs_clarification", "failed", "digest_done"}
GATE_NAMES = {"draft_review": "草稿审核", "send": "发送确认", "send_approval": "发送确认"}


def _draft_file(thread_id: str, version: int) -> tuple[str, str] | None:
    """读某一版草稿文件，返回 (元信息, 正文)。元信息整理成一行一项。"""
    p = rt_path(f"{get_settings().temp_dir}/draft_{thread_id}_v{version}.md")
    if not p.exists():
        return None
    head, _, body = p.read_text(encoding="utf-8").partition("\n---\n")
    to = subject = ""
    attachments: list[str] = []
    in_attachments = False
    for line in head.splitlines():
        line = line.strip()
        if line.startswith("- 收件人："):
            to, in_attachments = line[6:].strip(), False
        elif line.startswith("- 主题："):
            subject, in_attachments = line[5:].strip(), False
        elif line.startswith("- 附件："):
            in_attachments = True
        elif in_attachments and line.startswith("- "):
            attachments.append(line[2:].strip())
    meta = f"收件人：{to}\n主题：{subject}\n附件：{'、'.join(attachments) or '无'}"
    return meta, body.strip()


def _step_text(step: dict) -> str:
    name = TOOL_NAMES.get(step.get("tool"), step.get("tool") or "?")
    times = f" ×{step['count']}" if step.get("count", 1) > 1 else ""
    return f"{name}{times}（{step.get('ms', 0)} ms）"


def _tool_note(e: dict) -> str:
    return _step_text({"tool": e.get("tool"), "count": 1, "ms": e.get("latency_ms")}) if e.get("tool") != "save_draft" else ""


def _final_text(receipt: dict) -> str:
    status = receipt.get("status")
    layer = LAYER_NAMES.get(receipt.get("layer"), receipt.get("layer"))
    if status == "sent":
        transport = receipt.get("transport")
        how = {"smtp": "真实 SMTP", "sink": "落盘未外发（sink）"}.get(transport, "服务端已确认")
        if receipt.get("recovered"):
            return f"已发送。账本停在 pending，服务端核对确认这封信已经发出，没有重发（{how}）。"
        return f"已发送（{how}）。Message-ID {receipt.get('message_id', '')}"
    if status == "aborted":
        return f"已放弃。{receipt.get('reason', '')}".strip()
    if status == "refused":
        return f"已拒答，没有调用模型。原因：{receipt.get('reason', '')}"
    if status == "needs_clarification":
        return f"需要你补充信息后才能继续：{receipt.get('reason', '')}"
    if status == "failed":
        return f"流程终止（{layer}层）：{receipt.get('reason', '')}"
    return ""


def build(thread_id: str) -> dict:
    info = app.inspect(thread_id)
    if not info["exists"]:
        return {"exists": False, "thread": thread_id}
    data = app.replay(thread_id)
    values = info["snap"].values or {}
    req = values.get("request") or {}
    receipt = values.get("receipt") or {}
    gate = info["gate"]
    msgs: list[dict] = []

    # 1. 用户说了什么
    if values.get("intent") == "digest":
        msgs.append({"role": "user", "text": f"总结最近 {req.get('days', 7)} 天的收件箱"})
    elif req:
        lines = [req.get("text") or ""]
        if req.get("to"):
            lines.append(f"收件人：{req['to']}")
        if req.get("files"):
            lines.append("参考文件：" + "、".join(Path(f).name for f in req["files"]))
        if req.get("attach"):
            lines.append("随信附件：" + "、".join(Path(f).name for f in req["attach"]))
        msgs.append({"role": "user", "text": "\n".join(lines)})

    # 2. 按时间顺序过一遍审计事件
    version = 0
    first_draft_idx = None
    for e in data["audit"]:
        ev = e.get("event")
        if ev == "tool_call":
            if e.get("tool") == "save_draft" and e.get("status") == "ok":
                version += 1
                found = _draft_file(thread_id, version)
                if found:
                    if first_draft_idx is None:
                        first_draft_idx = len(msgs)
                    msgs.append({"role": "draft", "version": version, "head": found[0], "text": found[1]})
            elif e.get("status") == "ok":
                note = _tool_note(e)
                if note:
                    last = msgs[-1] if msgs else None
                    if last and last["role"] == "step" and last.get("tool") == e.get("tool"):
                        # 连续的同一种工具调用合并成一行：读取邮件 ×8（共 31 ms）
                        last["count"] += 1
                        last["ms"] += e.get("latency_ms") or 0
                        last["text"] = _step_text(last)
                    else:
                        msgs.append({"role": "step", "tool": e.get("tool"), "count": 1,
                                     "ms": e.get("latency_ms") or 0, "side": e.get("side_effect"),
                                     "text": _tool_note(e)})
            else:
                msgs.append({"role": "system", "kind": "warn",
                             "text": f"{TOOL_NAMES.get(e.get('tool'), e.get('tool'))}失败：{e.get('error', '')}"})
        elif ev == "review":
            if e.get("passed"):
                msgs.append({"role": "system", "kind": "ok", "text": "审校通过：要点覆盖、格式、附件都检查过了"})
            else:
                msgs.append({"role": "system", "kind": "warn",
                             "text": "审校未过，退回重写：" + "；".join(e.get("issues") or [])})
        elif ev == "approval_decided":
            d, c = e.get("decision"), e.get("comment") or ""
            text = {"send": "草稿通过，进入发送确认", "revise": f"要求修改：{c or '未填写意见'}",
                    "abort": "放弃这封邮件", "approve": "确认发送",
                    "reject": f"驳回发送：{c or '未填写意见'}"}.get(d, f"{d} {c}")
            msgs.append({"role": "human", "text": text})
        elif ev == "dedup":
            how = "服务端核对确认已发送，未重发" if e.get("recovered") else "返回首次结果，未重复执行"
            msgs.append({"role": "system", "kind": "ok", "text": f"幂等命中：{how}"})
        elif ev == "gate_blocked":
            msgs.append({"role": "system", "kind": "warn",
                         "text": f"网关拦下（{e.get('gate')}）：{e.get('tool') or ''} {e.get('detail') or ''}"})
        elif ev == "tool_retry":
            msgs.append({"role": "system", "kind": "warn",
                         "text": f"{TOOL_NAMES.get(e.get('tool'), e.get('tool'))}超时或临时故障，"
                                 f"{'重试中' if e.get('will_retry') else '不再重试'}"})
        elif ev == "parse_failed":
            msgs.append({"role": "system", "kind": "warn", "text": f"{e.get('node')} 的输出不是合法 JSON，给一次修复机会"})
        elif ev == "parse_repaired":
            msgs.append({"role": "system", "kind": "ok", "text": f"{e.get('node')} 第二次输出解析成功"})
        elif ev == "node_failed":
            msgs.append({"role": "system", "kind": "warn",
                         "text": f"{e.get('node')} 失败（{LAYER_NAMES.get(e.get('layer'), e.get('layer'))}层）：{e.get('error', '')}"})
        elif ev == "budget_exceeded":
            msgs.append({"role": "system", "kind": "warn",
                         "text": f"预算用尽（{e.get('reason')}）：已用 {e.get('used')}，上限 {e.get('limit')}"})
        elif ev == "refused":
            msgs.append({"role": "system", "kind": "warn", "text": "入口校验未通过：" + "；".join(e.get("detail") or [])})
        elif ev == "fault_injected":
            msgs.append({"role": "system", "kind": "warn", "text": f"崩溃注入：进程在这里被杀（{e.get('fault')}）"})
        elif ev == "attachments_dropped":
            msgs.append({"role": "system", "kind": "warn", "text": "丢掉了不在 Brief 清单里的附件：" + "、".join(e.get("files") or [])})

    # 3. 总结员的 Brief 卡片：放在第一版草稿之前
    brief = values.get("brief") or {}
    if brief and first_draft_idx is not None:
        msgs.insert(first_draft_idx, {"role": "brief", "brief": brief})

    # 4. 收件箱简报
    if receipt.get("status") == "digest_done" and receipt.get("output") and Path(receipt["output"]).exists():
        msgs.append({"role": "digest", "text": Path(receipt["output"]).read_text(encoding="utf-8")})

    # 5. 等待中的闸门：一张可操作的卡片
    draft = values.get("draft") or {}
    if gate == "draft_review" and draft:
        msgs.append({"role": "gate_draft", "draft": draft})
    elif gate:
        msgs.append({"role": "gate_send", "params": app.pending_send_params(info["snap"]),
                     "draft": draft})

    # 6. 结束语
    final = _final_text(receipt) if not gate and receipt.get("status") in TERMINAL else ""
    if final:
        msgs.append({"role": "final", "status": receipt.get("status"), "text": final})

    return {"exists": True, "thread": thread_id, "status": receipt.get("status", "running"),
            "status_name": STATUS_NAMES.get(receipt.get("status"), receipt.get("status")),
            "gate": gate, "gate_name": GATE_NAMES.get(gate, gate), "step": info["step"],
            "next": list(info["snap"].next or ()), "last_actor": info["last_actor"],
            "rounds": values.get("rounds", 0), "messages": msgs,
            "feedback": values.get("feedback") or {}, "metrics": data["metrics"]}
