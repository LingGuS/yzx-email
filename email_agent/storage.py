"""自有持久化：幂等账本、审批记录、步骤快照、材料落盘。

与 LangGraph 的检查点分库存放（agent.db 归框架，ledger.db 归本项目），都在 data/ 下。
检查点负责"从哪继续"，快照表负责"看得见"：
每一步的进度、下一个节点、完整状态、上一步是谁。
"""

import json
import sqlite3
import threading
import time
from pathlib import Path

from email_agent.config import get_settings, rt_path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
    dedup_key  TEXT PRIMARY KEY,
    thread_id  TEXT NOT NULL,
    tool       TEXT NOT NULL,
    args_json  TEXT NOT NULL,
    status     TEXT NOT NULL,           -- pending / done
    result_json TEXT,
    created_at REAL,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id   TEXT NOT NULL,
    gate        TEXT NOT NULL,          -- draft_review / send
    dedup_key   TEXT,
    decision    TEXT NOT NULL,          -- send / revise / abort / approve / reject
    comment     TEXT,
    params_json TEXT,
    ts          REAL
);
CREATE TABLE IF NOT EXISTS snapshots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id   TEXT NOT NULL,
    step        INTEGER NOT NULL,         -- LangGraph 超步号（-1 是输入检查点）
    next_json   TEXT,
    state_json  TEXT,
    last_actor  TEXT,
    pending     TEXT,
    ts          REAL,
    UNIQUE(thread_id, step)
);
CREATE INDEX IF NOT EXISTS idx_snap_thread ON snapshots(thread_id, step);
CREATE INDEX IF NOT EXISTS idx_appr ON approvals(thread_id, dedup_key);
"""


class Store:
    """一个连接 + 一把锁，够用：单机、单进程写，评估时多进程各用各的 workdir。"""

    def __init__(self, path: Path | str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.executescript(_SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ---------- 幂等账本 ----------
    def ledger_get(self, key: str) -> dict | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM ledger WHERE dedup_key = ?", (key,)).fetchone()
        return dict(row) if row else None

    def ledger_reserve(self, key: str, thread_id: str, tool: str, args_json: str) -> bool:
        """为写工具占位。返回 False 表示这个键已被占（done 或正在 pending）。"""
        now = time.time()
        with self._lock:
            row = self.conn.execute("SELECT status FROM ledger WHERE dedup_key = ?", (key,)).fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO ledger (dedup_key, thread_id, tool, args_json, status,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                    (key, thread_id, tool, args_json, now, now))
                self.conn.commit()
                return True
            if row["status"] == "failed":  # 上次明确失败，允许重新占位
                self.conn.execute(
                    "UPDATE ledger SET status = 'pending', result_json = NULL, updated_at = ?"
                    " WHERE dedup_key = ?", (now, key))
                self.conn.commit()
                return True
        return False

    def ledger_finish(self, key: str, status: str, result: dict | None, thread_id: str = "",
                      tool: str = "", args_json: str = "{}") -> None:
        """落账。读工具没有占位步骤，所以这里是 upsert。"""
        now = time.time()
        with self._lock:
            self.conn.execute(
                "INSERT INTO ledger (dedup_key, thread_id, tool, args_json, status, result_json,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(dedup_key) DO UPDATE SET status = excluded.status,"
                " result_json = excluded.result_json, updated_at = excluded.updated_at",
                (key, thread_id, tool, args_json, status,
                 json.dumps(result, ensure_ascii=False) if result is not None else None, now, now))
            self.conn.commit()

    # ---------- 审批记录（审批与执行分离：这里只记账，不执行）----------
    def approval_record(self, thread_id: str, gate: str, decision: str, comment: str = "",
                        dedup_key: str | None = None, params: dict | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO approvals (thread_id, gate, dedup_key, decision, comment,"
                " params_json, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (thread_id, gate, dedup_key, decision, comment,
                 json.dumps(params, ensure_ascii=False) if params is not None else None,
                 time.time()),
            )
            self.conn.commit()

    def approval_granted(self, thread_id: str, dedup_key: str) -> bool:
        """某个待发送参数是否被人明确批准过（且之后没有被驳回）。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT decision FROM approvals WHERE thread_id = ? AND dedup_key = ?"
                " ORDER BY id DESC LIMIT 1", (thread_id, dedup_key),
            ).fetchone()
        return bool(row) and row["decision"] == "approve"

    def approval_list(self, thread_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT gate, decision, comment, ts FROM approvals WHERE thread_id = ? ORDER BY id",
                (thread_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- 步骤快照（LangGraph 每个超步落一次盘，这里做成人能读的镜像）----------
    def snapshot_save(self, thread_id: str, step: int, next_nodes: list[str], state: dict,
                      last_actor: str, pending: str | None = None) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO snapshots (thread_id, step, next_json, state_json, last_actor,"
                " pending, ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (thread_id, step, json.dumps(next_nodes, ensure_ascii=False),
                 json.dumps(state, ensure_ascii=False, default=str), last_actor, pending,
                 time.time()),
            )
            self.conn.commit()

    def snapshot_last_step(self, thread_id: str) -> int:
        """已经镜像到快照表的最大超步号；没有记录返回 -2（输入检查点是 -1）。"""
        with self._lock:
            row = self.conn.execute(
                "SELECT MAX(step) AS n FROM snapshots WHERE thread_id = ?", (thread_id,)
            ).fetchone()
        return int(row["n"]) if row and row["n"] is not None else -2

    def snapshot_list(self, thread_id: str) -> list[dict]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT step, next_json, last_actor, pending, ts FROM snapshots"
                " WHERE thread_id = ? ORDER BY step", (thread_id,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["next"] = json.loads(d.pop("next_json") or "[]")
            out.append(d)
        return out

    def thread_list(self) -> list[dict]:
        """网页左栏的会话记录：每个线程取最近写入的一条快照，按时间倒序。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT s.thread_id, s.step, s.state_json, s.pending, s.ts FROM snapshots s"
                " JOIN (SELECT thread_id, MAX(id) AS id FROM snapshots GROUP BY thread_id) m"
                " ON s.id = m.id ORDER BY s.ts DESC"
            ).fetchall()
        out = []
        for r in rows:
            try:
                state = json.loads(r["state_json"] or "{}")
            except json.JSONDecodeError:
                state = {}
            out.append({"thread": r["thread_id"], "step": r["step"], "pending": r["pending"],
                        "ts": r["ts"], "state": state})
        return out


def open_store() -> Store:
    return Store(rt_path(get_settings().ledger_path))


def open_checkpointer():
    """LangGraph 检查点：SqliteSaver 落盘到 data/agent.db，跨进程可恢复。"""
    from langgraph.checkpoint.sqlite import SqliteSaver

    db = rt_path(get_settings().db_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), timeout=30, check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver, conn


def materials_dir(thread_id: str) -> Path:
    d = rt_path(f"{get_settings().data_dir}/materials/{thread_id}")
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_material(thread_id: str, name: str, text: str) -> Path:
    """材料正文落盘。状态里只放引用（kind/ref/title/chars），不塞全文。"""
    path = materials_dir(thread_id) / f"{name}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def load_material(thread_id: str, ref: str) -> str:
    return (materials_dir(thread_id) / f"{ref}.txt").read_text(encoding="utf-8")
