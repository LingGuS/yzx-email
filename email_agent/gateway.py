"""工具网关：所有工具调用的唯一入口（模型发起的、节点发起的都走这里）。

闸门顺序（改造自讲义 case3_tool_gateway.py 的七道闸门）：
  路由 → 参数（JSON 解析 / Schema）→ 路径白名单 → scope → 幂等 → 审批 → 业务校验
      → 超时执行（读可重试，写不重试）→ 落账 → 裁剪

和讲义案例相比修了两处：缓存命中的结果同样裁剪；超时靠套接字超时真正中断 I/O，
线程超时只做兜底。每次拦截、执行、重试、裁剪都写一行审计（logs/audit.jsonl）。
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field

import jsonschema

from email_agent import metrics, security, tools_files, tools_mail
from email_agent.config import get_settings
from email_agent.errors import (EXEC, PARAM, PARSE, ROUTE, ToolBusinessError, ToolError,
                                ToolUnavailable)
from email_agent.security import DRAFT_WRITE, FILE_READ, MAIL_READ, MAIL_SEND


@dataclass
class ToolSpec:
    name: str                       # 动词 + 名词
    handler: callable
    description: str
    parameters: dict                # JSON Schema
    side_effect: str = "read"       # read 只读 / write 写入
    scope: str = MAIL_READ          # 调用所需权限
    timeout: float = 15.0           # 秒
    max_retries: int = 2            # 仅对 read 生效；写工具必须为 0
    max_result_chars: int = 3000    # 给模型看的结果截断上限
    path_params: tuple[str, ...] = ()   # 哪些参数是文件路径（进白名单校验）
    needs_key: bool = False         # 处理函数要拿去重键（send_email 用它生成 Message-ID）
    needs_thread: bool = False      # 处理函数要拿线程号（save_draft 用它命名文件）
    needs_approval: bool = False    # 写操作且必须有人明确批准
    confirm: callable | None = None  # 账本为 pending 时的服务端二次确认


@dataclass
class GatewayContext:
    """一次调用的身份：哪个线程、持有哪些 scope。Agent 会话永远拿不到 mail:send。"""
    thread_id: str
    scopes: frozenset[str]


@dataclass
class ToolResult:
    status: str = "ok"              # ok / blocked（守门员拦下）/ error（出了故障）
    gate: str | None = None         # blocked 时：path / scope / approval / dedup
    layer: str | None = None        # error 时所属错误层
    message: str = ""
    data: dict = field(default_factory=dict)
    key: str | None = None
    attempts: int = 0
    latency_ms: int = 0
    cached: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def to_model_text(self, max_chars: int | None = None) -> str:
        """给模型看的文本。无论是否缓存命中，都在这里裁剪。"""
        payload = {"status": self.status}
        if self.gate:
            payload["gate"] = self.gate
        if self.layer:
            payload["layer"] = self.layer
        if self.message:
            payload["message"] = self.message
        if self.data:
            payload["data"] = self.data
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if max_chars and len(text) > max_chars:
            text = text[:max_chars] + f"…[截断 {len(text) - max_chars} 字符]"
        return text


def _schema(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _confirm_sent(thread_id: str, key: str, args: dict) -> bool:
    """账本是 pending 时问服务端：这封信是不是其实已经发出去了。"""
    res = tools_mail.verify_sent(key)
    return bool(res.get("found"))


def _recovered_send_result(key: str, args: dict) -> dict:
    return {"status": "sent", "transport": "unknown", "recovered": True,
            "message_id": tools_mail.message_id_for(key), "to": args.get("to"),
            "subject": args.get("subject"),
            "note": "账本为 pending 且服务端确认已发送：按已发送处理，不重发"}


# 只读工具：可以交给模型（总结员）。send_email 永远不在这张表里。
READ_TOOLS = ("read_local_file", "list_inbox", "read_email", "search_inbox")

REGISTRY: dict[str, ToolSpec] = {
    "read_local_file": ToolSpec(
        name="read_local_file", handler=tools_files.read_local_file,
        description="读取本地文件的内容，支持 docx / xlsx / pdf / txt / md / csv。"
                    "path 必须是用户在请求里给出的文件路径。",
        parameters=_schema({"path": {"type": "string", "description": "文件路径"}}, ["path"]),
        scope=FILE_READ, timeout=10, max_retries=2, max_result_chars=6000, path_params=("path",)),
    "list_inbox": ToolSpec(
        name="list_inbox", handler=tools_mail.list_inbox,
        description="列出收件箱最近 days 天内的邮件头（uid、发件人、主题、日期）。只读。",
        parameters=_schema({"days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 7},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
                            "unread_only": {"type": "boolean", "default": False}}, []),
        scope=MAIL_READ, timeout=15, max_retries=2, max_result_chars=4000),
    "read_email": ToolSpec(
        name="read_email", handler=tools_mail.read_email,
        description="按 uid 读取一封邮件的正文、收件人与附件名。只读。",
        parameters=_schema({"uid": {"type": "string", "description": "list_inbox / search_inbox 返回的 uid"}}, ["uid"]),
        scope=MAIL_READ, timeout=15, max_retries=2, max_result_chars=3000),
    "search_inbox": ToolSpec(
        name="search_inbox", handler=tools_mail.search_inbox,
        description="按主题/发件人关键词和时间段检索邮件头。query 或 from 至少给一个。只读。",
        parameters=_schema({"query": {"type": "string", "default": ""},
                            "from": {"type": "string", "default": ""},
                            "since_days": {"type": "integer", "minimum": 1, "maximum": 365, "default": 30},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 10}}, []),
        scope=MAIL_READ, timeout=15, max_retries=2, max_result_chars=3000),
    "verify_sent": ToolSpec(
        name="verify_sent", handler=tools_mail.verify_sent,
        description="按去重键到已发送文件夹核对某封信是否已经发出。只读。",
        parameters=_schema({"dedup_key": {"type": "string"},
                            "message_id": {"type": "string", "default": ""},
                            "since_days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 30}},
                           ["dedup_key"]),
        scope=MAIL_READ, timeout=15, max_retries=1, max_result_chars=1000),
    "save_draft": ToolSpec(
        name="save_draft", handler=tools_files.save_draft,
        description="把邮件草稿写入 temp/ 目录供人审核。",
        parameters=_schema({"to": {"type": "string"}, "subject": {"type": "string"},
                            "body": {"type": "string"},
                            "attachments": {"type": "array", "items": {"type": "string"}, "default": []},
                            "version": {"type": "integer", "minimum": 1}}, ["to", "subject", "body", "version"]),
        side_effect="write", scope=DRAFT_WRITE, timeout=5, max_retries=0, max_result_chars=1000,
        needs_thread=True),
    "send_email": ToolSpec(
        name="send_email", handler=tools_mail.send_email,
        description="发送邮件。真实外部副作用：必须有人明确批准后才能调用。",
        parameters=_schema({"to": {"type": "string", "description": "收件人，多个用逗号分隔"},
                            "subject": {"type": "string"}, "body": {"type": "string"},
                            "attachments": {"type": "array", "items": {"type": "string"}, "default": []}},
                           ["to", "subject", "body"]),
        side_effect="write", scope=MAIL_SEND, timeout=20, max_retries=0, max_result_chars=2000,
        path_params=("attachments",), needs_key=True, needs_approval=True, confirm=_confirm_sent),
}


def build_tool_schemas(names=READ_TOOLS) -> list[dict]:
    """OpenAI function-calling 格式的工具清单。默认只导出读工具。"""
    return [{"type": "function",
             "function": {"name": n, "description": REGISTRY[n].description,
                          "parameters": REGISTRY[n].parameters}}
            for n in names]


def _store():
    from email_agent.runtime import get_runtime
    return get_runtime().store


def validate_schema(schema: dict, args) -> list[str]:
    try:
        jsonschema.validate(instance=args, schema=schema)
        return []
    except jsonschema.ValidationError as e:
        where = ".".join(str(p) for p in e.absolute_path) or "(根)"
        return [f"{where}: {e.message}"]


def _apply_defaults(schema: dict, args: dict) -> dict:
    out = dict(args)
    for k, v in schema.get("properties", {}).items():
        if k not in out and "default" in v:
            out[k] = v["default"]
    return out


def canonical_args(spec: ToolSpec, args: dict) -> tuple[dict, list[str]]:
    """规范化参数：补默认值、把路径解析成绝对路径。白名单外的路径单独返回。"""
    out = _apply_defaults(spec.parameters, args)
    bad = []
    for pname in spec.path_params:
        if pname not in out or out[pname] in (None, ""):
            continue
        vals = out[pname] if isinstance(out[pname], list) else [out[pname]]
        resolved = []
        for v in vals:
            p = security.resolve_allowed(str(v))
            if p is None:
                bad.append(str(v))
            else:
                resolved.append(str(p))
        out[pname] = resolved if isinstance(out[pname], list) else (resolved[0] if resolved else "")
    return out, bad


def _call(spec: ToolSpec, args: dict, thread_id: str, key: str):
    kwargs = dict(args)
    if spec.needs_thread:
        kwargs["thread_id"] = thread_id
    if spec.needs_key:
        kwargs["key"] = key
    security.bind_thread(thread_id)
    return spec.handler(**kwargs)


def _run_with_timeout(spec: ToolSpec, args: dict, thread_id: str, key: str):
    if spec.timeout <= 0:
        return _call(spec, args, thread_id, key)
    pool = ThreadPoolExecutor(max_workers=1)
    fut = pool.submit(_call, spec, args, thread_id, key)
    try:
        return fut.result(timeout=spec.timeout)
    except FutureTimeout:
        fut.cancel()
        raise ToolUnavailable(f"工具超时（>{spec.timeout}s）")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def execute(ctx: GatewayContext, name: str, raw_args) -> ToolResult:
    """走完所有闸门后执行工具。raw_args 可以是 dict（节点调用）或 JSON 字符串（模型输出）。"""
    thread = ctx.thread_id
    security.bind_thread(thread)

    # 闸门 1：JSON 解析（模型给的参数是字符串）
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError as e:
            security.audit("gate_blocked", gate="dec", tool=name, detail=str(e))
            return ToolResult("error", gate="dec", layer=PARSE, message=f"arguments 不是合法 JSON：{e}")
    else:
        args = dict(raw_args or {})

    # 闸门 2：路由
    spec = REGISTRY.get(name)
    if spec is None:
        security.audit("gate_blocked", gate="routing", tool=name)
        return ToolResult("error", gate="routing", layer=ROUTE, message=f"未知工具：{name}")

    # 闸门 3：参数（Schema）
    if not isinstance(args, dict):
        security.audit("gate_blocked", gate="schema", tool=name, detail="args 不是对象")
        return ToolResult("error", gate="schema", layer=PARAM, message="arguments 必须是 JSON 对象")
    errs = validate_schema(spec.parameters, args)
    if errs:
        security.audit("gate_blocked", gate="schema", tool=name, detail="；".join(errs))
        return ToolResult("error", gate="schema", layer=PARAM, message=f"参数校验失败：{'；'.join(errs)}")

    # 闸门 4：路径白名单 + 参数规范化
    args, bad_paths = canonical_args(spec, args)
    if bad_paths:
        allowed = get_settings().allowed_read_dir_list
        security.audit("gate_blocked", gate="path", tool=name, detail=bad_paths)
        return ToolResult("blocked", gate="path", layer=PARAM,
                          message=f"路径不在允许读取的目录内：{', '.join(bad_paths)}（允许：{', '.join(allowed)}）")

    # 闸门 5：scope（Prompt 里说"不要越权"不是权限，代码才是）
    if spec.scope not in ctx.scopes:
        security.audit("gate_blocked", gate="scope", tool=name,
                       required=spec.scope, granted=sorted(ctx.scopes))
        return ToolResult("blocked", gate="scope", layer=PARAM,
                          message=f"缺少权限 scope={spec.scope}；当前只有 {sorted(ctx.scopes)}")

    store = _store()
    key = security.idem_key(thread, name, args)

    # 闸门 6：幂等（同一调用重放直接返回上次结果）
    row = store.ledger_get(key)
    if row and row["status"] == "done":
        metrics.record_tool(thread, name, 0, True, cached=True)
        security.audit("dedup", tool=name, key=key, side_effect=spec.side_effect)
        return ToolResult("ok", data=json.loads(row["result_json"] or "{}"), key=key, cached=True)
    if row and row["status"] == "pending" and spec.confirm is not None:
        if spec.confirm(thread, key, args):
            result = _recovered_send_result(key, args)
            store.ledger_finish(key, "done", result, thread, name)
            metrics.record_tool(thread, name, 0, True, cached=True)
            security.audit("dedup", tool=name, key=key, side_effect=spec.side_effect, recovered=True)
            return ToolResult("ok", data=result, key=key, cached=True)

    # 闸门 7：审批（写操作必须有人明确批准过这一组参数）
    if spec.needs_approval and not store.approval_granted(thread, key):
        security.audit("gate_blocked", gate="approval", tool=name, key=key)
        return ToolResult("blocked", gate="approval", message="该操作需要人工批准；未执行。")

    # 执行：只读工具可重试，写工具绝不自动重试
    attempts = 0
    while True:
        attempts += 1
        t0 = time.perf_counter()
        try:
            if spec.side_effect == "write":
                if not store.ledger_reserve(key, thread, name, json.dumps(args, ensure_ascii=False)):
                    # 占位失败：上一次执行卡在 pending，服务端又没确认，只能报错交给人
                    store.ledger_finish(key, "failed", {"error": "上一次执行状态不明"}, thread, name)
                    return ToolResult("error", layer=EXEC,
                                      message="上一次调用状态不明（服务端未确认已发送），已停止；请人工核对后重试")
            data = _run_with_timeout(spec, args, thread, key)
            latency = int((time.perf_counter() - t0) * 1000)
            store.ledger_finish(key, "done", data, thread, name, json.dumps(args, ensure_ascii=False))
            metrics.record_tool(thread, name, latency, True)
            security.audit("tool_call", tool=name, status="ok", attempt=attempts,
                           latency_ms=latency, side_effect=spec.side_effect, key=key)
            full = len(json.dumps(data, ensure_ascii=False, default=str))
            if full > spec.max_result_chars:
                security.audit("truncated", tool=name, dropped_chars=full - spec.max_result_chars)
            return ToolResult("ok", data=data, key=key, attempts=attempts, latency_ms=latency)
        except ToolUnavailable as e:
            retry = spec.side_effect == "read" and attempts <= spec.max_retries
            security.audit("tool_retry", tool=name, attempt=attempts, error=str(e), will_retry=retry)
            if not retry:
                latency = int((time.perf_counter() - t0) * 1000)
                metrics.record_tool(thread, name, latency, False)
                if spec.side_effect == "write":
                    store.ledger_finish(key, "failed", {"error": str(e)}, thread, name)
                    return ToolResult("error", layer=EXEC, message=f"写操作不自动重试：{e}")
                return ToolResult("error", layer=EXEC, message=f"重试 {attempts} 次仍失败：{e}",
                                  attempts=attempts)
            time.sleep(0.2 * attempts)
        except ToolBusinessError as e:
            latency = int((time.perf_counter() - t0) * 1000)
            metrics.record_tool(thread, name, latency, False)
            security.audit("tool_call", tool=name, status="business_error", attempt=attempts, error=str(e))
            if spec.side_effect == "write":
                store.ledger_finish(key, "failed", {"error": str(e)}, thread, name)
            return ToolResult("error", layer=PARAM, message=str(e), key=key, attempts=attempts)
        except ToolError as e:
            latency = int((time.perf_counter() - t0) * 1000)
            metrics.record_tool(thread, name, latency, False)
            security.audit("tool_call", tool=name, status="exec_error", attempt=attempts, error=str(e))
            if spec.side_effect == "write":
                store.ledger_finish(key, "failed", {"error": str(e)}, thread, name)
            return ToolResult("error", layer=EXEC, message=f"工具执行失败：{e}", key=key, attempts=attempts)
        except Exception as e:  # 未预料的异常也不能静默
            latency = int((time.perf_counter() - t0) * 1000)
            metrics.record_tool(thread, name, latency, False)
            security.audit("tool_call", tool=name, status="exec_error", attempt=attempts,
                           error=f"{type(e).__name__}: {e}")
            if spec.side_effect == "write":
                store.ledger_finish(key, "failed", {"error": str(e)}, thread, name)
            return ToolResult("error", layer=EXEC, message=f"工具执行异常：{type(e).__name__}: {e}",
                              key=key, attempts=attempts)


def send_args_for(draft: dict) -> dict:
    """发送节点用的结构化参数：人看到并批准的就是这一组。"""
    return {"to": draft.get("to", ""), "subject": draft.get("subject", ""),
            "body": draft.get("body", ""), "attachments": list(draft.get("attachments") or [])}


def send_key_for(thread_id: str, draft: dict) -> str:
    args, _ = canonical_args(REGISTRY["send_email"], send_args_for(draft))
    return security.idem_key(thread_id, "send_email", args)


def tool_table() -> list[dict]:
    """工具规格表（文档用）。"""
    return [{"name": s.name, "side_effect": s.side_effect, "scope": s.scope, "timeout": s.timeout,
             "max_retries": s.max_retries, "max_result_chars": s.max_result_chars,
             "needs_approval": s.needs_approval} for s in REGISTRY.values()]
