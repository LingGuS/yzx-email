"""命令行入口。

  run      写邮件：总结员 → 编写员 → 审校 → 草稿审核 → 发送确认
  digest   收件箱总结：读最近邮件 → 总结员归纳成简报
  resume   恢复一个停下的线程（跨进程）：带上人的决定接着跑
  status   看进度：走到第几步、下一个节点、上一步是谁、在等什么
  replay   轨迹回放：快照时间线 + 审计事件 + 成本
  cost     单任务成本 / 汇总
  graph    导出编排图（Mermaid）
  check    邮箱连接自检（只登录不发送）
  eval     跑评估集（单 Agent vs 双 Agent）
  web      启动网页端：左栏会话记录，中间时间线与输入框，闸门处用按钮做决定
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from langgraph.types import Command

from email_agent import app, metrics, security
from email_agent.config import project_root
from email_agent.runtime import get_runtime

# 回避在控制台回显的审计事件：每步都写，太频繁；文件里仍然全量保存
_QUIET_EVENTS = {"checkpoint_saved"}
_KEY_FIELDS = ("gate", "tool", "layer", "key", "decision", "comment", "detail", "error",
               "status", "attempt", "latency_ms", "issues", "kind", "reason", "dropped_chars",
               "required", "granted", "recovered", "step", "next", "last_actor", "passed",
               "used", "limit", "fault", "will_retry", "side_effect", "uid", "files", "node")


def _echo_audit(rec: dict) -> None:
    if rec["event"] in _QUIET_EVENTS:
        return
    parts = [f"[审计] {rec['event']}"]
    for k in _KEY_FIELDS:
        if k in rec and rec[k] not in (None, "", []):
            parts.append(f"{k}={rec[k]}")
    print(" ".join(parts))


def _hr(title: str = "") -> None:
    print("\n" + ("─" * 8 + f" {title} " if title else "") + "─" * 40)


def _print_draft(d: dict) -> None:
    _hr(f"草稿 v{d.get('version')}")
    print(f"收件人：{d.get('to')}\n主题：{d.get('subject')}")
    att = d.get("attachments") or []
    print(f"附件：{', '.join(Path(a).name for a in att) if att else '无'}")
    print(f"草稿文件：{d.get('path')}")
    print("─" * 48)
    print(d.get("body") or "")


def _print_send_params(params: dict) -> None:
    _hr("待审批：发送邮件（结构化参数）")
    shown = dict(params)
    shown["body_chars"] = len(shown.pop("body") or "")
    print(json.dumps(shown, ensure_ascii=False, indent=2))


def _ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except EOFError:
        return ""


def _interactive_decide(gate: str, payload, snap) -> dict | None:
    values = snap.values or {}
    if gate == "draft_review":
        _print_draft(values.get("draft") or {})
        print("\n[草稿审核] 1 = 发送   2 + 意见 = 修改后重写   3 = 放弃")
        ans = _ask("你的选择：")
        if ans in ("1", "send", "y", "yes"):
            return {"action": "send"}
        if ans in ("3", "abort"):
            return {"action": "abort", "comment": "人工放弃"}
        if ans.startswith("2"):
            return {"action": "revise", "comment": ans[1:].strip(" ：:") or "请修改"}
        print("未识别的选择，线程保持暂停；稍后用 resume 继续。")
        return None
    if gate in ("send", "send_approval"):
        _print_send_params(app.pending_send_params(snap))
        print("\n[发送确认] 调用发送工具前需要再次同意：yes = 发送；其他内容 = 驳回意见（退回重写）；abort = 放弃")
        ans = _ask("你的选择：")
        if ans.lower() in ("yes", "y"):
            return {"action": "approve"}
        if ans.lower() == "abort":
            return {"action": "abort", "comment": "人工放弃"}
        return {"action": "reject", "comment": ans or "发送被驳回"}
    return None


def _make_decide(args):
    if args.pause or not sys.stdin.isatty():
        return None
    return _interactive_decide


def _print_result(thread: str, result: dict) -> None:
    if result["done"]:
        _hr(f"结束：{result['status']}")
        if result.get("error"):
            print(f"节点异常：{result['error']}（详见 logs/app.log 与 audit.jsonl 的 run_crashed）")
        receipt = ((result.get("snap") or {}) and result["snap"].values.get("receipt")) or {}
        for k in ("reason", "layer", "message_id", "transport", "sent_at", "output", "ref"):
            if receipt.get(k):
                print(f"{k}：{receipt[k]}")
        print(f"轨迹回放：python main.py replay {thread}")
    else:
        _hr(f"已暂停：等待人工处理（闸门 {result['gate']}）")
        if result["gate"] in ("send", "send_approval"):
            _print_send_params(app.pending_send_params(result["snap"]))
        elif result["gate"] == "draft_review":
            _print_draft(result["snap"].values.get("draft") or {})
        print(f"继续：python main.py resume {thread} --send | --approve | --revise \"意见\" | --reject \"意见\" | --abort")


# ---------------------------------------------------------------------------

def _fresh_thread(args, prefix: str) -> str:
    """run / digest 必须用新线程：复用旧线程号会在旧状态上续跑（rounds、brief 都还在）。"""
    thread = args.thread or app.new_thread_id(prefix)
    if args.thread and app.inspect(thread)["exists"]:
        print(f"线程 {thread} 已存在。恢复它请用 resume；重新开始请换一个线程号，或去掉 --thread 自动生成。")
        raise SystemExit(2)
    return thread


def cmd_run(args) -> None:
    thread = _fresh_thread(args, "t")
    req = {"intent": "draft", "text": args.text, "to": args.to or "", "files": args.file or [],
           "style": args.style or "", "attach": args.attach or [],
           "points": [p.strip() for p in (args.points or "").split(";") if p.strip()]}
    print(f"线程：{thread}")
    result = app.run_thread(thread, initial={"request": req}, decide=_make_decide(args))
    _print_result(thread, result)


def cmd_digest(args) -> None:
    thread = _fresh_thread(args, "d")
    req = {"intent": "digest", "days": args.days, "limit": args.limit}
    print(f"线程：{thread}")
    result = app.run_thread(thread, initial={"request": req}, decide=_make_decide(args))
    _print_result(thread, result)
    out = ((result.get("snap") or {}) and (result["snap"].values.get("receipt") or {}).get("output")) or ""
    if out and Path(out).exists():
        print("─" * 48)
        print(Path(out).read_text(encoding="utf-8"))


def _action_from_flags(args, gate: str | None) -> dict | None:
    pick = lambda flag: next((a for a in flag if a), None)  # noqa: E731
    if gate == "draft_review":
        if args.approve or args.send:
            return {"action": "send"}
        c = pick(args.revise)
        if c is not None:
            return {"action": "revise", "comment": c}
        if args.abort:
            return {"action": "abort", "comment": "人工放弃"}
        c = pick(args.reject)
        if c is not None:  # 在草稿审核处"驳回"就是"修改"
            return {"action": "revise", "comment": c}
        return None
    if gate in ("send", "send_approval"):
        if args.approve or args.send:
            return {"action": "approve"}
        if args.abort:
            return {"action": "abort", "comment": "人工放弃"}
        c = pick(args.reject) or pick(args.revise)
        if c is not None:
            return {"action": "reject", "comment": c}
        return None
    return None


def cmd_resume(args) -> None:
    info = app.inspect(args.thread)
    if not info["exists"]:
        print(f"线程不存在：{args.thread}")
        return
    gate = info["gate"]
    action = _action_from_flags(args, gate) if gate else None
    if gate and action is None:
        _hr(f"线程在闸门「{gate}」等待")
        if gate == "draft_review":
            _print_draft(info["snap"].values.get("draft") or {})
            print("用 --send / --revise \"意见\" / --abort 给出决定。")
        else:
            _print_send_params(app.pending_send_params(info["snap"]))
            print("用 --approve / --reject \"意见\" / --abort 给出决定。")
        return
    before_count = sum(1 for _ in metrics.iter_records(args.thread))
    if action is not None:
        app._record_decision(args.thread, gate, action, info["snap"])
    payload = Command(resume=action) if action is not None else None
    result = app.run_thread(args.thread, initial=payload, decide=_make_decide(args))
    delta = metrics.summarize(list(metrics.iter_records(args.thread))[before_count:])
    print(f"\n[恢复] 本次进程新增：LLM 调用 {delta['llm_calls']} 次，工具调用 {delta['tool_call_total']} 次"
          f"（其中缓存命中 {delta['tool_cached']} 次），token {delta['total_tokens']}")
    _print_result(args.thread, result)


def cmd_status(args) -> None:
    info = app.inspect(args.thread)
    if not info["exists"]:
        print(f"线程不存在：{args.thread}")
        return
    snap, values = info["snap"], info["snap"].values or {}
    _hr(f"线程 {args.thread}")
    print(f"进度：第 {max(info['step'], 0)} 步（超步号，-1 为输入检查点）")
    print(f"下一个节点：{', '.join(snap.next) if snap.next else '（已完成）'}")
    print(f"上一步是谁：{info['last_actor']}")
    print(f"意图：{values.get('intent')}　轮次：{values.get('rounds', 0)}　材料：{len(values.get('materials') or [])} 条")
    print(f"结果：{json.dumps(values.get('receipt') or {}, ensure_ascii=False)}")
    if (values.get("draft") or {}).get("path"):
        print(f"草稿：{values['draft']['path']}")
    if info["gate"] == "draft_review":
        _print_draft(values.get("draft") or {})
        print("状态：等待草稿审核（发送 / 修改 / 放弃）")
    elif info["gate"] in ("send", "send_approval"):
        _print_send_params(app.pending_send_params(snap))
        print("状态：等待发送确认")
    print("\n状态字段：")
    for name, rule, desc in _state_fields():
        v = values.get(name)
        size = len(json.dumps(v, ensure_ascii=False)) if v is not None else 0
        print(f"  {name:<10} {rule:<10} {size:>6} 字符  {desc}")


def _state_fields():
    from email_agent.state import STATE_FIELDS
    return STATE_FIELDS


def cmd_replay(args) -> None:
    data = app.replay(args.thread)
    if not data["snapshots"] and not data["audit"] and not data["approvals"]:
        print(f"线程不存在或没有记录：{args.thread}")
        return
    _hr(f"轨迹回放 {args.thread}")
    for s in data["snapshots"]:
        print(f"step {s['step']:>2}  {s['last_actor']:<22} → {'/'.join(s['next']) or 'END'}"
              f"{'   [闸门 ' + s['pending'] + ']' if s.get('pending') else ''}")
    _hr("人工审批记录")
    for a in data["approvals"]:
        print(f"{time.strftime('%H:%M:%S', time.localtime(a['ts']))}  {a['gate']:<14} {a['decision']:<8} {a['comment'] or ''}")
    _hr("审计事件")
    for rec in data["audit"]:
        parts = [f"{rec['event']}"] + [f"{k}={rec[k]}" for k in _KEY_FIELDS
                                        if k in rec and rec[k] not in (None, "", [])]
        print("  " + " ".join(parts))
    _hr("成本")
    print(json.dumps(data["metrics"], ensure_ascii=False, indent=2))


def cmd_cost(args) -> None:
    data = app.cost(args.thread)
    threads = data["threads"]
    if not threads:
        print(f"没有找到线程 {args.thread} 的运行记录。" if args.thread else "还没有任何运行记录。")
        return
    rows = []
    for t, s in threads.items():
        rows.append((t, s["llm_calls"], s["total_tokens"], s["tool_call_total"], s["active_ms"] / 1000))
    print(f"{'线程':<34} {'LLM调用':>7} {'token':>8} {'工具调用':>8} {'耗时(s)':>9}")
    for r in rows:
        print(f"{r[0]:<34} {r[1]:>7} {r[2]:>8} {r[3]:>8} {r[4]:>9.1f}")
    n = len(rows)
    print(f"{'平均':<34} {sum(r[1] for r in rows) / n:>7.1f} {sum(r[2] for r in rows) / n:>8.0f}"
          f" {sum(r[3] for r in rows) / n:>8.1f} {sum(r[4] for r in rows) / n:>9.1f}")


def cmd_graph(args) -> None:
    out = Path(args.out) if args.out else project_root() / "docs" / "architecture.mmd"
    text = app.export_graph(out)
    print(f"已导出：{out}\n\n{text}")


def cmd_check(args) -> None:
    print(json.dumps(app.check_mail(), ensure_ascii=False, indent=2))


def cmd_eval(args) -> None:
    script = project_root() / "evaluation" / "run_eval.py"
    tag = args.tag or time.strftime("%Y%m%d-%H%M%S")
    cmd = [sys.executable, str(script), "--tag", tag] + (["--arms", args.arms] if args.arms else [])
    raise SystemExit(subprocess.call(cmd))


def cmd_web(args) -> None:
    import uvicorn

    from email_agent.web import create_app
    url = f"http://{args.host}:{args.port}"
    print(f"网页端已启动：{url}  （Ctrl+C 停止）")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")


def cmd_threads(args) -> None:
    for t in metrics.all_threads():
        s = metrics.thread_summary(t)
        print(f"{t:<34} llm={s['llm_calls']:<3} tools={s['tool_call_total']:<3} tokens={s['total_tokens']:<7} events={s['events']}")


# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="main.py", description="邮件助手 Agent（模块四）")
    p.add_argument("--mock", action="store_true", help="用离线桩代替真实模型（不联网、不花 token）")
    p.add_argument("--mode", choices=["dual", "single"], default="dual", help="dual=双 Agent（正式）；single=单 Agent（基线）")
    p.add_argument("--workdir", default="", help="把 logs/temp/data 放到这个目录（评估、测试用）")
    p.add_argument("--fault", default="", choices=["", "crash_before_send", "crash_after_send"],
                   help="崩溃注入（演示跨进程恢复用）")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="写一封邮件并走完审批")
    r.add_argument("text", help="邮件需求")
    r.add_argument("--file", action="append", help="参考文件（可多次）")
    r.add_argument("--to", default="", help="收件人")
    r.add_argument("--style", default="", help="语气风格（默认正式）")
    r.add_argument("--attach", action="append", help="随邮件发送的附件（可多次）")
    r.add_argument("--points", default="", help="必须写进邮件的要点，分号分隔")
    r.add_argument("--thread", default="", help="指定线程号")
    r.add_argument("--pause", action="store_true", help="在闸门处停下退出（演示跨进程恢复）")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("digest", help="总结最近的收件箱")
    d.add_argument("--days", type=int, default=7)
    d.add_argument("--limit", type=int, default=20)
    d.add_argument("--thread", default="")
    d.add_argument("--pause", action="store_true")
    d.set_defaults(func=cmd_digest)

    s = sub.add_parser("resume", help="恢复一个线程并带上人的决定")
    s.add_argument("thread")
    s.add_argument("--send", action="store_true", help="草稿通过，进入发送确认")
    s.add_argument("--approve", action="store_true", help="同意发送（第二次确认）")
    s.add_argument("--revise", action="append", default=[], help="修改意见，退回重写")
    s.add_argument("--reject", action="append", default=[], help="驳回意见")
    s.add_argument("--abort", action="store_true", help="放弃")
    s.add_argument("--pause", action="store_true")
    s.set_defaults(func=cmd_resume)

    for name, func, help_ in (("status", cmd_status, "查看线程进度与待审批参数"),
                              ("replay", cmd_replay, "轨迹回放"),
                              ("cost", cmd_cost, "成本报告")):
        q = sub.add_parser(name, help=help_)
        if name == "cost":
            q.add_argument("thread", nargs="?", default=None)
        else:
            q.add_argument("thread")
        q.set_defaults(func=func)

    g = sub.add_parser("graph", help="导出编排图")
    g.add_argument("--out", default="")
    g.set_defaults(func=cmd_graph)
    sub.add_parser("check", help="邮箱连接自检").set_defaults(func=cmd_check)
    e = sub.add_parser("eval", help="跑评估集")
    e.add_argument("--tag", default="")
    e.add_argument("--arms", default="", help="只跑某一组：single 或 dual")
    e.set_defaults(func=cmd_eval)
    sub.add_parser("threads", help="列出所有线程").set_defaults(func=cmd_threads)
    w = sub.add_parser("web", help="启动网页端（左栏会话记录，中间时间线与输入框）")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8000)
    w.set_defaults(func=cmd_web)
    return p


def main(argv=None) -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    import os

    args = build_parser().parse_args(argv)
    if args.mock:
        os.environ["LLM_MODE"] = "mock"
    if args.workdir:
        os.environ["EMAIL_AGENT_WORKDIR"] = args.workdir
    rt = get_runtime(args.mode)
    rt.fault = args.fault
    security.on_audit(_echo_audit)
    args.func(args)
