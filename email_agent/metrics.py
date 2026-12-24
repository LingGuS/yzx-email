"""观测与成本：每次模型调用、工具调用、流程事件各记一行 JSON（logs/metrics.jsonl）。

跨进程恢复后要接着计数，所以汇总一律从文件重算，不在内存里累加。
"""

import json
import threading
import time
from pathlib import Path

from email_agent.config import get_settings, rt_path

_lock = threading.Lock()  # 网页端多个线程并发跑，追加写要串行


def _file() -> Path:
    return rt_path(f"{get_settings().logs_dir}/metrics.jsonl")


def record(thread_id: str, kind: str, **fields) -> None:
    rec = {"ts": round(time.time(), 3), "thread": thread_id, "kind": kind, **fields}
    f = _file()
    with _lock:
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def record_llm(thread_id: str, node: str, prompt_tokens: int, completion_tokens: int,
               latency_ms: int, model: str) -> None:
    record(thread_id, "llm", node=node, prompt_tokens=prompt_tokens,
           completion_tokens=completion_tokens, latency_ms=latency_ms, model=model)


def record_tool(thread_id: str, tool: str, latency_ms: int, ok: bool, cached: bool = False) -> None:
    record(thread_id, "tool", tool=tool, latency_ms=latency_ms, ok=ok, cached=cached)


def record_run(thread_id: str, event: str, **fields) -> None:
    """流程事件：start / resume / gate / end。"""
    record(thread_id, "run", event=event, **fields)


def iter_records(thread_id: str | None = None):
    f = _file()
    if not f.exists():
        return
    with f.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if thread_id is None or rec.get("thread") == thread_id:
                yield rec


def summarize(records) -> dict:
    """把一组记录汇总成单任务成本口径：调用次数、token、耗时。

    耗时给两个数：duration_ms 是首尾时间差（含等人审批的时间）；
    active_ms 只累计进程在跑的时段（start/resume 到 end/paused），跨进程恢复也能接着算。
    """
    s = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
         "tool_calls": {}, "tool_call_total": 0, "tool_cached": 0, "events": [],
         "first_ts": None, "last_ts": None, "duration_ms": 0, "active_ms": 0,
         "llm_calls_by_node": {}}
    open_ts = None
    for r in records:
        ts = r.get("ts")
        if ts is not None:
            s["first_ts"] = ts if s["first_ts"] is None else min(s["first_ts"], ts)
            s["last_ts"] = ts if s["last_ts"] is None else max(s["last_ts"], ts)
        k = r.get("kind")
        if k == "llm":
            s["llm_calls"] += 1
            s["prompt_tokens"] += r.get("prompt_tokens") or 0
            s["completion_tokens"] += r.get("completion_tokens") or 0
            s["total_tokens"] += (r.get("prompt_tokens") or 0) + (r.get("completion_tokens") or 0)
            node = r.get("node", "?")
            s["llm_calls_by_node"][node] = s["llm_calls_by_node"].get(node, 0) + 1
        elif k == "tool":
            name = r.get("tool", "?")
            s["tool_calls"][name] = s["tool_calls"].get(name, 0) + 1
            s["tool_call_total"] += 1
            if r.get("cached"):
                s["tool_cached"] += 1
        elif k == "run":
            ev = r.get("event")
            s["events"].append(ev)
            if ev in ("start", "resume"):
                open_ts = ts
            elif ev in ("end", "paused") and open_ts is not None:
                s["active_ms"] += int((ts - open_ts) * 1000)
                open_ts = None
    if s["first_ts"] is not None:
        s["duration_ms"] = int((s["last_ts"] - s["first_ts"]) * 1000)
    return s


def thread_summary(thread_id: str, since_ts: float | None = None) -> dict:
    return summarize(r for r in iter_records(thread_id) if since_ts is None or r["ts"] >= since_ts)


def all_threads() -> list[str]:
    seen, out = set(), []
    for r in iter_records():
        t = r.get("thread")
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out
