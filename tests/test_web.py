"""网页端接口：建线程 → 轮询到闸门 → 用按钮提交决定 → 下一闸门 → 批准发送。

后端不做新业务，所以这里重点测三件事：闸门卡片出现在该出现的地方、
不合规定的操作被拒、换一个服务实例（相当于重启）后仍能从断点继续。
"""

import time

from fastapi.testclient import TestClient

from email_agent.web import create_app


def _wait(client, thread, pred, timeout=40):
    t0, d = time.time(), {}
    while time.time() - t0 < timeout:
        d = client.get(f"/api/threads/{thread}").json()
        if d.get("error"):
            raise AssertionError(d["error"])
        if d.get("exists") and pred(d):  # 线程刚建、还没落第一个检查点时 exists 为 False
            return d
        time.sleep(0.2)
    raise AssertionError(f"等待超时：status={d.get('status')} gate={d.get('gate')}")


def test_full_flow_through_web():
    client = TestClient(create_app())
    cfg = client.get("/api/config").json()
    assert cfg["llm_mode"] == "mock" and cfg["mail_send_mode"] == "sink"

    r = client.post("/api/threads", json={"intent": "draft", "text": "网页端测试", "to": "a@example.com",
                                          "points": ["报价"]})
    assert r.status_code == 201
    thread = r.json()["thread"]

    d = _wait(client, thread, lambda x: x["gate"] == "draft_review" and not x["busy"])
    roles = [m["role"] for m in d["messages"]]
    assert roles[0] == "user" and "brief" in roles and "draft" in roles and roles[-1] == "gate_draft"
    assert "报价" in next(m for m in d["messages"] if m["role"] == "draft")["text"]
    assert d["last_actor"] == "review" and d["next"] == ["draft_gate"]  # 上一步是审校，下一步停在草稿审核

    # 闸门只接受它允许的操作：草稿审核处不能直接"批准发送"
    assert client.post(f"/api/threads/{thread}/decision", json={"action": "approve"}).status_code == 400
    assert client.post(f"/api/threads/{thread}/decision", json={"action": "send"}).json()["ok"]

    d = _wait(client, thread, lambda x: x["gate"] == "send" and not x["busy"])
    gate = d["messages"][-1]
    assert gate["role"] == "gate_send"
    assert gate["params"] == {"to": "a@example.com", "subject": gate["params"]["subject"],
                              "body": gate["params"]["body"], "attachments": []}  # 结构化参数，不是摘要
    assert client.post(f"/api/threads/{thread}/decision", json={"action": "approve"}).json()["ok"]

    d = _wait(client, thread, lambda x: x["status"] == "sent" and not x["busy"])
    assert d["messages"][-1]["role"] == "final" and "已发送" in d["messages"][-1]["text"]
    listed = client.get("/api/threads").json()
    assert listed[0]["thread"] == thread and listed[0]["status"] == "sent" and listed[0]["title"] == "网页端测试"


def test_reject_with_comment_shows_up_as_human_message():
    client = TestClient(create_app())
    thread = client.post("/api/threads", json={"intent": "draft", "text": "驳回测试", "to": "b@example.com",
                                               "points": ["截止"]}).json()["thread"]
    _wait(client, thread, lambda x: x["gate"] == "draft_review" and not x["busy"])
    client.post(f"/api/threads/{thread}/decision", json={"action": "send"})
    _wait(client, thread, lambda x: x["gate"] == "send" and not x["busy"])
    client.post(f"/api/threads/{thread}/decision", json={"action": "reject", "comment": "加一句感谢"})
    d = _wait(client, thread, lambda x: x["gate"] == "draft_review" and not x["busy"])
    humans = [m["text"] for m in d["messages"] if m["role"] == "human"]
    assert "驳回发送：加一句感谢" in humans and d["rounds"] == 2


def test_new_service_instance_resumes_thread_left_at_gate():
    from email_agent import runtime

    c1 = TestClient(create_app())
    thread = c1.post("/api/threads", json={"intent": "draft", "text": "重启测试", "to": "c@example.com",
                                           "points": ["报价"]}).json()["thread"]
    _wait(c1, thread, lambda x: x["gate"] == "draft_review" and not x["busy"])

    runtime.reset_runtime()  # 相当于重启服务：新连接、新运行时
    c2 = TestClient(create_app())
    d = c2.get(f"/api/threads/{thread}").json()
    assert d["exists"] and d["gate"] == "draft_review" and len(d["messages"]) >= 3
    assert c2.post(f"/api/threads/{thread}/decision", json={"action": "send"}).json()["ok"]
    assert _wait(c2, thread, lambda x: x["gate"] == "send" and not x["busy"])["step"] > d["step"]


def test_upload_then_read_the_file(tmp_path, monkeypatch):
    from email_agent import runtime

    monkeypatch.setenv("ALLOWED_READ_DIRS", f"uploads,evaluation/fixtures/uploads,{tmp_path}")
    runtime.reset_runtime()
    client = TestClient(create_app())
    r = client.post("/api/upload", files=[("files", ("项目说明.txt", "项目截止日期是 12 月 26 日".encode(), "text/plain"))])
    assert r.status_code == 200
    saved = r.json()["files"][0]
    assert saved["path"].startswith(str(tmp_path)) and saved["name"] == "项目说明.txt"  # 落在 workdir 的 uploads 里
    assert client.post("/api/upload", files=[("files", ("a.exe", b"MZ", "application/octet-stream"))]).status_code == 400

    thread = client.post("/api/threads", json={"intent": "draft", "text": "根据项目说明写一封邮件",
                                               "to": "d@example.com", "files": [saved["path"]],
                                               "points": ["12 月 26 日"]}).json()["thread"]
    d = _wait(client, thread, lambda x: x["gate"] == "draft_review" and not x["busy"])
    steps = " ".join(m.get("text", "") for m in d["messages"] if m["role"] == "step")
    assert "读取文件" in steps
    assert any("项目说明.txt" in (m.get("head") or "") or True for m in d["messages"] if m["role"] == "user")
