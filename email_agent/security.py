"""安全边界：scope 权限、去重键、路径白名单、结构化审计日志。

- 权限：会话只授予当前任务需要的 scope；写操作（mail:send）永远不进 Agent 的会话。
- 幂等：用"线程 + 工具名 + 规范化参数"算去重键。任务书的口径是"工具名 + 规范化参数"，
  这里多加一个线程号，用来区分"同一任务内的重放"和"用户另起一个任务的真实重发"。
- 审计：每次拦截、执行、重试、裁剪都写一行 JSON（logs/audit.jsonl）。
"""

import contextvars
import hashlib
import json
import threading
import time
from pathlib import Path

from email_agent.config import abs_path, get_settings, rt_path

FILE_READ = "file:read"
MAIL_READ = "mail:read"
DRAFT_WRITE = "draft:write"
MAIL_SEND = "mail:send"

_current_thread = contextvars.ContextVar("email_agent_thread", default="")
_listeners: list = []
_lock = threading.Lock()


def bind_thread(thread_id: str) -> None:
    _current_thread.set(thread_id)


def on_audit(fn) -> None:
    """订阅审计事件（CLI 用它在控制台回显）。"""
    with _lock:
        _listeners.append(fn)


def audit(event: str, **fields) -> dict:
    rec = {"ts": round(time.time(), 3), "event": event, "thread": _current_thread.get(), **fields}
    f = rt_path(f"{get_settings().logs_dir}/audit.jsonl")
    f.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(rec, ensure_ascii=False, default=str)
    with _lock:
        with f.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        listeners = list(_listeners)
    for fn in listeners:
        try:
            fn(rec)
        except Exception:
            pass
    return rec


def iter_audit(thread_id: str | None = None):
    f = rt_path(f"{get_settings().logs_dir}/audit.jsonl")
    if not f.exists():
        return
    with f.open("r", encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if thread_id is None or rec.get("thread") == thread_id:
                yield rec


def idem_key(thread_id: str, name: str, args: dict) -> str:
    """去重键：线程 + 工具名 + 规范化参数（键排序、去空白），算 SHA-256。"""
    raw = json.dumps({"thread": thread_id, "name": name, "args": args},
                     ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def session_scopes(request: dict | None) -> frozenset[str]:
    """Agent 会话的 scope：按任务需要授予。

    读收件箱是邮件助手的基础能力，始终授予（只读）；只有用户附了文件才授予读文件；
    mail:send 与 draft:write 永远不出现在这里——写操作单独授权。
    """
    scopes = {MAIL_READ}
    if (request or {}).get("files"):
        scopes.add(FILE_READ)
    return frozenset(scopes)


def allowed_roots() -> list[Path]:
    s = get_settings()
    roots = [abs_path(d).resolve() for d in s.allowed_read_dir_list]
    if s.workdir:
        rt_up = rt_path(s.uploads_dir).resolve()
        if rt_up not in roots:
            roots.append(rt_up)
    return roots


def resolve_allowed(path: str) -> Path | None:
    """把路径解析成绝对路径；不在白名单目录内返回 None。"""
    try:
        p = abs_path(path).resolve()
    except (OSError, ValueError):
        return None
    roots = allowed_roots()
    if not any(p == r or p.is_relative_to(r) for r in roots):
        return None
    return p
