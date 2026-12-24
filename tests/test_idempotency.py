"""幂等：去重键、账本状态、服务端二次确认。"""

from email_agent import gateway, security, tools_mail
from email_agent.config import get_settings, rt_path
from email_agent.gateway import GatewayContext
from email_agent.security import MAIL_SEND
from helpers import outbox_files

SEND = {"to": "a@example.com", "subject": "主题", "body": "正文", "attachments": []}


def _approve(rt, thread, args):
    key = gateway.send_key_for(thread, args)
    rt.store.approval_record(thread, "send", "approve", "", dedup_key=key, params=args)
    return key


def test_dedup_key_depends_on_thread_tool_and_args():
    k1 = security.idem_key("t1", "send_email", SEND)
    k2 = security.idem_key("t2", "send_email", SEND)
    k3 = security.idem_key("t1", "send_email", {**SEND, "subject": "另一个主题"})
    k4 = security.idem_key("t1", "save_draft", SEND)
    assert len({k1, k2, k3, k4}) == 4
    assert security.idem_key("t1", "send_email", SEND) == k1  # 规范化后稳定


def test_ledger_goes_pending_then_done(rt):
    key = _approve(rt, "t-idem", SEND)
    assert rt.store.ledger_get(key) is None
    gateway.execute(GatewayContext("t-idem", {MAIL_SEND}), "send_email", SEND)
    row = rt.store.ledger_get(key)
    assert row["status"] == "done" and row["tool"] == "send_email"
    assert row["result_json"]


def test_pending_with_server_confirmation_recovers_without_resend(rt):
    """模拟"发送成功、账本提交前进程被杀"：账本停在 pending，但服务端（outbox）已有这封信。"""
    key = _approve(rt, "t-crash", SEND)
    assert rt.store.ledger_reserve(key, "t-crash", "send_email", "{}")
    msg, _ = tools_mail.build_message(key, **SEND)
    box = rt_path(get_settings().outbox_dir)
    box.mkdir(parents=True, exist_ok=True)
    (box / "crashed.eml").write_bytes(msg.as_bytes())
    assert len(outbox_files()) == 1

    res = gateway.execute(GatewayContext("t-crash", {MAIL_SEND}), "send_email", SEND)
    assert res.ok and res.cached and res.data["recovered"] is True
    assert res.data["status"] == "sent"
    assert len(outbox_files()) == 1  # 没有第二次副作用
    assert rt.store.ledger_get(key)["status"] == "done"
    assert any(e["event"] == "dedup" and e.get("recovered") for e in security.iter_audit("t-crash"))


def test_pending_without_server_confirmation_stops_safely(rt):
    """账本是 pending 但服务端查不到：状态不明，停下来交给人，不盲目重发。"""
    key = _approve(rt, "t-unknown", SEND)
    rt.store.ledger_reserve(key, "t-unknown", "send_email", "{}")
    res = gateway.execute(GatewayContext("t-unknown", {MAIL_SEND}), "send_email", SEND)
    assert res.status == "error" and res.layer == "exec"
    assert "状态不明" in res.message
    res2 = gateway.execute(GatewayContext("t-unknown", {MAIL_SEND}), "send_email", SEND)
    assert res2.ok and not res2.cached  # 账本已标 failed，这一次才真正执行


def test_read_results_are_cached_per_thread(rt):
    ctx = GatewayContext("t-read", {security.MAIL_READ})
    a = gateway.execute(ctx, "list_inbox", {"limit": 3})
    b = gateway.execute(ctx, "list_inbox", {"limit": 3})
    assert a.ok and b.ok and b.cached
    assert a.data == b.data


def test_message_id_is_deterministic():
    k = security.idem_key("t", "send_email", SEND)
    mid = tools_mail.message_id_for(k)
    assert mid == tools_mail.message_id_for(k)
    assert mid.startswith("<") and mid.endswith(f"@{tools_mail.MESSAGE_ID_DOMAIN}>")
