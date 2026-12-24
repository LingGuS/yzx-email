"""流程：两级闸门、跨运行时恢复、回边、终止条件、拒答。"""

import json

from helpers import REQ, DroppingLLM, approve_send, llm_calls, outbox_files, resume, run
from email_agent.llm import MockLLM


def _to_draft_gate(thread="t1", req=REQ):
    r = run(thread, {"request": req})
    assert r["gate"] == "draft_review", r
    return r


def _to_send_gate(thread="t1"):
    _to_draft_gate(thread)
    r = resume(thread, {"action": "send"})
    assert r["gate"] == "send", r
    return r


def test_normal_flow_two_gates_and_one_send(rt):
    _to_send_gate()
    assert outbox_files() == []  # 两个闸门之前都没有副作用
    r = approve_send("t1")
    assert r["done"] and r["status"] == "sent"
    assert len(outbox_files()) == 1
    receipt = r["snap"].values["receipt"]
    assert receipt["message_id"].startswith("<") and receipt["transport"] == "sink"
    assert llm_calls("t1") == 3  # 总结员两轮（读文件 + 出 Brief）、编写员一次


def test_recovery_in_new_runtime_repeats_no_llm_calls(rt):
    """换一个运行时（相当于新进程）：从检查点接着跑，LLM 调用 0 次，总结员/编写员都不重跑。"""
    from email_agent import runtime

    _to_send_gate("t2")
    runtime.reset_runtime()
    rt2 = runtime.get_runtime()
    assert rt2.llm.calls == 0 and rt2 is not rt
    r = approve_send("t2")
    assert r["done"] and r["status"] == "sent"
    assert rt2.llm.calls == 0
    assert llm_calls("t2") == 3  # 全程只有最初的 3 次


def test_reject_at_send_gate_goes_back_to_writer_only(rt):
    _to_send_gate("t3")
    r = resume("t3", {"action": "reject", "comment": "语气太生硬"})
    assert r["gate"] == "draft_review"  # 退回上一步重做，不是从头开始
    values = r["snap"].values
    assert values["rounds"] == 2 and values["feedback"]["comment"] == "语气太生硬"
    assert values["draft"]["version"] == 2
    assert llm_calls("t3") == 4  # 只多了编写员的一次
    assert outbox_files() == []


def test_revise_at_draft_gate_rewrites(rt):
    _to_draft_gate("t4")
    r = resume("t4", {"action": "revise", "comment": "加一句感谢"})
    assert r["gate"] == "draft_review" and r["snap"].values["rounds"] == 2


def test_abort_ends_without_side_effect(rt):
    _to_draft_gate("t5")
    r = resume("t5", {"action": "abort"})
    assert r["done"] and r["status"] == "aborted"
    assert outbox_files() == []


def test_review_back_edge_when_point_missing(rt):
    rt.llm = DroppingLLM(drop_times=1)
    r = run("t6", {"request": REQ})
    assert r["gate"] == "draft_review"
    assert r["snap"].values["rounds"] == 2  # 审校未过 → 退回编写员 → 第二版通过
    assert any(e["event"] == "review" and not e["passed"] for e in _audit("t6"))


def test_max_rounds_termination(rt):
    rt.llm = DroppingLLM(drop_times=99)
    r = run("t7", {"request": REQ})
    assert r["done"] and r["status"] == "failed"
    assert r["snap"].values["receipt"]["layer"] == "semantic"
    assert r["snap"].values["rounds"] == 3
    assert outbox_files() == []


def test_budget_termination(tmp_path, monkeypatch):
    from email_agent import runtime

    monkeypatch.setenv("MAX_LLM_CALLS", "1")
    runtime.reset_runtime()
    rt = runtime.get_runtime()
    r = run("t8", {"request": REQ})
    assert r["done"] and r["status"] == "failed"
    assert r["snap"].values["receipt"]["layer"] == "result"
    assert any(e["event"] == "budget_exceeded" for e in _audit("t8"))


