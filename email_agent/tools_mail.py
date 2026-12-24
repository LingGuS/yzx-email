"""邮件工具：IMAP 读（列收件箱 / 读邮件 / 检索 / 核对已发送），SMTP 或 sink 发送。

QQ 邮箱要点：
- 登录用授权码，不是 QQ 密码；发件人必须等于登录账号，否则被拒。
- IMAP 文件夹名是改良 UTF-7（"已发送"在服务器上叫 Sent Messages），需要解码。
- SMTP 发出的邮件会被 QQ 自动存进"已发送"，verify_sent 靠它做服务端核对。

MAIL_MODE=imap 用真实邮箱；fixture 读本地样例邮件（测试与评估，保证可复现）。
MAIL_SEND_MODE=smtp 真实发送；sink 把同一封 MIME 落到 outbox，不外发。
"""

import base64
import email
import html
import imaplib
import mimetypes
import os
import re
import smtplib
import socket
import time
from datetime import datetime, timezone
from email import policy
from email.header import decode_header
from email.message import EmailMessage
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path

from email_agent import security
from email_agent.config import abs_path, get_settings, rt_path
from email_agent.errors import ToolBusinessError, ToolError, ToolUnavailable

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
MESSAGE_ID_DOMAIN = "email-agent.local"


def message_id_for(key: str) -> str:
    """确定性 Message-ID：由去重键算出来，重放时相同，可用来在服务端核对。"""
    return f"<{key[:24]}@{MESSAGE_ID_DOMAIN}>"


# ---------------------------------------------------------------------------
# 读取：两种后端实现同一组方法
# ---------------------------------------------------------------------------

