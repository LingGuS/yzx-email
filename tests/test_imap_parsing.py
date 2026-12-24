"""IMAP 响应解析：按 imaplib 真实的返回结构来测（每封邮件一个 (元信息, 字节) 元组，中间夹着 b')'）。

样例邮箱走的是另一条代码路径，覆盖不到这里；真机上出过"邮件头全空、读正文报不存在"的问题。
"""

from email.message import EmailMessage

from email_agent import tools_mail


def _eml(uid: int, subject: str, body: str, flags: str = "\\Seen") -> bytes:
    msg = EmailMessage()
    msg["From"] = f"发件人{uid} <s{uid}@example.com>"
    msg["To"] = "me@example.com"
    msg["Subject"] = subject
    msg["Date"] = f"Sat, 19 Dec 2026 10:0{uid % 10}:00 +0800"
    msg["Message-ID"] = f"<{uid}@x>"
    msg.set_content(body, charset="utf-8")
    return msg.as_bytes()


class FakeIMAP:
    """只实现 ImapMailbox 用到的那几个方法，返回结构照 imaplib 的样子。"""

    def __init__(self, messages: dict[int, bytes], sent: dict[int, bytes] | None = None):
        self.messages, self.sent, self.selected = messages, sent or {}, "INBOX"

    def select(self, box, readonly=False):
        self.selected = box
        return ("OK", [str(len(self.messages if box == "INBOX" else self.sent)).encode()])

    def list(self):
        return ("OK", [b'(\\HasNoChildren) "/" "Sent Messages"', b'(\\HasNoChildren) "/" "INBOX"'])

    def uid(self, cmd, *args):
        box = self.messages if self.selected == "INBOX" else self.sent
        if cmd == "SEARCH":
            if args and args[0] == "HEADER":  # QQ 会改写 Message-ID：按原 ID 查不到
                return ("OK", [b""])
            return ("OK", [b" ".join(str(u).encode() for u in sorted(box))])
        assert cmd == "FETCH"
        uids = [int(x) for x in args[0].split(",")]
        out = []
        for u in uids:
            if u not in box:  # 真实服务器对不存在的 uid 返回 OK 但不带数据
                continue
            raw = box[u]
            body = raw if "BODY.PEEK[]" in args[1] else raw.split(b"\r\n\r\n", 1)[0] + b"\r\n"
            out.append((f"{u} (UID {u} FLAGS (\\Seen) BODY[...] {{{len(body)}}}".encode(), body))
            out.append(b")")
        return ("OK", out)

    def logout(self):
        return ("BYE", [b""])


def _use(monkeypatch, messages, sent=None):
    from email_agent import runtime

    monkeypatch.setenv("MAIL_MODE", "imap")  # 默认夹具是 fixture 模式，这里要走到真实 IMAP 的代码路径
    monkeypatch.setenv("MAIL_USER", "me@example.com")
    monkeypatch.setenv("MAIL_AUTH_CODE", "x")
    runtime.reset_runtime()
    monkeypatch.setattr(tools_mail.ImapMailbox, "_connect", lambda self: FakeIMAP(messages, sent))


def test_list_inbox_parses_headers_and_uids(monkeypatch):
    _use(monkeypatch, {5: _eml(5, "第一封", "正文五"), 7: _eml(7, "第二封", "正文七")})
    data = tools_mail.list_inbox(7, 20)
    assert data["total"] == 2
    subjects = [(e["uid"], e["subject"], e["from"]) for e in data["emails"]]
    assert subjects[0][0] == "7"  # 日期更晚的排前面
    assert {s[1] for s in subjects} == {"第一封", "第二封"}
    assert all("s" in s[2] and "@example.com" in s[2] for s in subjects)


def test_read_email_extracts_body_from_tuple_response(monkeypatch):
    _use(monkeypatch, {9: _eml(9, "报价单确认", "您好，请把报价单发我。")})
    mail = tools_mail.read_email("9")
    assert "请把报价单发我" in mail["body"] and mail["subject"] == "报价单确认"
    try:
        tools_mail.read_email("404")
        raise AssertionError("应当报业务错误")
    except tools_mail.ToolBusinessError as e:
        assert "404" in str(e)


def test_search_filters_locally_on_subject_and_sender(monkeypatch):
    _use(monkeypatch, {1: _eml(1, "报价单确认", "a"), 2: _eml(2, "周报提醒", "b")})
    hit = tools_mail.search_inbox("报价")
    assert [e["uid"] for e in hit["emails"]] == ["1"]
    assert tools_mail.search_inbox(**{"from": "s2@example.com"})["emails"][0]["uid"] == "2"


def test_verify_sent_matches_dedup_key_header_when_message_id_is_rewritten(monkeypatch):
    key = "a" * 64
    msg, _ = tools_mail.build_message(key, "x@example.com", "主题", "正文", [])
    sent = {1: msg.as_bytes().replace(  # 模拟 QQ：改写 Message-ID，保留自定义头
        f"<{key[:24]}@{tools_mail.MESSAGE_ID_DOMAIN}>".encode(), b"<tencent_ABC@qq.com>")}
    _use(monkeypatch, {}, sent)
    res = tools_mail.verify_sent(key)
    assert res["found"] is True and res["matched_by"] == "dedup-key-header"
    assert tools_mail.verify_sent("b" * 64)["found"] is False
