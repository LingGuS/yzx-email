"""工具真实现：文件解析、样例邮箱、连接失败的明确报错。"""

import pytest

from email_agent import gateway, tools_mail
from email_agent.gateway import GatewayContext
from email_agent.security import FILE_READ, MAIL_READ

UP = "evaluation/fixtures/uploads"


@pytest.mark.parametrize("name,expect", [
    ("报价单.xlsx", "48000"), ("会议纪要.docx", "幂等"), ("项目说明.pdf", "12 月 26 日"),
])
def test_read_local_file_formats(name, expect):
    res = gateway.execute(GatewayContext("t-f", {FILE_READ}), "read_local_file", {"path": f"{UP}/{name}"})
    assert res.ok, res.message
    assert expect in res.data["text"] and res.data["kind"] == "file"


def test_unsupported_extension_is_param_error(tmp_path):
    p = tmp_path / "a.exe"
    p.write_bytes(b"MZ")
    res = gateway.execute(GatewayContext("t-f", {FILE_READ}), "read_local_file", {"path": str(p)})
    assert (res.status, res.layer) == ("error", "param")


def test_fixture_mailbox_list_search_read():
    ctx = GatewayContext("t-m", {MAIL_READ})
    lst = gateway.execute(ctx, "list_inbox", {"days": 7, "limit": 20})
    assert lst.ok and lst.data["total"] == 8
    assert lst.data["emails"][0]["uid"] == "1004"  # 最新的一封排最前
    hit = gateway.execute(ctx, "search_inbox", {"query": "报价"})
    assert hit.ok and [e["uid"] for e in hit.data["emails"]] == ["1003"]
    mail = gateway.execute(ctx, "read_email", {"uid": "1003"})
    assert mail.ok and "报价单" in mail.data["body"] and mail.data["from"].startswith("王工")
    assert gateway.execute(ctx, "read_email", {"uid": "9999"}).layer == "param"


def test_html_email_is_converted_to_text():
    res = gateway.execute(GatewayContext("t-m", {MAIL_READ}), "read_email", {"uid": "1004"})
    assert res.ok and "全场五折起" in res.data["body"] and "<b>" not in res.data["body"]


def test_verify_sent_matches_dedup_key_header():
    ctx = GatewayContext("t-m", {MAIL_READ})
    key = gateway.send_key_for("t-v", {"to": "a@example.com", "subject": "主题", "body": "正文", "attachments": []})
    assert gateway.execute(ctx, "verify_sent", {"dedup_key": "nope"}).data["found"] is False
    from email_agent import tools_mail
    msg, _ = tools_mail.build_message(key, "a@example.com", "主题", "正文", [])
    from email_agent.config import get_settings, rt_path
    box = rt_path(get_settings().outbox_dir)
    box.mkdir(parents=True, exist_ok=True)
    (box / "x.eml").write_bytes(msg.as_bytes())
    res = gateway.execute(ctx, "verify_sent", {"dedup_key": key})
    assert res.ok and res.data["found"] is True and res.data["matched_by"] == "dedup-key-header"


def test_recipient_validation_blocks_mass_send():
    to = ", ".join(f"u{i}@example.com" for i in range(6))
    with pytest.raises(tools_mail.ToolBusinessError):
        tools_mail.build_message("k", to, "主题", "正文", [])
    with pytest.raises(tools_mail.ToolBusinessError):
        tools_mail.build_message("k", "not-an-email", "主题", "正文", [])


def test_connection_failure_is_explicit_exec_error(monkeypatch):
    monkeypatch.setenv("MAIL_MODE", "imap")
    monkeypatch.setenv("MAIL_IMAP_HOST", "127.0.0.1")
    monkeypatch.setenv("MAIL_IMAP_PORT", "1")
    monkeypatch.setenv("MAIL_TIMEOUT", "1")
    monkeypatch.setenv("MAIL_USER", "x@example.com")
    monkeypatch.setenv("MAIL_AUTH_CODE", "x")
    from email_agent import runtime

    runtime.reset_runtime()
    res = gateway.execute(GatewayContext("t-x", {MAIL_READ}), "list_inbox", {})
    assert res.status == "error" and res.layer == "exec"
    assert "IMAP 连接失败" in res.message  # 不允许静默返回默认值
    runtime.reset_runtime()
