"""真正的跨进程：每个命令都是一个独立的 Python 进程，靠 SQLite 检查点接续。"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env(tmp_path):
    return {**os.environ, "EMAIL_AGENT_WORKDIR": str(tmp_path / "rt"), "LLM_MODE": "mock",
            "MAIL_MODE": "fixture", "MAIL_SEND_MODE": "sink", "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8", "ALLOWED_READ_DIRS": "uploads,evaluation/fixtures/uploads"}


def _cli(env, *args, fault=""):
    cmd = [sys.executable, str(ROOT / "main.py"), "--mock"] + (["--fault", fault] if fault else []) + list(args)
    return subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180)


def _outbox(tmp_path):
    box = tmp_path / "rt" / "temp" / "outbox"
    return sorted(box.glob("*.eml")) if box.exists() else []


def test_pause_resume_approve_across_three_processes(tmp_path):
    env = _env(tmp_path)
    p1 = _cli(env, "run", "跨进程恢复测试", "--to", "a@example.com", "--points", "报价", "--pause", "--thread", "x1")
    assert "闸门 draft_review" in p1.stdout, p1.stdout + p1.stderr
    p2 = _cli(env, "resume", "x1", "--send", "--pause")
    assert "闸门 send" in p2.stdout and "LLM 调用 0 次" in p2.stdout, p2.stdout + p2.stderr
    assert '"to": "a@example.com"' in p2.stdout  # 发送前展示的是结构化参数
    assert not _outbox(tmp_path)
    p3 = _cli(env, "resume", "x1", "--approve")
    assert "结束：sent" in p3.stdout and "LLM 调用 0 次" in p3.stdout, p3.stdout + p3.stderr
    assert len(_outbox(tmp_path)) == 1
    assert "（已完成）" in _cli(env, "status", "x1").stdout


def test_crash_after_send_is_recovered_without_resending(tmp_path):
    env = _env(tmp_path)
    _cli(env, "run", "崩溃演练", "--to", "b@example.com", "--points", "交付", "--pause", "--thread", "x2")
    _cli(env, "resume", "x2", "--send", "--pause")
    crashed = _cli(env, "resume", "x2", "--approve", fault="crash_after_send")
    assert crashed.returncode != 0 and len(_outbox(tmp_path)) == 1  # 副作用已发生，账本没来得及提交
    status = _cli(env, "status", "x2")
    assert "下一个节点：send" in status.stdout
    recovered = _cli(env, "resume", "x2", "--approve")
    assert "结束：sent" in recovered.stdout and "recovered=True" in recovered.stdout, recovered.stdout
    assert len(_outbox(tmp_path)) == 1  # 没有第二次副作用


def test_crash_before_send_resumes_from_send_node(tmp_path):
    env = _env(tmp_path)
    _cli(env, "run", "执行前崩溃", "--to", "c@example.com", "--points", "报价", "--pause", "--thread", "x3")
    _cli(env, "resume", "x3", "--send", "--pause")
    crashed = _cli(env, "resume", "x3", "--approve", fault="crash_before_send")
    assert crashed.returncode != 0 and not _outbox(tmp_path)
    assert "结束：sent" in _cli(env, "resume", "x3", "--approve").stdout
    assert len(_outbox(tmp_path)) == 1
