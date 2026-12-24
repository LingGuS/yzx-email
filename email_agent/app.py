"""流程驱动：推进图、落快照、处理闸门、查询状态。CLI 与评估脚本都调用这里。

检查点负责"从哪继续"（LangGraph SqliteSaver），快照表负责"看得见"：
每个超步结束后写一行 {进度, 下一个节点, 完整状态, 上一步是谁}。
"""

import time
import uuid

from langgraph.types import Command

from email_agent import gateway, metrics, security
from email_agent.runtime import get_runtime


def new_thread_id(prefix: str = "t") -> str:
    return f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def config_for(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 80}


def _gate_name(snap, interrupt_value=None) -> str | None:
    """线程此刻停在哪个闸门：节点内部 interrupt() 等人，或 interrupt_before 停在 send 之前。"""
    if isinstance(interrupt_value, dict) and interrupt_value.get("gate"):
        return interrupt_value["gate"]
    for t in getattr(snap, "tasks", []) or []:
        if getattr(t, "interrupts", None):
            v = t.interrupts[0].value
            if isinstance(v, dict) and v.get("gate"):
                return v["gate"]
            return "interrupt"
    if tuple(snap.next or ()) == ("send",):
        return "send"  # interrupt_before：停在发送节点之前
    return None


def inspect(thread_id: str) -> dict:
    """不推进，只看：线程在哪、等什么决定。"""
    rt = get_runtime()
    cfg = config_for(thread_id)
    snap = rt.graph.get_state(cfg)
    if not snap.values and not snap.next:
        return {"exists": False, "snap": snap}
    return {"exists": True, "snap": snap, "gate": _gate_name(snap), "payload": None,
            "step": rt.store.snapshot_last_step(thread_id),
            "last_actor": _last_actor(rt, thread_id)}


def _last_actor(rt, thread_id: str) -> str:
    snaps = rt.store.snapshot_list(thread_id)
    return snaps[-1]["last_actor"] if snaps else "-"


def _mirror_checkpoints(rt, thread_id: str, cfg) -> None:
    """把 LangGraph 这一轮新落盘的检查点镜像进快照表。

    检查点才是"每步落盘"的真正来源（框架在每个超步结束后写）；快照表把它投影成人能读的
    四项：进度（超步号）、下一个节点、完整状态、上一步是谁（父检查点里排队的那些节点）。
    """
    history = list(rt.graph.get_state_history(cfg))  # 新 → 旧
    if not history:
        return
    by_id = {s.config["configurable"]["checkpoint_id"]: s for s in history}
    last = rt.store.snapshot_last_step(thread_id)
    fresh = [s for s in reversed(history) if int(s.metadata.get("step", -1)) > last]  # 旧 → 新
    for s in fresh:
        step = int(s.metadata.get("step", -1))
        parent_cfg = s.parent_config or {}
        parent = by_id.get((parent_cfg.get("configurable") or {}).get("checkpoint_id"))
        actor = ",".join(parent.next) if parent is not None else "input"
        rt.store.snapshot_save(thread_id, step, list(s.next or ()), s.values, actor,
                               _gate_name(s))
        security.audit("checkpoint_saved", step=step, next=list(s.next or ()), last_actor=actor)


def advance(thread_id: str, payload=None) -> dict:
    """推进到下一个闸门或结束，然后把新检查点镜像成快照。payload 为 None 表示从检查点继续。"""
    rt = get_runtime()
    cfg = config_for(thread_id)
    security.bind_thread(thread_id)
    interrupt_value = None
    stream = rt.graph.stream(payload, cfg, stream_mode="updates")
    for chunk in stream:
        if "__interrupt__" in chunk:
            intrs = tuple(chunk["__interrupt__"] or ())
            if intrs:  # 恢复后框架会发一个空的中断事件，没有新中断
                interrupt_value = getattr(intrs[0], "value", intrs[0])
    _mirror_checkpoints(rt, thread_id, cfg)
    snap = rt.graph.get_state(cfg)
    return {"snap": snap, "gate": _gate_name(snap, interrupt_value), "payload": interrupt_value}


def pending_send_params(snap) -> dict:
    """停在发送前时，人要看并批准的结构化参数。"""
    return gateway.send_args_for((snap.values or {}).get("draft") or {})


SEND_GATES = ("send", "send_approval")


def _record_decision(thread_id: str, gate: str, decision: dict, snap) -> None:
    """人做了决定：先记账（审批表 + 审计），流程稍后带着这个决定恢复。"""
    rt = get_runtime()
    security.bind_thread(thread_id)  # 这条审计必须挂在对应线程上，回放里才看得到"人工决定"
    is_send = gate in SEND_GATES
    key = gateway.send_key_for(thread_id, snap.values.get("draft") or {}) if is_send else None
    params = pending_send_params(snap) if is_send else None
    rt.store.approval_record(thread_id, "send" if is_send else gate, decision.get("action", ""),
                             decision.get("comment", ""), dedup_key=key, params=params)
    security.audit("approval_decided", gate="send" if is_send else gate, decision=decision.get("action"),
                   comment=decision.get("comment", ""), key=key)


def run_thread(thread_id: str, initial=None, decide=None) -> dict:
    """推进一个线程直到结束。

    initial：首次运行传初始状态；恢复时传 Command(resume=决定)；传 None 则从检查点继续。
    decide(gate, payload, snap)：遇到闸门时调用，返回决定 dict；返回 None 表示停下等人。
    """
    metrics.record_run(thread_id, "start" if initial is not None and not isinstance(initial, Command)
                       else "resume")
    payload = initial
    while True:
        try:
            out = advance(thread_id, payload)
        except Exception as e:  # 节点里的未预料异常：留审计，不静默
            security.audit("run_crashed", error=f"{type(e).__name__}: {e}")
            metrics.record_run(thread_id, "end", status="crashed")
            return {"done": True, "status": "crashed", "error": f"{type(e).__name__}: {e}",
                    "snap": None}
        payload = None
        gate = out["gate"]
        if gate is None:
            status = (out["snap"].values.get("receipt") or {}).get("status", "unknown")
            metrics.record_run(thread_id, "end", status=status)
            return {"done": True, "status": status, "snap": out["snap"]}
        metrics.record_run(thread_id, "gate", gate=gate)
        decision = decide(gate, out["payload"], out["snap"]) if decide else None
        if decision is None:
            metrics.record_run(thread_id, "paused", gate=gate)
            return {"done": False, "gate": gate, "snap": out["snap"], "payload": out["payload"]}
        _record_decision(thread_id, gate, decision, out["snap"])
        payload = Command(resume=decision)


# ---------------------------------------------------------------------------
# 查询类命令
# ---------------------------------------------------------------------------

def replay(thread_id: str) -> dict:
    rt = get_runtime()
    return {"snapshots": rt.store.snapshot_list(thread_id),
            "audit": list(security.iter_audit(thread_id)),
            "approvals": rt.store.approval_list(thread_id),
            "metrics": metrics.thread_summary(thread_id)}


def cost(thread_id: str | None = None) -> dict:
    if thread_id:
        recs = list(metrics.iter_records(thread_id))
        return {"threads": {thread_id: metrics.summarize(recs)} if recs else {}}
    out = {}
    for t in metrics.all_threads():
        out[t] = metrics.thread_summary(t)
    return {"threads": out}


def export_graph(path) -> str:
    from email_agent.graph import mermaid
    text = mermaid(get_runtime().graph)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return text


def check_mail() -> dict:
    """邮箱连接自检：只登录和读，不发送。"""
    from email_agent.tools_mail import self_check

    return self_check()
