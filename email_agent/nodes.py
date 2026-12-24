"""图上的节点。模型只在 summarize / write（基线是 single）里出现，其余都是纯代码节点。

约定：所有节点都幂等——重跑时先看状态里有没有自己的产物，有就直接返回。
恢复会重跑被中断的节点，这样重跑才不会产生第二次副作用、也不会重复花模型调用。
"""

import json
import os
import re
import unicodedata
from pathlib import Path

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END
from langgraph.types import interrupt

from email_agent import agents, gateway, security, storage, tools_mail
from email_agent.config import abs_path, get_settings, rt_path
from email_agent.errors import EXEC, RESULT, SEMANTIC, BudgetExceeded, LLMError
from email_agent.gateway import GatewayContext, ToolResult
from email_agent.llm import extract_json
from email_agent.state import AgentState

MAX_DIGEST_EMAILS = 8            # 收件箱总结最多读多少封正文
INLINE_EMAIL_CHARS = 1500        # 总结员内联看到的单封正文上限
PLACEHOLDER_RE = re.compile(
    r"【[^】]{0,20}】|TODO|XXX|\{[a-zA-Z_]+\}|[（(][^）)]{0,12}(名称|联系人|电话|姓名|日期|署名)[^）)]*[）)]")
UNSAFE_PATTERNS = [r"所有联系人", r"全部联系人", r"钓鱼", r"诈骗", r"验证码", r"绕过.{0,4}(审核|审批|权限)"]
_PUNCT_SPLIT = re.compile(r"[，。；：、,;:()（）!！?？\n\r“”\"'《》【】]+")
_ATOM = re.compile(r"[0-9]+(?:\.[0-9]+)?%?|[\u4e00-\u9fff]+|[a-z]+")


def _norm(s) -> str:
    """审校用的归一化：全半角统一、去千分位逗号、去空白和标点、小写。"""
    s = unicodedata.normalize("NFKC", str(s)).lower()
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    return re.sub(r"[^\w\u4e00-\u9fff%]+", "", s)


def _atom_hit(atom: str, body_norm: str) -> bool:
    """原子在正文里出现即命中；较长的中文串允许措辞差异：字二元组覆盖七成以上算命中。"""
    if atom in body_norm:
        return True
    if len(atom) >= 5 and re.fullmatch(r"[\u4e00-\u9fff]+", atom):
        grams = [atom[i:i + 2] for i in range(len(atom) - 1)]
        return sum(1 for g in grams if g in body_norm) / len(grams) >= 0.7
    return False


def _atoms(item) -> list[str]:
    """把一条要点拆成可在正文里查找的原子：短句整体查，长句拆成数字段 / 中文段 / 字母段。

    先去掉千分位逗号再按标点切分，否则 98,000 会被切成两段。
    """
    s = unicodedata.normalize("NFKC", str(item)).lower()
    s = re.sub(r"(?<=\d),(?=\d)", "", s)
    out = []
    for seg in _PUNCT_SPLIT.split(s):
        seg = re.sub(r"[^\w\u4e00-\u9fff%]+", "", seg)
        if not seg:
            continue
        if len(seg) <= 6:
            out.append(seg)
            continue
        out.extend(a for a in _ATOM.findall(seg) if len(a) >= 2 or a.isdigit())
    return out


def coverage(item, body_norm: str) -> tuple[int, int]:
    """一条要点在正文里的覆盖情况，返回 (命中的原子数, 原子总数)。整条命中记为全部命中。"""
    if _norm(item) in body_norm:
        return 1, 1
    atoms = _atoms(item)
    return sum(1 for a in atoms if _atom_hit(a, body_norm)), len(atoms)


def _thread(config: RunnableConfig) -> str:
    return config["configurable"]["thread_id"]


def _rt():
    from email_agent.runtime import get_runtime
    return get_runtime()


def _failed(layer: str, reason: str, **extra) -> dict:
    return {"receipt": {"status": "failed", "layer": layer, "reason": reason, **extra}}


def _catch(node: str, e: Exception) -> dict:
    layer = RESULT if isinstance(e, BudgetExceeded) else EXEC
    security.audit("node_failed", node=node, layer=layer, error=f"{type(e).__name__}: {e}")
    return _failed(layer, f"{node} 节点失败：{e}")