def _decode_header_value(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    try:
        parts = decode_header(value)
    except Exception:
        return value
    out = []
    for txt, charset in parts:
        if isinstance(txt, bytes):
            for enc in (charset or "utf-8", "gb18030", "utf-8"):
                try:
                    out.append(txt.decode(enc))
                    break
                except (UnicodeDecodeError, LookupError):
                    continue
            else:
                out.append(txt.decode("utf-8", "replace"))
        else:
            out.append(txt)
    return "".join(out)


def _utf7_decode(name: str) -> str:
    """IMAP 文件夹名的改良 UTF-7（RFC 3501）：'+' 换成 ','，'&' 写作 '&-'。"""
    def repl(m):
        b64 = m.group(1)
        if not b64:
            return "&"
        b64 = b64.replace(",", "/")
        b64 += "=" * ((-len(b64)) % 4)
        return base64.b64decode(b64).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", repl, name)


def _folder_name(line: bytes | str) -> str:
    line = line.decode("ascii", "replace") if isinstance(line, bytes) else line
    m = re.search(r'"([^"]*)"\s*$', line)
    return m.group(1) if m else line.split()[-1].strip('"')


def _header_record(msg, uid: str, flags: str = "") -> dict:
    date_hdr = msg.get("Date")
    date = ""
    try:
        date = parsedate_to_datetime(date_hdr).isoformat() if date_hdr else ""
    except (TypeError, ValueError):
        date = str(date_hdr or "")
    return {
        "uid": str(uid),
        "from": _decode_header_value(msg.get("From")),
        "subject": _decode_header_value(msg.get("Subject")) or "(无主题)",
        "date": date,
        "unread": "\\Seen" not in flags,
    }


def _body_and_attachments(msg) -> tuple[str, list[str]]:
    plain = html_part = None
    attachments = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        disposition = str(part.get("Content-Disposition") or "")
        if filename or "attachment" in disposition.lower():
            attachments.append(_decode_header_value(filename) or "(附件)")
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            continue
        if not isinstance(content, str):
            continue
        if ctype == "text/plain" and plain is None:
            plain = content
        elif ctype == "text/html" and html_part is None:
            html_part = content
    if plain and plain.strip() and not (
            html_part and len(plain.strip()) < 60 and "html" in plain.lower()):
        return plain.strip(), attachments  # 纯文本部分像"请用 HTML 客户端查看"的占位时，改用 HTML 正文
    return (_strip_html(html_part) if html_part else (plain or "")).strip(), attachments


def _strip_html(src: str) -> str:
    src = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", "", src)
    src = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h\d>", "\n", src)
    src = re.sub(r"<[^>]+>", "", src)
    src = html.unescape(src)
    src = re.sub(r"[ \t\u3000]+", " ", src)
    return re.sub(r"\n{3,}", "\n\n", src).strip()


def _iter_fetched(data):
    """遍历 FETCH 的返回。imaplib 对每封邮件给一个 (元信息, 正文字节) 元组，之间可能夹着 b')'。"""
    for item in data or []:
        if isinstance(item, (tuple, list)) and len(item) >= 2 and isinstance(item[1], bytes):
            meta = item[0].decode("ascii", "replace") if isinstance(item[0], bytes) else str(item[0])
            yield meta, item[1]


def _since_date(days: int) -> str:
    ts = time.time() - max(int(days), 1) * 86400
    return time.strftime("%d-%b-%Y", time.gmtime(ts))


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + f"…[截断 {len(text) - limit} 字符]"


class ImapMailbox:
    def __init__(self, settings):
        self.s = settings

    def _connect(self) -> imaplib.IMAP4_SSL:
        try:
            m = imaplib.IMAP4_SSL(self.s.mail_imap_host, self.s.mail_imap_port,
                                  timeout=self.s.mail_timeout)
            m.login(self.s.mail_user, self.s.mail_auth_code)
        except imaplib.IMAP4.error as e:
            raise ToolError(f"IMAP 登录失败（授权码错误或未开启 IMAP 服务）：{e}") from e
        except (OSError, socket.timeout) as e:
            raise ToolUnavailable(f"IMAP 连接失败：{type(e).__name__}: {e}") from e
        try:  # 部分服务器要求客户端先自报身份，不支持也无妨
            m._simple_command("ID", '("name" "email-agent" "version" "1.0")')
            m._untagged_response("OK", [], "ID")
        except Exception:
            pass
        return m

    def _search(self, m, *criteria) -> list[str]:
        typ, data = m.uid("SEARCH", None, *criteria)
        if typ != "OK":
            raise ToolError(f"IMAP SEARCH 失败：{typ}")
        return (data[0] or b"").split()

    def _headers(self, m, uids: list[str]) -> list[dict]:
        if not uids:
            return []
        typ, data = m.uid("FETCH", ",".join(uids),
                          "(UID FLAGS BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
        if typ != "OK":
            raise ToolError(f"IMAP FETCH 失败：{typ}")
        out = []
        for meta, raw in _iter_fetched(data):
            m_uid = re.search(r"UID (\d+)", meta)
            msg = email.message_from_bytes(raw, policy=policy.default)
            out.append(_header_record(msg, m_uid.group(1) if m_uid else "", meta))
        out.sort(key=lambda r: r["date"], reverse=True)
        return out

    def list(self, days: int, limit: int, unread_only: bool = False) -> dict:
        m = self._connect()
        try:
            m.select("INBOX", readonly=True)
            criteria = ["SINCE", _since_date(days)] + (["UNSEEN"] if unread_only else [])
            uids = self._search(m, *criteria)
            return {"total": len(uids), "emails": self._headers(m, [u.decode() for u in uids[-limit:]])}
        except imaplib.IMAP4.error as e:
            raise ToolError(f"IMAP 操作失败：{e}") from e
        except (OSError, socket.timeout) as e:
            raise ToolUnavailable(f"IMAP 连接中断：{type(e).__name__}: {e}") from e
        finally:
            _quiet_logout(m)

    def read(self, uid: str) -> dict:
        m = self._connect()
        try:
            m.select("INBOX", readonly=True)
            typ, data = m.uid("FETCH", uid, "(BODY.PEEK[])")
            fetched = next(_iter_fetched(data), None) if typ == "OK" else None
            if fetched is None:
                raise ToolBusinessError(f"收件箱里没有这封邮件：uid={uid}")
            msg = email.message_from_bytes(fetched[1], policy=policy.default)
            body, attachments = _body_and_attachments(msg)
            rec = _header_record(msg, uid)
            rec.update(body=body, attachments=attachments,
                       to=_decode_header_value(msg.get("To")))
            return rec
        except imaplib.IMAP4.error as e:
            raise ToolError(f"IMAP 操作失败：{e}") from e
        except (OSError, socket.timeout) as e:
            raise ToolUnavailable(f"IMAP 连接中断：{type(e).__name__}: {e}") from e
        finally:
            _quiet_logout(m)

    def search(self, query: str, from_: str, since_days: int, limit: int) -> dict:
        """服务端只做日期（和 ASCII 发件人）过滤；中文关键词在本地按主题/发件人匹配。"""
        m = self._connect()
        try:
            m.select("INBOX", readonly=True)
            criteria = ["SINCE", _since_date(since_days)]
            if from_ and from_.isascii():
                criteria += ["FROM", from_]
            uids = [u.decode() for u in self._search(m, *criteria)]
            hits = []
            for i in range(0, len(uids), 100):  # 分批取头信息，避免一次拉太多
                for rec in self._headers(m, uids[i:i + 100]):
                    hay = f"{rec['subject']} {rec['from']}".lower()
                    if (not query or query.lower() in hay) and (
                            not from_ or from_.lower() in rec["from"].lower()):
                        hits.append(rec)
                if len(hits) >= limit:
                    break
            return {"total": len(hits), "emails": hits[:limit]}
        except imaplib.IMAP4.error as e:
            raise ToolError(f"IMAP 操作失败：{e}") from e
        except (OSError, socket.timeout) as e:
            raise ToolUnavailable(f"IMAP 连接中断：{type(e).__name__}: {e}") from e
        finally:
            _quiet_logout(m)

    def verify_sent(self, message_id: str, dedup_key: str = "", since_days: int = 30) -> dict:
        """到已发送文件夹核对一封信是否已经发出。

        QQ 这类服务商会把 Message-ID 改写成自己的（<tencent_…@qq.com>），所以不能只靠它；
        我们发信时写入的自定义头 X-Email-Agent-Dedup-Key 会被原样保留，按它核对最可靠。
        SEARCH TEXT 在 QQ 上对任何关键词都返回全部邮件，不可信：先用 SINCE 缩小范围，
        再把邮件头取回来在本地比对。
        """
        m = self._connect()
        try:
            typ, boxes = m.list()
            if typ != "OK":
                raise ToolError("IMAP LIST 失败：拿不到文件夹列表")
            sent = next((name for name in map(_folder_name, boxes or [])
                         if re.search(r"sent|已发送", _utf7_decode(name), re.I)), None)
            if not sent:
                return {"found": False, "folder": None, "count": 0, "checked": 0,
                        "note": "未找到已发送文件夹，无法做服务端核对"}
            typ, _ = m.select(f'"{sent}"', readonly=True)
            if typ != "OK":
                return {"found": False, "folder": _utf7_decode(sent), "count": 0, "checked": 0,
                        "note": "无法打开已发送文件夹"}
            uids = [u.decode() for u in self._search(m, "SINCE", _since_date(since_days))]
            found, how = 0, None
            for i in range(0, len(uids), 50):
                typ, data = m.uid("FETCH", ",".join(uids[i:i + 50]),
                                  "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID X-EMAIL-AGENT-DEDUP-KEY)])")
                if typ != "OK":
                    raise ToolError("IMAP FETCH 失败：取不到已发送邮件头")
                for _meta, raw in _iter_fetched(data):
                    if b":" not in raw:
                        continue
                    msg = email.message_from_bytes(raw, policy=policy.default)
                    key_hdr = str(msg.get("X-Email-Agent-Dedup-Key") or "").strip()
                    mid_hdr = str(msg.get("Message-ID") or "").strip()
                    if dedup_key and key_hdr == dedup_key:
                        found, how = found + 1, "dedup-key-header"
                    elif message_id and mid_hdr == message_id:
                        found, how = found + 1, "message-id"
            return {"found": found > 0, "folder": _utf7_decode(sent), "count": found,
                    "checked": len(uids), "matched_by": how}
        except imaplib.IMAP4.error as e:
            raise ToolError(f"IMAP 操作失败：{e}") from e
        except (OSError, socket.timeout) as e:
            raise ToolUnavailable(f"IMAP 连接中断：{type(e).__name__}: {e}") from e
        finally:
            _quiet_logout(m)


def _quiet_logout(m) -> None:
    try:
        m.logout()
    except Exception:
        pass


class FixtureMailbox:
    """读本地 .eml 样例邮件；已发送核对查 outbox。行为与真实后端一致，只是不联网。

    文件名即 uid；以 .new.eml 结尾的表示未读。
    """

    def __init__(self, fixture_dir: Path):
        self.dir = fixture_dir

    @staticmethod
    def _uid_of(f: Path) -> str:
        return f.stem[:-4] if f.stem.endswith(".new") else f.stem

    def _find(self, uid: str):
        return next((p for p in self.dir.glob("*.eml") if self._uid_of(p) == uid), None)

    def _all(self) -> list[dict]:
        out = []
        for f in sorted(self.dir.glob("*.eml")):
            msg = email.message_from_bytes(f.read_bytes(), policy=policy.default)
            rec = _header_record(msg, self._uid_of(f), "" if f.stem.endswith(".new") else "\\Seen")
            out.append(rec)
        out.sort(key=lambda r: r["date"], reverse=True)
        return out

    def list(self, days: int, limit: int, unread_only: bool = False) -> dict:
        recs = self._all()  # 样例邮件一律视为"最近"，不看日期窗口
        if unread_only:
            recs = [r for r in recs if r["unread"]]
        return {"total": len(recs), "emails": recs[:limit]}

    def read(self, uid: str) -> dict:
        f = self._find(uid)
        if not f:
            raise ToolBusinessError(f"收件箱里没有这封邮件：uid={uid}")
        msg = email.message_from_bytes(f.read_bytes(), policy=policy.default)
        body, attachments = _body_and_attachments(msg)
        rec = _header_record(msg, self._uid_of(f))
        rec.update(body=body, attachments=attachments, to=_decode_header_value(msg.get("To")))
        return rec

    def search(self, query: str, from_: str, since_days: int, limit: int) -> dict:
        hits = []
        for rec in self._all():
            hay = f"{rec['subject']} {rec['from']}".lower()
            if (not query or query.lower() in hay) and (not from_ or from_.lower() in rec["from"].lower()):
                hits.append(rec)
        return {"total": len(hits), "emails": hits[:limit]}

    def verify_sent(self, message_id: str, dedup_key: str = "", since_days: int = 30) -> dict:
        outbox = rt_path(get_settings().outbox_dir)
        count, matched_by = 0, None
        if outbox.exists():
            for p in outbox.glob("*.eml"):
                msg = email.message_from_bytes(p.read_bytes(), policy=policy.default)
                key_hdr = str(msg.get("X-Email-Agent-Dedup-Key") or "").strip()
                mid_hdr = str(msg.get("Message-ID") or "").strip()
                if dedup_key and key_hdr == dedup_key:
                    count += 1
                    matched_by = "dedup-key-header"
                elif message_id and mid_hdr == message_id:
                    count += 1
                    matched_by = matched_by or "message-id"
        return {"found": count > 0, "folder": "outbox", "count": count,
                "matched_by": matched_by}


def _mailbox():
    s = get_settings()
    if s.mail_mode == "fixture":
        return FixtureMailbox(abs_path(s.fixture_dir))
    if not s.mail_user or not s.mail_auth_code:
        raise ToolError("邮箱未配置：请在 .env 填写 MAIL_USER 与 MAIL_AUTH_CODE（QQ 授权码）")
    return ImapMailbox(s)


def list_inbox(days: int = 7, limit: int = 20, unread_only: bool = False) -> dict:
    data = _mailbox().list(days, limit, unread_only)
    data["kind"] = "inbox_list"
    return data


def read_email(uid: str) -> dict:
    data = _mailbox().read(uid)
    data["kind"] = "email"
    data["title"] = f"邮件 {data['uid']}：{data['subject']}"
    data["chars"] = len(data.get("body") or "")
    return data


def search_inbox(query: str = "", since_days: int = 30, limit: int = 10, **kw) -> dict:
    from_ = kw.get("from") or ""  # from 是 Python 关键字，只能从 kwargs 里取
    if not query and not from_:
        raise ToolBusinessError("search_inbox 至少需要 query 或 from 之一")
    data = _mailbox().search(query, from_, since_days, limit)
    data["kind"] = "inbox_search"
    return data


def verify_sent(dedup_key: str, message_id: str = "", since_days: int = 30) -> dict:
    mid = (message_id or message_id_for(dedup_key)).strip()
    if not (mid.startswith("<") and mid.endswith(">")):
        mid = f"<{mid}>"
    data = _mailbox().verify_sent(mid, dedup_key.strip(), since_days)
    data["kind"] = "verify_sent"
    data["message_id"] = mid
    return data


# ---------------------------------------------------------------------------
# 发送：真实外部副作用
# ---------------------------------------------------------------------------

def split_recipients(to: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,;，；\s]+", to or "") if x.strip()]


def self_check() -> dict:
    """邮箱连接自检：只登录和读，不发送。分别报告 IMAP 与 SMTP 的结果。"""
    import smtplib

    s = get_settings()
    report = {"mode": s.mail_mode, "send_mode": s.mail_send_mode}
    if s.mail_mode != "imap":
        fixtures = sorted(p.name for p in abs_path(s.fixture_dir).glob("*.eml"))
        report.update(imap="skipped (fixture mode)", fixture_emails=len(fixtures))
        return report
    box = ImapMailbox(s)
    m = box._connect()
    try:
        typ, boxes = m.list()
        names = [_utf7_decode(_folder_name(b)) for b in (boxes or [])]
        typ, data = m.select("INBOX", readonly=True)
        report.update(imap="ok", folders=names,
                      inbox_count=int(data[0]) if data and data[0] and data[0].isdigit() else None)
    finally:
        _quiet_logout(m)
    try:
        with smtplib.SMTP_SSL(s.mail_smtp_host, s.mail_smtp_port, timeout=s.mail_timeout) as smtp:
            smtp.login(s.mail_user, s.mail_auth_code)
        report["smtp"] = "ok (login only, nothing sent)"
    except smtplib.SMTPAuthenticationError as e:
        report["smtp"] = f"登录失败：{e}"
    except (OSError, smtplib.SMTPException) as e:
        report["smtp"] = f"连接失败：{type(e).__name__}: {e}"
    return report


def build_message(key: str, to: str, subject: str, body: str, attachments: list[str]) -> tuple[EmailMessage, list[str]]:
    s = get_settings()
    recipients = split_recipients(to)
    if not recipients:
        raise ToolBusinessError("收件人为空")
    bad = [r for r in recipients if not EMAIL_RE.match(r)]
    if bad:
        raise ToolBusinessError(f"收件人格式不合法：{', '.join(bad)}")
    if len(recipients) > s.max_recipients:
        raise ToolBusinessError(f"收件人过多（{len(recipients)} 个，上限 {s.max_recipients}），不执行群发")
    if not (subject or "").strip():
        raise ToolBusinessError("主题为空")
    if not (body or "").strip():
        raise ToolBusinessError("正文为空")

    msg = EmailMessage()
    msg["From"] = f"{s.sender_name} <{s.mail_user}>" if s.sender_name else s.mail_user
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject.strip()
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = message_id_for(key)  # 确定性：重放时相同，用于服务端核对
    msg["X-Email-Agent-Dedup-Key"] = key
    msg.set_content(body.strip(), charset="utf-8")
    for a in attachments or []:
        p = Path(a)
        if not p.is_file():
            raise ToolBusinessError(f"附件不存在：{p.name}")
        maintype, _, subtype = (mimetypes.guess_type(p.name)[0] or "application/octet-stream").partition("/")
        msg.add_attachment(p.read_bytes(), maintype=maintype, subtype=subtype or "octet-stream",
                           filename=p.name)
    return msg, recipients


def crash_now(name: str) -> None:
    """崩溃注入（仅演示用）：模拟进程在副作用发生后、账本提交前被杀。"""
    from email_agent.runtime import get_runtime
    if get_runtime().fault == name:
        security.audit("fault_injected", fault=name, pid=os.getpid())
        os._exit(137)


def send_email(key: str, to: str, subject: str, body: str,
               attachments: list[str] | None = None) -> dict:
    s = get_settings()
    msg, recipients = build_message(key, to, subject, body, attachments or [])
    mid = message_id_for(key)
    if s.mail_send_mode == "sink":
        out = rt_path(s.outbox_dir)
        out.mkdir(parents=True, exist_ok=True)
        path = out / f"{time.strftime('%Y%m%d-%H%M%S')}_{key[:12]}.eml"
        path.write_bytes(msg.as_bytes())
        crash_now("crash_after_send")
        return {"status": "sent", "transport": "sink", "message_id": mid, "to": recipients,
                "subject": subject.strip(), "ref": str(path),
                "sent_at": datetime.now(timezone.utc).isoformat()}

    if not s.mail_user or not s.mail_auth_code:
        raise ToolError("邮箱未配置：请在 .env 填写 MAIL_USER 与 MAIL_AUTH_CODE（QQ 授权码）")
    try:
        with smtplib.SMTP_SSL(s.mail_smtp_host, s.mail_smtp_port, timeout=s.mail_timeout) as smtp:
            try:
                smtp.login(s.mail_user, s.mail_auth_code)
            except smtplib.SMTPAuthenticationError as e:
                raise ToolError(f"SMTP 登录失败（授权码错误或未开启 SMTP 服务）：{e}") from e
            refused = smtp.send_message(msg)
            if refused:
                raise ToolError(f"服务器拒收了部分收件人：{refused}")
    except (OSError, socket.timeout) as e:
        raise ToolUnavailable(f"SMTP 连接失败：{type(e).__name__}: {e}") from e
    except smtplib.SMTPException as e:
        raise ToolError(f"SMTP 发送失败：{e}") from e
    crash_now("crash_after_send")
    return {"status": "sent", "transport": "smtp", "message_id": mid, "to": recipients,
            "subject": subject.strip(), "ref": "smtp", "sent_at": datetime.now(timezone.utc).isoformat()}
