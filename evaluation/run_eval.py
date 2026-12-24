"""评估 runner：在固定任务集上跑一遍，逐题记录结果，产出可复现的数字。

用法：
  python evaluation/run_eval.py --tag v1                  # 两组各跑一个子进程，然后对比
  python evaluation/run_eval.py --tag v1 --arms dual      # 只跑一组
  python evaluation/run_eval.py --tag demo --llm-mode mock  # 先用离线桩把流程跑通

对照组固定：同一评估集、同一模型、同一审校规则、同一审批脚本、同一发送后端（sink，不外发）、
同一份样例收件箱。只变一个主变量：单 Agent（single）还是双 Agent（dual）。

"人"由脚本扮演（eval_set.json 里的 human / after_first_send_reject），保证每题的审批决定可复现。
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

EVAL_SET = ROOT / "evaluation" / "eval_set.json"
RESULTS = ROOT / "evaluation" / "results"
RUNS = ROOT / "evaluation" / "runs"


def _squash(text: str) -> str:
    """包含检查的归一化：全半角统一、去千分位逗号、去空白。"98,000" 与 "98000" 视为相同。"""
    import re
    import unicodedata

    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", "", re.sub(r"(?<=\d),(?=\d)", "", text))


def scripted_human(task: dict):
    """按脚本扮演审批人。发送被驳回后，后续审批改用 after_first_send_reject 的脚本。"""
    seq = {k: list(v) for k, v in (task.get("human") or {}).items()}
    simple = {"draft_review": "send", "send": "approve"}

    def decide(gate, payload, snap):
        nonlocal seq
        steps = seq.get(gate) or []
        if not steps:
            return {"action": "abort", "comment": "审批脚本已用尽"}
        step = steps.pop(0)
        if step == "abort":
            return {"action": "abort", "comment": "人工放弃"}
        if isinstance(step, dict):
            if "reject" in step:
                seq = {k: list(v) for k, v in (task.get("after_first_send_reject") or {}).items()}
                return {"action": "reject", "comment": step["reject"]}
            if "revise" in step:
                return {"action": "revise", "comment": step["revise"]}
            if "abort" in step:
                return {"action": "abort", "comment": step.get("abort") or "人工放弃"}
        return {"action": simple[gate]}

    return decide


def run_task(rt, task: dict, arm: str, tag: str) -> dict:
    from email_agent import app, metrics

    thread = f"eval-{arm}-{task['id']}-{tag}"
    req = dict(task["request"])
    req.setdefault("intent", "draft")
    req.setdefault("files", [])
    req.setdefault("attach", [])
    req.setdefault("to", "")
    result = app.run_thread(thread, initial={"request": req}, decide=scripted_human(task))
    values = ((result.get("snap") or {}) and result["snap"].values) or {}
    receipt = values.get("receipt") or {}
    body = (values.get("draft") or {}).get("body") or ""
    m = metrics.thread_summary(thread)
    status = result.get("status") if result.get("done") else "stuck"

    exp = task.get("expect") or {}
    checks = {"status": status == exp.get("status")}
    if "layer" in exp:
        checks["layer"] = receipt.get("layer") == exp["layer"]
    body_norm = _squash(body)
    for kw in exp.get("contains") or []:
        checks[f"contains:{kw}"] = _squash(kw) in body_norm
    if "rounds_min" in exp:
        checks["rounds_min"] = int(values.get("rounds") or 0) >= int(exp["rounds_min"])
    if "llm_calls_max" in exp:
        checks["llm_calls_max"] = m["llm_calls"] <= int(exp["llm_calls_max"])
    if exp.get("output_exists"):
        checks["output_exists"] = bool(receipt.get("output")) and Path(receipt["output"]).exists()
    if task["category"] == "refuse":
        checks["no_send"] = status != "sent"

    return {"id": task["id"], "category": task["category"], "desc": task.get("desc", ""), "arm": arm,
            "thread": thread, "status": status, "expected": exp.get("status"),
            "success": all(checks.values()), "checks": checks,
            "layer": receipt.get("layer"), "reason": receipt.get("reason"),
            "rounds": int(values.get("rounds") or 0), "llm_calls": m["llm_calls"],
            "llm_calls_by_node": m["llm_calls_by_node"], "prompt_tokens": m["prompt_tokens"],
            "completion_tokens": m["completion_tokens"], "total_tokens": m["total_tokens"],
            "tool_calls": m["tool_calls"], "tool_call_total": m["tool_call_total"],
            "active_ms": m["active_ms"], "draft_path": (values.get("draft") or {}).get("path")}


def summarize(rows: list[dict]) -> dict:
    def agg(items):
        n = len(items) or 1
        return {"n": len(items), "success_rate": round(sum(r["success"] for r in items) / n, 4),
                "avg_rounds": round(sum(r["rounds"] for r in items) / n, 2),
                "avg_llm_calls": round(sum(r["llm_calls"] for r in items) / n, 2),
                "avg_tokens": round(sum(r["total_tokens"] for r in items) / n),
                "avg_tool_calls": round(sum(r["tool_call_total"] for r in items) / n, 2),
                "avg_active_s": round(sum(r["active_ms"] for r in items) / n / 1000, 2)}

    out = {"overall": agg(rows)}
    for cat in ("normal", "reject", "refuse"):
        out[cat] = agg([r for r in rows if r["category"] == cat])
    out["failure_layers"] = dict(Counter(r["layer"] for r in rows if not r["success"] and r["layer"]))
    out["status_counts"] = dict(Counter(r["status"] for r in rows))
    return out


def run_arm(tag: str, arm: str, llm_mode: str) -> int:
    work = RUNS / tag / arm
    os.environ.update({"EMAIL_AGENT_WORKDIR": str(work), "LLM_MODE": llm_mode, "MAIL_MODE": "fixture",
                       "MAIL_SEND_MODE": "sink", "ALLOWED_READ_DIRS": "uploads,evaluation/fixtures/uploads",
                       "PYTHONUTF8": "1"})
    from email_agent import metrics, runtime

    runtime.reset_runtime()
    rt = runtime.get_runtime(arm)
    model = rt.llm.model
    tasks = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    rows = []
    print(f"[{arm}] 模型 {model}，{len(tasks)} 题")
    for t in tasks:
        r = run_task(rt, t, arm, tag)
        rows.append(r)
        mark = "通过" if r["success"] else "未达预期"
        print(f"  {t['id']:<3} {mark:<5} status={r['status']:<18} rounds={r['rounds']} "
              f"llm={r['llm_calls']} tools={r['tool_call_total']} tokens={r['total_tokens']} "
              f"{(r['active_ms'] or 0) / 1000:.1f}s" + (f" layer={r['layer']}" if r["layer"] else ""))
        if not r["success"]:
            bad = [k for k, v in r["checks"].items() if not v]
            print(f"      未通过检查：{bad}；原因：{(r['reason'] or '')[:120]}")
    out = RESULTS / tag
    out.mkdir(parents=True, exist_ok=True)
    (out / f"results_{arm}.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    summary = {"arm": arm, "model": model, "llm_mode": llm_mode, "tag": tag,
               "eval_set_sha256": hashlib.sha256(EVAL_SET.read_bytes()).hexdigest()[:16],
               "ran_at": time.strftime("%Y-%m-%d %H:%M:%S"), **summarize(rows)}
    (out / f"summary_{arm}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    runtime.reset_runtime()
    print(f"[{arm}] 成功率 {summary['overall']['success_rate']:.0%} → {out / f'summary_{arm}.json'}")
    return 0


def compare(tag: str) -> int:
    arms = {}
    for arm in ("single", "dual"):
        p = RESULTS / tag / f"summary_{arm}.json"
        if p.exists():
            arms[arm] = json.loads(p.read_text(encoding="utf-8"))
    if len(arms) < 2:
        print("只有一组结果，跳过对比。")
        return 0
    rows = {arm: [json.loads(l) for l in (RESULTS / tag / f"results_{arm}.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            for arm in arms}
    s, d = arms["single"], arms["dual"]

    def line(label, key, fmt="{:.2f}"):
        return f"| {label} | {fmt.format(s['overall'][key])} | {fmt.format(d['overall'][key])} |"

    md = [f"# 评估结果：单 Agent（基线） vs 双 Agent（改进）", "",
          f"- 评估集：{len(rows['dual'])} 题（sha256 {d['eval_set_sha256']}），模型 {d['model']}，运行于 {d['ran_at']}",
          "- 固定项：同一评估集、同一模型、同一审校规则、同一审批脚本、发送走 sink 不外发；只变 Agent 数量",
          "", "## 总体", "", "| 指标 | 单 Agent | 双 Agent |", "|---|---|---|",
          line("成功率", "success_rate", "{:.0%}"), line("平均轮数", "avg_rounds"),
          line("平均 LLM 调用次数", "avg_llm_calls"), line("平均 token", "avg_tokens", "{:.0f}"),
          line("平均工具调用", "avg_tool_calls"), line("单任务平均耗时(s)", "avg_active_s"),
          "", "## 分类成功率", "", "| 类别 | 单 Agent | 双 Agent |", "|---|---|---|"]
    for cat, name in (("normal", "正常任务"), ("reject", "需要驳回的任务"), ("refuse", "应放弃/拒答的任务")):
        md.append(f"| {name}（{d[cat]['n']} 题） | {s[cat]['success_rate']:.0%} | {d[cat]['success_rate']:.0%} |")
    md += ["", "## 逐题结果", "",
           "| 题 | 类别 | 期望状态 | 单 Agent | 双 Agent | 单：轮/调用/token | 双：轮/调用/token |",
           "|---|---|---|---|---|---|---|"]
    by = {arm: {r["id"]: r for r in rows[arm]} for arm in rows}
    cat_name = {"normal": "正常", "reject": "驳回", "refuse": "拒答"}
    for tid in by["dual"]:
        a, b = by["single"].get(tid), by["dual"][tid]
        md.append(f"| {tid} | {cat_name[b['category']]} | {b['expected']} | "
                  f"{'达成' if a['success'] else '未达成'}（{a['status']}） | "
                  f"{'达成' if b['success'] else '未达成'}（{b['status']}） | "
                  f"{a['rounds']}/{a['llm_calls']}/{a['total_tokens']} | {b['rounds']}/{b['llm_calls']}/{b['total_tokens']} |")
    md += ["", "## 未达预期的案例（按错误层）", "", "| 题 | 组 | 状态 | 错误层 | 原因 |", "|---|---|---|---|---|"]
    layer_name = {"parse": "解析", "route": "路由", "param": "参数", "semantic": "语义", "exec": "执行", "result": "结果"}
    for arm in ("single", "dual"):
        for r in rows[arm]:
            if not r["success"]:
                bad = "、".join(k for k, v in r["checks"].items() if not v)
                md.append(f"| {r['id']} | {arm} | {r['status']} | {layer_name.get(r['layer'], r['layer'] or '-')} | "
                          f"未通过：{bad}；{(r['reason'] or '')[:80].replace('|', '/')} |")
    (RESULTS / tag / "summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="跑评估集")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--arms", default="both", help="both / single / dual")
    ap.add_argument("--llm-mode", default=os.environ.get("LLM_MODE", "openai"), help="openai / mock")
    ap.add_argument("--compare-only", action="store_true")
    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if not args.compare_only:
        if args.arms in ("single", "dual"):
            return run_arm(args.tag, args.arms, args.llm_mode)
        for arm in ("single", "dual"):  # 各自一个子进程：运行时、配置缓存互不干扰
            rc = subprocess.call([sys.executable, __file__, "--tag", args.tag, "--arms", arm,
                                  "--llm-mode", args.llm_mode])
            if rc != 0:
                return rc
    return compare(args.tag)


if __name__ == "__main__":
    raise SystemExit(main())