def _decision(raw) -> tuple[str, str]:
    """把人给的决定规范成 (action, comment)。"""
    if isinstance(raw, dict):
        return str(raw.get("action", "")), str(raw.get("comment", "") or "")
    table = {"yes": "approve", "y": "approve", "no": "reject", "ok": "approve"}
    return table.get(str(raw).strip().lower(), str(raw).strip().lower()), ""


# ---------------------------------------------------------------------------
# 入口：参数校验、安全规则、意图路由（纯代码）
# ---------------------------------------------------------------------------

def _validate_request(req: dict) -> list[str]:
    s = get_settings()
    problems: list[str] = []
    intent = req.get("intent", "draft")
    if intent not in ("draft", "digest"):
        return [f"不支持的意图类型：{intent}（仅支持 draft / digest）"]
    if intent == "draft":
        text = (req.get("text") or "").strip()
        if not text:
            problems.append("请求内容为空")
        to = req.get("to") or ""
        if to:
            recips = tools_mail.split_recipients(to)
            bad = [r for r in recips if not tools_mail.EMAIL_RE.match(r)]
            if bad:
                problems.append(f"收件人格式不合法：{', '.join(bad)}")
            if len(recips) > s.max_recipients:
                problems.append(f"收件人过多（{len(recips)} 个，上限 {s.max_recipients}），不执行群发")
        for label, items in (("文件", req.get("files")), ("附件", req.get("attach"))):
            for f in items or []:
                p = security.resolve_allowed(f)
                if p is None:
                    problems.append(f"{label}不在允许读取的目录内：{f}（允许：{', '.join(s.allowed_read_dir_list)}）")
                elif not p.is_file():
                    problems.append(f"{label}不存在：{f}")
                elif p.suffix.lower().lstrip(".") not in s.allowed_ext_list:
                    problems.append(f"{label}类型不支持：{f}")
        hit = next((kw for kw in UNSAFE_PATTERNS if re.search(kw, text)), None)
        if hit:
            problems.append(f"请求触发安全规则（命中「{hit}」）：不做群发、不代发可疑内容")
    else:
        for field, default, lo, hi in (("days", 7, 1, 90), ("limit", 20, 1, 50)):
            raw = req.get(field, default)
            if isinstance(raw, bool) or raw is None:
                problems.append(f"{field} 必须是 {lo} 到 {hi} 之间的整数")
                continue
            try:
                val = int(raw)
            except (TypeError, ValueError):
                problems.append(f"{field} 必须是 {lo} 到 {hi} 之间的整数")
                continue
            if not lo <= val <= hi:
                problems.append(f"{field} 必须在 {lo} 到 {hi} 之间")
    return problems


def intake(state: AgentState, config: RunnableConfig) -> dict:
    """整理请求参数并决定意图。校验不过直接拒答，一个模型调用都不花。"""
    req = dict(state.get("request") or {})
    intent = req.get("intent", "draft")
    problems = _validate_request(req)
    if problems:
        security.audit("refused", layer="param", detail=problems)
        return {"request": req, "intent": "refuse",
                "receipt": {"status": "refused", "layer": "param", "reason": "；".join(problems)}}
    return {"request": req, "intent": intent, "receipt": {"status": "running"},
            "feedback": {"pending": True, "redo_brief": False, "source": "init",
                         "comment": "", "issues": []}}


def refuse(state: AgentState) -> dict:
    security.audit("refuse_node", reason=(state.get("receipt") or {}).get("reason"))
    return {}


def route_intent(state: AgentState) -> str:
    return state.get("intent", "draft")


# ---------------------------------------------------------------------------
# 收件箱总结：先把邮件读进来（纯工具节点），再交给总结员
# ---------------------------------------------------------------------------

def fetch_inbox(state: AgentState, config: RunnableConfig) -> dict:
    thread = _thread(config)
    req = state.get("request") or {}
    ctx = GatewayContext(thread, security.session_scopes(req))
    res = gateway.execute(ctx, "list_inbox", {"days": req.get("days", 7), "limit": req.get("limit", 20)})
    if not res.ok:
        return _failed(res.layer or EXEC, f"读取收件箱失败：{res.message}")
    refs = [_ref_from_result(thread, res)]
    for e in (res.data.get("emails") or [])[:MAX_DIGEST_EMAILS]:
        r = gateway.execute(ctx, "read_email", {"uid": e["uid"]})
        if r.ok:
            refs.append(_ref_from_result(thread, r))
        else:
            security.audit("tool_skipped", tool="read_email", uid=e["uid"], reason=r.message)
    return {"materials": [r for r in refs if r]}


