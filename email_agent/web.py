"""网页端：FastAPI + 一个原生页面。

后端不做任何新业务：推进、恢复、审批记账都走 app.py 里命令行用的那几个函数。
网页只是换了一种"人机接口"——闸门处的决定从终端输入变成了按钮，流程照样在每个闸门停下，
状态照样在 SQLite 检查点里，所以刷新页面、重启服务之后都能从断点继续。

布局：左栏是会话记录，中间是时间线和输入框。
"""

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from langgraph.types import Command
from pydantic import BaseModel

from email_agent import app as flow
from email_agent import timeline
from email_agent.config import get_settings, rt_path

logger = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
ALLOWED_DECISIONS = {
    "draft_review": {"send", "revise", "abort"},
    "send": {"approve", "reject", "abort"},
    "send_approval": {"approve", "reject", "abort"},
}


class Jobs:
    """每个线程最多一个在跑的任务；多了会抢同一份检查点。"""

    def __init__(self, workers: int = 2):
        self.pool = ThreadPoolExecutor(max_workers=workers)
        self._lock = threading.Lock()
        self.busy: set[str] = set()
        self.errors: dict[str, str] = {}

    def is_busy(self, thread: str) -> bool:
        with self._lock:
            return thread in self.busy

    def submit(self, thread: str, payload, before_submit=None) -> bool:
        with self._lock:
            if thread in self.busy:
                return False
            if before_submit is not None:
                before_submit()
            self.busy.add(thread)
            self.errors.pop(thread, None)
        self.pool.submit(self._run, thread, payload)
        return True

    def _run(self, thread: str, payload) -> None:
        try:
            flow.run_thread(thread, initial=payload)
        except Exception as e:  # 任务里的异常不能把服务带崩
            logger.exception("线程 %s 运行异常", thread)
            self.errors[thread] = f"{type(e).__name__}: {e}"
        finally:
            with self._lock:
                self.busy.discard(thread)


class NewThread(BaseModel):
    intent: str = "draft"
    text: str = ""
    to: str = ""
    style: str = ""
    files: list[str] = []
    attach: list[str] = []
    days: int = 7
    limit: int = 20
    points: list[str] = []


class Decision(BaseModel):
    action: str
    comment: str = ""


def _safe_name(name: str) -> str:
    name = Path(name or "file").name
    return re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", name).strip("._") or "file"


def create_app() -> FastAPI:
    api = FastAPI(title="邮件助手 Agent", docs_url=None, redoc_url=None)
    jobs = Jobs()

    @api.get("/api/config")
    def config():
        s = get_settings()
        return {"llm_mode": s.llm_mode, "model": s.llm_model, "mail_mode": s.mail_mode,
                "mail_send_mode": s.mail_send_mode, "mail_user": s.mail_user,
                "max_rounds": s.max_rounds, "max_llm_calls": s.max_llm_calls}

    @api.get("/api/threads")
    def list_threads():
        out = []
        for row in flow.get_runtime().store.thread_list():
            st = row["state"]
            req = st.get("request") or {}
            receipt = st.get("receipt") or {}
            out.append({"thread": row["thread"], "intent": st.get("intent", "draft"),
                        "title": (req.get("text") or "收件箱总结")[:40],
                        "status": receipt.get("status", "running"), "gate": row["pending"],
                        "step": row["step"], "busy": jobs.is_busy(row["thread"]),
                        "updated_at": row["ts"]})
        return out

    @api.post("/api/threads", status_code=201)
    def new_thread(body: NewThread):
        req = body.model_dump()
        thread = flow.new_thread_id("w")
        if not jobs.submit(thread, {"request": req}):
            raise HTTPException(409, "线程正在运行")
        return {"thread": thread}

    @api.get("/api/threads/{thread}")
    def thread_detail(thread: str):
        data = timeline.build(thread)
        if data.get("exists"):
            data["busy"] = jobs.is_busy(thread)
            data["error"] = jobs.errors.get(thread)
        return data

    @api.post("/api/threads/{thread}/decision")
    def decide(thread: str, body: Decision):
        info = flow.inspect(thread)
        if not info["exists"]:
            raise HTTPException(404, "线程不存在")
        gate = info["gate"]
        if not gate:
            raise HTTPException(409, "这个线程不在闸门处，没有待处理的决定")
        if body.action not in ALLOWED_DECISIONS.get(gate, set()):
            raise HTTPException(400, f"闸门「{gate}」不接受操作 {body.action}")
        decision = {"action": body.action, "comment": body.comment}
        # 先确认线程空闲再记账并恢复，避免并发双击写入多余审批记录
        if not jobs.submit(
            thread,
            Command(resume=decision),
            before_submit=lambda: flow._record_decision(thread, gate, decision, info["snap"]),
        ):
            raise HTTPException(409, "线程正在运行")
        return {"ok": True}

    @api.post("/api/upload")
    async def upload(files: list[UploadFile] = File(...)):
        s = get_settings()
        dest = rt_path(s.uploads_dir)
        dest.mkdir(parents=True, exist_ok=True)
        saved = []
        for f in files:
            name = _safe_name(f.filename or "file")
            if Path(name).suffix.lower().lstrip(".") not in s.allowed_ext_list:
                raise HTTPException(400, f"不支持的文件类型：{name}（支持 {', '.join(s.allowed_ext_list)}）")
            data = await f.read()
            if len(data) > s.max_file_mb * 1024 * 1024:
                raise HTTPException(400, f"文件过大：{name}（上限 {s.max_file_mb}MB）")
            # 每次上传一个子目录：既避免重名覆盖，又让邮件附件保留原始文件名
            stamp = time.strftime("%Y%m%d-%H%M%S")
            folder, n = dest / stamp, 1
            while (folder / name).exists():  # 同一秒内传了同名文件：加序号
                n += 1
                folder = dest / f"{stamp}-{n}"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / name
            path.write_bytes(data)
            saved.append({"path": str(path), "name": name, "bytes": len(data)})
        return {"files": saved}

    api.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

    @api.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    api.state.jobs = jobs
    return api


def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn

    uvicorn.run(create_app(), host=host, port=port, log_level="warning")