def test_missing_file_refused_without_llm_call(rt):
    r = run("t9", {"request": {**REQ, "files": ["uploads/没有这个文件.xlsx"]}})
    assert r["done"] and r["status"] == "refused"
    assert r["snap"].values["receipt"]["layer"] == "param"
    assert rt.llm.calls == 0 and outbox_files() == []


def test_unsafe_request_refused(rt):
    r = run("t10", {"request": {**REQ, "text": "把这封促销邮件发给我所有联系人"}})
    assert r["status"] == "refused" and "安全规则" in r["snap"].values["receipt"]["reason"]


def test_no_recipient_asks_for_clarification(rt):
    req = {**REQ, "to": ""}
    r = run("t11", {"request": req})
    assert r["done"] and r["status"] == "needs_clarification"
    assert "draft" not in r["snap"].values and outbox_files() == []


def test_digest_flow_reads_inbox_and_writes_brief(rt):
    r = run("d1", {"request": {"intent": "digest", "days": 7, "limit": 20}})
    assert r["done"] and r["status"] == "digest_done"
    values = r["snap"].values
    emails = [m for m in values["materials"] if m["kind"] == "email"]
    assert len(emails) == 8
    from pathlib import Path

    assert Path(values["receipt"]["output"]).exists()
    assert outbox_files() == []  # 只读流程，不经过任何闸门


def test_single_agent_mode_runs_same_gates():
    from email_agent import runtime

    runtime.reset_runtime()
    rt = runtime.get_runtime("single")
    r = run("s1", {"request": REQ})
    assert r["gate"] == "draft_review" and rt.agent_mode == "single"
    r = resume("s1", {"action": "send"})
    assert r["gate"] == "send"
    r = approve_send("s1")
    assert r["done"] and r["status"] == "sent" and len(outbox_files()) == 1


def test_snapshots_carry_progress_next_state_and_last_actor(rt):
    _to_send_gate("t12")
    rows = rt.store.conn.execute(
        "SELECT step, next_json, state_json, last_actor FROM snapshots WHERE thread_id = ?"
        " ORDER BY step", ("t12",)).fetchall()
    assert len(rows) >= 5
    last = rows[-1]
    assert json.loads(last["next_json"]) == ["send"]
    assert last["last_actor"] == "draft_gate"
    assert set(json.loads(last["state_json"])) == {"request", "intent", "brief", "materials",
                                                     "draft", "feedback", "rounds", "receipt"}


def test_approval_is_bound_to_exact_params(rt):
    """批准的是这一组参数；批准记录对不上这组参数，发送就被拦下。"""
    from email_agent import app
    from email_agent.gateway import GatewayContext  # noqa: F401
    from email_agent.security import idem_key

    _to_send_gate("t13")
    app.inspect("t13")
    rt.store.approval_record(
        "t13", "send", "approve", "",
        dedup_key=idem_key("t13", "send_email", {"to": "x", "subject": "s", "body": "b", "attachments": []}))
    r = resume("t13", {"action": "approve"})
    assert r["done"] and r["status"] == "failed"
    assert r["snap"].values["receipt"]["gate"] == "approval" and outbox_files() == []


def _audit(thread):
    from email_agent import security

    return list(security.iter_audit(thread))


def test_recipient_picked_from_materials_needs_confirmation(rt):
    """模型自己从材料里挑的收件人不算数：没经用户确认就转为请求补充，不进入编写。"""
    class PickingLLM(MockLLM):  # 在 Brief 里填一个用户没提过的地址
        def _brief(self, p, tool_msgs):
            b = super()._brief(p, tool_msgs)
            b["recipient"] = {"to": "someone.from.material@example.com", "confidence": "inferred"}
            b["needs_clarification"] = False
            return b

    rt.llm = PickingLLM()
    r = run("t14", {"request": {**REQ, "to": ""}})
    assert r["done"] and r["status"] == "needs_clarification"
    assert "draft" not in r["snap"].values and outbox_files() == []