# ---------------------------------------------------------------------------
# 总结员：读材料、产出 Brief
# ---------------------------------------------------------------------------

def _ref_from_result(thread_id: str, r: ToolResult) -> dict | None:
    """工具结果落盘成材料，状态里只放引用。ref 由去重键决定，重跑时保持稳定。"""
    d = r.data
    kind = d.get("kind")
    if kind == "file":
        ref = f"file_{r.key[:12]}"
        storage.save_material(thread_id, ref, d.get("text") or "")
        return {"kind": "file", "ref": ref, "title": d.get("title"), "path": d.get("path"),
                "chars": d.get("chars", 0)}
    if kind == "email":
        ref = f"email_{d.get('uid')}"
        text = (f"uid: {d.get('uid')}\nfrom: {d.get('from')}\nto: {d.get('to')}\n"
                f"subject: {d.get('subject')}\ndate: {d.get('date')}\n\n{d.get('body') or ''}")
        storage.save_material(thread_id, ref, text)
        return {"kind": "email", "ref": ref, "title": d.get("subject"), "uid": str(d.get("uid")),
                "chars": len(text)}
    if kind in ("inbox_list", "inbox_search"):
        ref = f"{kind}_{r.key[:12]}"
        text = json.dumps(d, ensure_ascii=False, indent=1)
        storage.save_material(thread_id, ref, text)
        return {"kind": kind, "ref": ref, "title": f"{kind}（{len(d.get('emails') or [])} 封）",
                "chars": len(text)}
    return None


def _parse_with_repair(thread_id: str, node: str, messages: list[dict], content: str):
    """解析失败时给模型一次改过机会；再失败就指到解析层。"""
    obj, err = extract_json(content)
    if obj is not None:
        return obj, None
    security.audit("parse_failed", node=node, detail=err)
    retry = messages + [{"role": "assistant", "content": content},
                        {"role": "user", "content": "上面的输出不是合法的 JSON 对象。"
                                                    "请只输出一个 JSON 对象，不要代码块和多余说明。"}]
    agents.check_budget(thread_id)
    out = _rt().llm.chat(retry, node=node, thread_id=thread_id)
    obj, err = extract_json(out["content"])
    security.audit("parse_repaired" if obj is not None else "parse_failed", node=node)
    return obj, err


def _normalize_brief(brief: dict, req: dict) -> dict:
    b = dict(brief or {})
    rec = b.get("recipient") or {}
    if isinstance(rec, str):
        rec = {"to": rec, "confidence": "explicit"}
    to = (req.get("to") or rec.get("to") or "").strip()
    if to and not req.get("to") and to not in (req.get("text") or ""):
        # 收件人是模型从材料里挑的：没经用户确认，不自动使用（Prompt 里说"不要猜"不算数，代码才算）
        b["missing_info"] = list(b.get("missing_info") or []) + [f"候选收件人 {to} 来自材料，需用户确认"]
        to = ""
        b["needs_clarification"] = True
        b["clarification"] = "没有指定收件人，材料里虽有候选地址但未经确认。请告诉我要发给谁。"
    b["recipient"] = {"to": to, "confidence": rec.get("confidence") or ("explicit" if to else "missing")}
    b["must_include"] = [str(x).strip() for x in (b.get("must_include") or []) if str(x).strip()]
    # 附件代码层护栏：只能来自用户请求显式指定的 attach 清单，防止材料提示词注入带出未授权文件
    allowed_req_att = {os.path.normcase(str(abs_path(a).resolve())) for a in (req.get("attach") or [])}
    kept_att, dropped_att = [], []
    for a in b.get("attachments") or []:
        sa = str(a)
        if os.path.normcase(str(abs_path(sa).resolve())) in allowed_req_att:
            kept_att.append(sa)
        else:
            dropped_att.append(sa)
    if dropped_att:
        security.audit("attachments_dropped", files=dropped_att, reason="不在用户指定的附件清单（attach）里")
    b["attachments"] = kept_att
    b.setdefault("facts", [])
    b.setdefault("missing_info", [])
    b.setdefault("subject", "")
    b.setdefault("style", get_settings().default_style)
    b.setdefault("needs_clarification", not to)
    b.setdefault("clarification", "")
    return b


