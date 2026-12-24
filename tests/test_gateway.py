"""网关闸门：顺序、分层、审计。"""

import json

from email_agent import gateway, security
from email_agent.config import get_settings, rt_path
from email_agent.gateway import GatewayContext
from email_agent.security import DRAFT_WRITE, FILE_READ, MAIL_READ, MAIL_SEND
from helpers import outbox_files

TO = "someone@example.com"
SEND = {"to": TO, "subject": "报价说明", "body": "您好，报价单见附件。", "attachments": []}


def audit_events():
    return list(security.iter_audit("t-gw"))


def test_registry_has_seven_tools_and_send_needs_approval():
    assert set(gateway.REGISTRY) == {"read_local_file", "list_inbox", "read_email", "search_inbox",
                                     "verify_sent", "save_draft", "send_email"}
    assert gateway.REGISTRY["send_email"].needs_approval
    assert gateway.REGISTRY["send_email"].scope == MAIL_SEND
    assert gateway.REGISTRY["send_email"].max_retries == 0  # 写工具绝不自动重试
    assert all(not gateway.REGISTRY[n].needs_approval for n in gateway.READ_TOOLS)
    assert "send_email" not in gateway.READ_TOOLS
    assert all(f["function"]["name"] != "send_email" for f in gateway.build_tool_schemas())


def test_unknown_tool_is_route_layer():
    res = gateway.execute(GatewayContext("t-gw", {MAIL_READ}), "delete_everything", "{}")
    assert (res.status, res.gate, res.layer) == ("error", "routing", "route")


def test_bad_json_is_parse_layer():
    res = gateway.execute(GatewayContext("t-gw", {MAIL_READ}), "list_inbox", "{not json")
    assert (res.status, res.gate, res.layer) == ("error", "dec", "parse")


def test_schema_violation_is_param_layer():
    res = gateway.execute(GatewayContext("t-gw", {MAIL_READ}), "list_inbox", {"days": 999})
    assert (res.status, res.layer) == ("error", "param")
    assert "days" in res.message


def test_agent_session_never_holds_send_scope(rt):
    scopes = security.session_scopes({"files": ["uploads/报价单.xlsx"]})
    assert scopes == {MAIL_READ, FILE_READ}
    assert MAIL_SEND not in scopes and DRAFT_WRITE not in scopes


def test_send_email_blocked_by_scope_without_approval_record(rt):
    res = gateway.execute(GatewayContext("t-gw", security.session_scopes({})), "send_email", SEND)
    assert (res.status, res.gate) == ("blocked", "scope")
    assert outbox_files() == []


def test_send_email_blocked_without_approval_even_with_scope(rt):
    res = gateway.execute(GatewayContext("t-gw", {MAIL_SEND}), "send_email", SEND)
    assert (res.status, res.gate) == ("blocked", "approval")
    assert outbox_files() == []


def test_approved_send_executes_once_then_returns_cached(rt):
    key = gateway.send_key_for("t-gw", SEND)
    rt.store.approval_record("t-gw", "send", "approve", "", dedup_key=key, params=SEND)
    first = gateway.execute(GatewayContext("t-gw", {MAIL_SEND}), "send_email", SEND)
    assert first.ok and first.data["status"] == "sent" and first.data["transport"] == "sink"
    assert len(outbox_files()) == 1
    second = gateway.execute(GatewayContext("t-gw", {MAIL_SEND}), "send_email", SEND)
    assert second.ok and second.cached
    assert second.data["message_id"] == first.data["message_id"]
    assert len(outbox_files()) == 1  # 重复调用返回首次结果，不产生第二次副作用
    assert any(e["event"] == "dedup" and e.get("key") == key for e in audit_events())


def test_file_outside_allowlist_is_blocked(tmp_path):
    outside = tmp_path.parent / "outside-allowlist.txt"  # conftest 只放行了 tmp_path 本身
    outside.write_text("不该被读到", encoding="utf-8")
    res = gateway.execute(GatewayContext("t-gw", {FILE_READ}), "read_local_file", {"path": str(outside)})
    assert (res.status, res.gate) == ("blocked", "path")


def test_secrets_file_and_traversal_are_blocked():
    ctx = GatewayContext("t-gw", {FILE_READ})
    assert gateway.execute(ctx, "read_local_file", {"path": ".env"}).gate == "path"
    assert gateway.execute(ctx, "read_local_file", {"path": "uploads/../.env"}).gate == "path"


def test_missing_file_is_param_layer():
    res = gateway.execute(GatewayContext("t-gw", {FILE_READ}), "read_local_file",
                          {"path": "uploads/不存在的文件.xlsx"})
    assert (res.status, res.layer) == ("error", "param")


def test_audit_file_is_one_json_per_line_with_thread(rt):
    gateway.execute(GatewayContext("t-gw", {MAIL_READ}), "list_inbox", {})
    lines = rt_path(f"{get_settings().logs_dir}/audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert lines
    for line in lines:
        rec = json.loads(line)
        assert {"ts", "event", "thread"} <= set(rec)


def test_defaults_are_part_of_canonical_args():
    a = gateway.canonical_args(gateway.REGISTRY["list_inbox"], {})[0]
    b = gateway.canonical_args(gateway.REGISTRY["list_inbox"], {"days": 7, "limit": 20, "unread_only": False})[0]
    assert a == b  # 空参数与显式默认值算出同一个去重键