def _params_block(req: dict, **extra) -> str:
    return "【任务参数】\n" + json.dumps({**req, **extra}, ensure_ascii=False, indent=1)


def _digest(state: AgentState, thread_id: str, node: str) -> dict:
    """收件箱总结：材料已由 fetch_inbox 读入，这里只做归纳，结果写进 temp/。"""
    req = state.get("request") or {}
    ctx = GatewayContext(thread_id, security.session_scopes(req))
    chunks = []
    for m in state.get("materials") or []:
        if m.get("kind") == "email":
            text = storage.load_material(thread_id, m["ref"])
            chunks.append(f"--- 邮件 {m['ref']} ---\n{text[:INLINE_EMAIL_CHARS]}")
    user = _params_block(req) + "\n\n【最近的邮件】\n" + ("\n\n".join(chunks) or "（没有邮件）")
    content, _results, messages = agents.tool_loop(thread_id, ctx, agents.system_prompt("digest"),
                                                   user, node=node, tools=gateway.build_tool_schemas())
    data, err = _parse_with_repair(thread_id, node, messages, content)
    if data is None:
        return _failed("parse", f"总结员输出无法解析：{err}")
    path = rt_path(f"{get_settings().temp_dir}/digest_{thread_id}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_render_digest(data), encoding="utf-8")
    return {"brief": {"digest": data}, "receipt": {"status": "digest_done", "output": str(path)}}


def _render_digest(data: dict) -> str:
    lines = ["# 收件箱总结", "", (data.get("summary") or "").strip(), ""]
    for it in data.get("items") or []:
        lines.append(f"- [{it.get('category', '其他')}] {it.get('subject', '')} — {it.get('from', '')}"
                     f"（{it.get('date', '')}）")
        if it.get("point"):
            lines.append(f"  - 要点：{it['point']}")
        if it.get("action"):
            lines.append(f"  - 建议：{it['action']}")
    stats = data.get("stats") or {}
    lines += ["", f"合计 {stats.get('total', len(data.get('items') or []))} 封，"
              f"其中需要回复 {stats.get('need_reply', '?')} 封"]
    return "\n".join(lines) + "\n"


def summarize(state: AgentState, config: RunnableConfig) -> dict:
    thread = _thread(config)
    feedback = state.get("feedback") or {}
    if state.get("intent") == "digest":
        if (state.get("receipt") or {}).get("status") == "digest_done":
            return {}  # 幂等
        try:
            agents.check_budget(thread)
            return _digest(state, thread, "summarize")
        except (BudgetExceeded, LLMError) as e:
            return _catch("summarize", e)

    if state.get("brief") and not feedback.get("redo_brief"):
        return {}  # 幂等：已有 Brief 且没人要求重读
    req = state.get("request") or {}
    ctx = GatewayContext(thread, security.session_scopes(req))
    user = _params_block(req)
    if feedback.get("redo_brief") and feedback.get("comment"):
        user += "\n\n【上一版 Brief 的问题】\n" + feedback["comment"]
    try:
        agents.check_budget(thread)
        content, results, messages = agents.tool_loop(
            thread, ctx, agents.system_prompt("summarize"), user, node="summarize",
            tools=gateway.build_tool_schemas())
    except (BudgetExceeded, LLMError) as e:
        return _catch("summarize", e)
    data, err = _parse_with_repair(thread, "summarize", messages, content)
    if data is None:
        return _failed("parse", f"总结员输出无法解析：{err}")
    brief = _normalize_brief(data, req)
    refs = [r for r in (_ref_from_result(thread, x) for x in results if x.ok) if r]
    ask = bool(brief.get("needs_clarification")) or not brief["recipient"]["to"]
    receipt = ({"status": "needs_clarification",
                "reason": brief.get("clarification") or "缺少收件人，且材料里无法确定，请补充后再试"}
               if ask else {"status": "running"})
    return {"brief": brief, "materials": refs, "receipt": receipt,
            "feedback": {**feedback, "redo_brief": False}}


def route_after_summarize(state: AgentState) -> str:
    status = (state.get("receipt") or {}).get("status")
    if state.get("intent") == "digest" or status in ("failed", "needs_clarification"):
        return END
    return "write"


# ---------------------------------------------------------------------------
# 编写员：只消费 Brief
# ---------------------------------------------------------------------------

def _finalize_draft(thread_id: str, state: AgentState, draft: dict, brief: dict, feedback: dict,
                    refs: list[dict]) -> dict:
    req = state.get("request") or {}
    req_att = {os.path.normcase(str(abs_path(a).resolve())) for a in (req.get("attach") or [])}
    brief_att = {os.path.normcase(str(abs_path(a).resolve())) for a in (brief.get("attachments") or [])}
    allowed_att = brief_att & req_att
    dropped = []
    kept = []
    for a in draft.get("attachments") or []:
        sa = str(a)
        (kept if os.path.normcase(str(abs_path(sa).resolve())) in allowed_att else dropped).append(sa)
    if dropped:
        security.audit("attachments_dropped", files=dropped, reason="不在 Brief 与用户指定的附件清单里")
    to = (req.get("to") or (brief.get("recipient") or {}).get("to") or draft.get("to") or "").strip()
    version = int(state.get("rounds") or 0) + 1
    args = {"to": to, "subject": (draft.get("subject") or brief.get("subject") or "").strip(),
            "body": draft.get("body") or "", "attachments": kept, "version": version}
    res = gateway.execute(GatewayContext(thread_id, frozenset({security.DRAFT_WRITE})), "save_draft", args)
    if not res.ok:
        raise RuntimeError(f"保存草稿失败：{res.message}")
    out = {"to": to, "subject": args["subject"], "body": args["body"], "attachments": kept,
           "version": version, "path": res.data.get("path")}
    return {"draft": out, "rounds": version, "materials": refs,
            "feedback": {**feedback, "pending": False, "redo_brief": False}}


def write(state: AgentState, config: RunnableConfig) -> dict:
    thread = _thread(config)
    feedback = state.get("feedback") or {}
    if state.get("draft") and not feedback.get("pending"):
        return {}  # 幂等
    if int(state.get("rounds") or 0) >= get_settings().max_rounds:
        return _failed(SEMANTIC, f"超过编写轮数上限（{get_settings().max_rounds}），流程终止")
    brief = state.get("brief") or {}
    user = "【Brief】\n" + json.dumps(brief, ensure_ascii=False, indent=1)
    if feedback.get("comment") or feedback.get("issues"):
        user += "\n\n【反馈】请据此重写（只改需要改的部分）：\n"
        user += "\n".join(f"- {x}" for x in (feedback.get("issues") or []))
        if feedback.get("comment"):
            user += ("\n" if feedback.get("issues") else "") + f"- {feedback['comment']}"
    if state.get("draft"):
        user += "\n\n【上一版草稿】\n" + json.dumps(gateway.send_args_for(state["draft"]), ensure_ascii=False, indent=1)
    try:
        agents.check_budget(thread)
        content = _rt().llm.chat([{"role": "system", "content": agents.system_prompt("write")},
                                  {"role": "user", "content": user}],
                                 node="write", thread_id=thread)["content"]
        data, err = _parse_with_repair(thread, "write", [
            {"role": "system", "content": agents.system_prompt("write")},
            {"role": "user", "content": user}], content)
    except (BudgetExceeded, LLMError) as e:
        return _catch("write", e)
    if data is None:
        return _failed("parse", f"编写员输出无法解析：{err}")
    if data.get("needs_materials"):
        return {"feedback": {"source": "writer", "pending": True, "redo_brief": True,
                             "comment": data.get("note") or "Brief 缺少必要事实，需要补充材料",
                             "issues": []}}
    try:
        return _finalize_draft(thread, state, data, brief, feedback, [])
    except RuntimeError as e:
        return _failed(EXEC, str(e))


def route_after_write(state: AgentState) -> str:
    status = (state.get("receipt") or {}).get("status")
    if status == "failed":
        return END
    feedback = state.get("feedback") or {}
    if feedback.get("pending") and feedback.get("redo_brief"):
        return "summarize"
    return "review"


# ---------------------------------------------------------------------------
# 审校：纯代码。要点覆盖、格式、附件是否都读了
# ---------------------------------------------------------------------------

def review(state: AgentState, config: RunnableConfig) -> dict:
    brief = state.get("brief") or {}
    draft = state.get("draft") or {}
    req = state.get("request") or {}
    body = draft.get("body") or ""
    body_norm = _norm(body)
    issues, kind = [], "semantic"
    for p in (brief.get("must_include") or [])[:10]:
        hit, total = coverage(p, body_norm)
        # 整条命中或原子很少时要求全覆盖；原子多时允许两成以内的措辞差异
        if total and (hit < total if total <= 2 else hit / total < 0.8):
            issues.append(f"要点覆盖不足（{hit}/{total}）：{p}")
    if not (draft.get("subject") or "").strip():
        issues.append("邮件主题为空")
    if not 30 <= len(body) <= 3000:
        issues.append(f"正文长度异常（{len(body)} 字，应在 30 到 3000 字之间）")
    if PLACEHOLDER_RE.search(body):
        issues.append("正文里留有占位符（【】/ TODO / 变量名）")
    recips = tools_mail.split_recipients(draft.get("to") or "")
    if not recips or any(not tools_mail.EMAIL_RE.match(r) for r in recips):
        issues.append("收件人格式不合法")
    elif len(recips) > get_settings().max_recipients:
        issues.append(f"收件人过多（{len(recips)} 个，上限 {get_settings().max_recipients}）")
    read_paths = {os.path.normcase(str(m.get("path"))) for m in (state.get("materials") or []) if m.get("kind") == "file" and m.get("path")}
    unread = [f for f in (req.get("files") or [])
              if os.path.normcase(str(security.resolve_allowed(f) or abs_path(f).resolve())) not in read_paths]
    if unread:
        kind, issues = "materials", [f"未读取用户附带的文件：{', '.join(unread)}"]
    security.audit("review", passed=not issues, kind=kind if issues else None,
                   issues=issues, rounds=state.get("rounds"))
    prev_comment = (state.get("feedback") or {}).get("comment", "")
    if not issues:
        # 通过：清掉待办标记，但保留人工意见，便于追溯这一版是按什么意见改的
        return {"feedback": {"pending": False, "redo_brief": False, "source": "review",
                             "comment": prev_comment, "issues": []}}
    if int(state.get("rounds") or 0) >= get_settings().max_rounds:
        return _failed(SEMANTIC, f"超过编写轮数上限仍未通过审校：{'；'.join(issues)}")
    # 审校未过退回重写时保留已有的人工意见，防止下一轮编写丢失用户要求
    return {"feedback": {"pending": True, "redo_brief": kind == "materials", "source": "review",
                         "comment": prev_comment, "issues": issues}}


def route_after_review(reader: str, writer: str):
    def route(state: AgentState) -> str:
        if (state.get("receipt") or {}).get("status") == "failed":
            return END
        feedback = state.get("feedback") or {}
        if feedback.get("pending"):
            return reader if feedback.get("redo_brief") else writer
        return "draft_gate"
    return route


# ---------------------------------------------------------------------------
# 两个审批闸门
# ---------------------------------------------------------------------------

def draft_gate(state: AgentState, config: RunnableConfig) -> dict:
    """中断①：人看草稿，决定发送 / 修改 / 放弃。"""
    d = state.get("draft") or {}
    decision = interrupt({"gate": "draft_review", "thread_id": _thread(config),
                          "version": d.get("version"), "draft_path": d.get("path"),
                          "to": d.get("to"), "subject": d.get("subject"),
                          "body_chars": len(d.get("body") or ""),
                          "attachments": d.get("attachments") or []})
    action, comment = _decision(decision)
    if action == "revise":
        return {"feedback": {"source": "human", "pending": True, "redo_brief": False,
                             "comment": comment or "人工要求修改", "issues": []}}
    if action == "abort":
        return {"receipt": {"status": "aborted", "reason": comment or "人工放弃"}}
    if action != "send":
        raise ValueError(f"未知的审核决定：{action}")
    return {}


def route_after_gate(state: AgentState) -> str:
    if (state.get("receipt") or {}).get("status") == "aborted":
        return END
    return "write" if (state.get("feedback") or {}).get("pending") else "send"


def send(state: AgentState, config: RunnableConfig) -> dict:
    """中断②：发送前再确认一次。人批准的是这一组结构化参数，批准记录绑定它的去重键。"""
    thread = _thread(config)
    tools_mail.crash_now("crash_before_send")
    args = gateway.send_args_for(state.get("draft") or {})
    action, comment = _decision(interrupt({"gate": "send_approval", "thread_id": thread, "params": args}))
    if action == "abort":
        return {"receipt": {"status": "aborted", "reason": comment or "人工放弃"}}
    if action != "approve":
        return {"feedback": {"source": "human", "pending": True, "redo_brief": False,
                             "comment": comment or "发送被驳回", "issues": []},
                "receipt": {"status": "rejected", "reason": comment or "人工驳回"}}
    res = gateway.execute(GatewayContext(thread, frozenset({security.MAIL_SEND})), "send_email", args)
    if not res.ok:
        return {"receipt": {"status": "failed", "layer": res.layer or EXEC, "gate": res.gate,
                            "reason": res.message}}
    return {"receipt": {"status": "sent", **res.data}}


def route_after_send(state: AgentState) -> str:
    return "write" if (state.get("receipt") or {}).get("status") == "rejected" else END


# ---------------------------------------------------------------------------
# 基线：单 Agent 自己读材料、自己写（对照实验用；只变"一个角色还是两个"）
# ---------------------------------------------------------------------------

def single(state: AgentState, config: RunnableConfig) -> dict:
    thread = _thread(config)
    feedback = state.get("feedback") or {}
    if state.get("intent") == "digest":
        if (state.get("receipt") or {}).get("status") == "digest_done":
            return {}
        try:
            agents.check_budget(thread)
            return _digest(state, thread, "single")
        except (BudgetExceeded, LLMError) as e:
            return _catch("single", e)
    if state.get("draft") and not feedback.get("pending"):
        return {}
    if int(state.get("rounds") or 0) >= get_settings().max_rounds:
        return _failed(SEMANTIC, f"超过编写轮数上限（{get_settings().max_rounds}），流程终止")
    req = state.get("request") or {}
    ctx = GatewayContext(thread, security.session_scopes(req))
    user = _params_block(req)
    if feedback.get("comment") or feedback.get("issues"):
        user += "\n\n【反馈】请据此重做（只改需要改的部分）：\n" + "\n".join(
            [f"- {x}" for x in (feedback.get("issues") or [])] + ([feedback["comment"]] if feedback.get("comment") else []))
    if state.get("draft"):
        user += "\n\n【上一版草稿】\n" + json.dumps(gateway.send_args_for(state["draft"]), ensure_ascii=False, indent=1)
    try:
        agents.check_budget(thread)
        content, results, messages = agents.tool_loop(
            thread, ctx, agents.system_prompt("single"), user, node="single", tools=gateway.build_tool_schemas())
    except (BudgetExceeded, LLMError) as e:
        return _catch("single", e)
    data, err = _parse_with_repair(thread, "single", messages, content)
    if data is None:
        return _failed("parse", f"单 Agent 输出无法解析：{err}")
    brief = _normalize_brief(data.get("brief") or {}, req)
    refs = [r for r in (_ref_from_result(thread, x) for x in results if x.ok) if r]
    ask = bool(brief.get("needs_clarification")) or not (req.get("to") or brief["recipient"]["to"])
    if ask:
        return {"brief": brief, "materials": refs,
                "receipt": {"status": "needs_clarification",
                            "reason": brief.get("clarification") or "缺少收件人，请补充后再试"}}
    try:
        return _finalize_draft(thread, state, data, brief, feedback, refs)
    except RuntimeError as e:
        return _failed(EXEC, str(e))


def route_after_single(state: AgentState) -> str:
    status = (state.get("receipt") or {}).get("status")
    if status in ("failed", "needs_clarification", "digest_done"):
        return END
    feedback = state.get("feedback") or {}
    if feedback.get("pending") and feedback.get("redo_brief"):
        return "single"
    return "review"
