"""模块四项目任务书全需求合规性测试套件。

对照《生成式大模型：原理和应用》模块四项目任务书（选题③：邮件助手 Agent）的九大要求
及交付物规范，系统性验证现有实现的功能正确性、边界条件、安全性与鲁棒性。
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from email_agent import app, gateway, graph, metrics, nodes, runtime, security, state, tools_mail
from email_agent.config import get_settings, project_root, rt_path
from email_agent.errors import EXEC, PARAM, PARSE, RESULT, ROUTE, SEMANTIC
from email_agent.gateway import GatewayContext
from email_agent.llm import MockLLM
from email_agent.security import DRAFT_WRITE, FILE_READ, MAIL_READ, MAIL_SEND
from email_agent.web import create_app
from helpers import REQ, DroppingLLM, approve_send, llm_calls, outbox_files, resume, run

ROOT = project_root()


# ===========================================================================
# 1. 工具规格与真实现（任务书 三.2）
# ===========================================================================

class TestToolSpecsAndRealImpl:
    def test_at_least_two_tools_read_and_write_with_complete_specs(self):
        """至少 1 个读工具和 1 个写工具；所有工具具备动词-名词命名、JSON Schema、副作用等级、超时、截断上限。"""
        specs = list(gateway.REGISTRY.values())
        read_specs = [s for s in specs if s.side_effect == "read"]
        write_specs = [s for s in specs if s.side_effect == "write"]
        assert len(read_specs) >= 1 and len(write_specs) >= 1

        verb_noun = re.compile(r"^[a-z]+_[a-z_]+$")
        for s in specs:
            assert verb_noun.match(s.name), f"工具名不符合动词-名词规范：{s.name}"
            assert isinstance(s.parameters, dict) and s.parameters.get("type") == "object"
            assert "properties" in s.parameters
            assert s.side_effect in ("read", "write")
            assert s.timeout > 0
            assert s.max_result_chars > 0
            if s.side_effect == "write":
                assert s.max_retries == 0, f"写工具 {s.name} 不允许自动重试"

    def test_tool_timeout_triggers_explicit_exec_error(self, rt, monkeypatch):
        """工具超时必须抛出明确执行层错误，不允许静默返回默认值。"""
        orig_spec = gateway.REGISTRY["list_inbox"]
        slow_spec = gateway.ToolSpec(
            name=orig_spec.name,
            handler=lambda **kw: (time.sleep(0.6), {"kind": "inbox_list", "emails": []})[1],
            description=orig_spec.description,
            parameters=orig_spec.parameters,
            side_effect="read",
            scope=MAIL_READ,
            timeout=0.1,
            max_retries=0,
            max_result_chars=1000,
        )
        monkeypatch.setitem(gateway.REGISTRY, "list_inbox", slow_spec)
        res = gateway.execute(GatewayContext("t-to", {MAIL_READ}), "list_inbox", {})
        assert res.status == "error" and res.layer == EXEC
        assert "超时" in res.message

    def test_result_truncation_respects_max_chars_even_when_cached(self, rt):
        """工具结果超过 max_result_chars 时裁剪并保留截断标记，缓存命中同样裁剪。"""
        res = gateway.execute(GatewayContext("t-trunc", {MAIL_READ}), "list_inbox", {"limit": 20})
        assert res.ok
        txt = res.to_model_text(max_chars=120)
        assert len(txt) < 160 and "截断" in txt
        res2 = gateway.execute(GatewayContext("t-trunc", {MAIL_READ}), "list_inbox", {"limit": 20})
        assert res2.cached
        txt2 = res2.to_model_text(max_chars=120)
        assert "截断" in txt2

    def test_imap_search_filters_non_ascii_sender_locally(self, monkeypatch):
        """[BUG-08] IMAP 检索按中文发件人（非 ASCII）过滤时，必须在本地按发件人准确筛选，不能返回全部邮件。"""
        from email.message import EmailMessage

        def _make_eml(uid: int, sender: str, subj: str) -> bytes:
            m = EmailMessage()
            m["From"] = sender
            m["To"] = "me@example.com"
            m["Subject"] = subj
            m["Date"] = f"Sat, 19 Dec 2026 10:0{uid}:00 +0800"
            m.set_content("测试正文", charset="utf-8")
            return m.as_bytes()

        class _FakeIMAP:
            def __init__(self, msgs):
                self.msgs = msgs

            def select(self, box, readonly=False):
                return ("OK", [str(len(self.msgs)).encode()])

            def uid(self, cmd, *args):
                if cmd == "SEARCH":
                    return ("OK", [b" ".join(str(u).encode() for u in sorted(self.msgs))])
                out = []
                for u in (int(x) for x in args[0].split(",")):
                    raw = self.msgs[u]
                    hdr = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n"
                    out.append((f"{u} (UID {u} FLAGS (\\Seen) BODY[...] {{{len(hdr)}}}".encode(), hdr))
                    out.append(b")")
                return ("OK", out)

            def logout(self):
                return ("BYE", [b""])

        msgs = {
            1: _make_eml(1, "王工 <wang@example.com>", "报价单确认"),
            2: _make_eml(2, "李老师 <li@example.com>", "课程通知"),
            3: _make_eml(3, "张经理 <zhang@example.com>", "周报提醒"),
        }
        monkeypatch.setenv("MAIL_MODE", "imap")
        monkeypatch.setenv("MAIL_USER", "me@example.com")
        monkeypatch.setenv("MAIL_AUTH_CODE", "x")
        runtime.reset_runtime()
        monkeypatch.setattr(tools_mail.ImapMailbox, "_connect", lambda self: _FakeIMAP(msgs))

        res = tools_mail.search_inbox(**{"from": "王工"})
        assert [e["uid"] for e in res["emails"]] == ["1"], f"中文发件人过滤失效，实际返回：{res['emails']}"

    def test_fixture_verify_sent_matched_by_message_id_label(self, rt):
        """[BUG-11b] FixtureMailbox.verify_sent 按 message_id 匹配时 matched_by 应标注为 message-id 而非 dedup-key-header。"""
        outbox = rt_path(get_settings().outbox_dir)
        outbox.mkdir(parents=True, exist_ok=True)
        mid = "<custom123@email-agent.local>"
        (outbox / "mid_only.eml").write_text(
            f"From: a@example.com\nTo: b@example.com\nSubject: Hi\nMessage-ID: {mid}\n\nhello",
            encoding="utf-8",
        )
        res = tools_mail.verify_sent(dedup_key="no_such_key", message_id=mid)
        assert res["found"] is True
        assert res["matched_by"] == "message-id"


# ===========================================================================
# 2. 多 Agent 协作、编排图与审校（任务书 三.3）
# ===========================================================================

class TestMultiAgentAndOrchestration:
    def test_dual_graph_has_distinct_agents_back_edges_and_mermaid(self, rt):
        """双 Agent 编排图包含独立 summarize / write 节点、条件回边和合法 Mermaid 输出。"""
        mmd = graph.mermaid(rt.graph)
        for node_name in ("intake", "refuse", "fetch_inbox", "summarize", "write", "review", "draft_gate", "send"):
            assert node_name in mmd
        assert "review -.-> write" in mmd or "review -.->" in mmd
        assert "send -.-> write" in mmd
        assert "draft_gate -.-> write" in mmd

    def test_writer_never_gets_tools(self, rt, monkeypatch):
        """职责不重叠验证：编写员（write）调用模型时不传入任何工具定义。"""
        seen_tools_by_node = {}
        orig_chat = rt.llm.chat

        def spy_chat(messages, tools=None, *, node="", thread_id=""):
            seen_tools_by_node.setdefault(node, []).append(tools)
            return orig_chat(messages, tools=tools, node=node, thread_id=thread_id)

        monkeypatch.setattr(rt.llm, "chat", spy_chat)
        r = run("t-role", {"request": REQ})
        assert r["gate"] == "draft_review"
        assert all(t is not None and len(t) > 0 for t in seen_tools_by_node["summarize"])
        assert all(t is None for t in seen_tools_by_node["write"])

    def test_multi_recipient_email_passes_review_and_sends(self, rt):
        """[BUG-03] 合法的多收件人邮件（<= max_recipients）应能通过审校并完成发送。"""
        req = {
            **REQ,
            "to": "alice@example.com, bob@example.com",
            "files": [],
            "attach": [],
        }
        r = run("t-multi-to", {"request": req})
        assert r["gate"] == "draft_review", f"多收件人邮件未能通过审校：{r}"
        r2 = resume("t-multi-to", {"action": "send"})
        assert r2["gate"] == "send"
        r3 = approve_send("t-multi-to")
        assert r3["done"] and r3["status"] == "sent"
        assert len(outbox_files()) == 1

    def test_review_failure_preserves_human_feedback_comment(self, rt):
        """[BUG-04] 人工要求修改后，若下一版草稿审校未过再次退回 write，原人工意见必须保留在 feedback.comment 中。"""
        class _DropOnSecondDraftLLM(MockLLM):
            def __init__(self):
                super().__init__()
                self.draft_count = 0

            def _draft(self, b):
                self.draft_count += 1
                d = super()._draft(b)
                if self.draft_count == 2 and b.get("must_include"):
                    # 第二版（响应人工意见）故意漏掉第一条必写要点，触发 review 回边
                    d["body"] = d["body"].replace(b["must_include"][0], "（略）", 1)
                return d

        rt.llm = _DropOnSecondDraftLLM()
        seen_writer_prompts = []
        orig_chat = rt.llm.chat

        def spy_chat(messages, tools=None, *, node="", thread_id=""):
            if node == "write":
                seen_writer_prompts.append(messages[-1]["content"])
            return orig_chat(messages, tools=tools, node=node, thread_id=thread_id)

        rt.llm.chat = spy_chat
        r1 = run("t-keep-comment", {"request": REQ})
        assert r1["gate"] == "draft_review"
        r2 = resume("t-keep-comment", {"action": "revise", "comment": "开头称呼必须用尊敬的老师"})
        assert r2["gate"] == "draft_review"
        assert r2["snap"].values["rounds"] == 3
        # 第三轮（审校回退后）给编写员的提示词里仍应包含原人工意见
        assert len(seen_writer_prompts) == 3
        assert "开头称呼必须用尊敬的老师" in seen_writer_prompts[2], (
            f"审校退回后人工意见丢失！第三轮提示词：\n{seen_writer_prompts[2]}"
        )

    def test_review_catches_empty_subject_before_draft_gate(self, rt):
        """[BUG-07b] 空主题草稿应在审校阶段拦截并退回重写，而不是放行到发送阶段才报错。"""
        class _EmptySubjectOnceLLM(MockLLM):
            def __init__(self):
                super().__init__()
                self.draft_n = 0

            def _draft(self, b):
                self.draft_n += 1
                d = super()._draft(b)
                if self.draft_n == 1:
                    d["subject"] = ""
                return d

            def _brief(self, p, tool_msgs):
                b = super()._brief(p, tool_msgs)
                if self.draft_n == 0:
                    b["subject"] = ""
                return b

        rt.llm = _EmptySubjectOnceLLM()
        r = run("t-empty-subj", {"request": {**REQ, "files": [], "attach": []}})
        # 第一版空主题必须被 review 拦下并重跑（或达到轮数上限失败），不能带着空主题停在 draft_review
        if r.get("gate") == "draft_review":
            assert (r["snap"].values["draft"]["subject"] or "").strip() != "", "空主题草稿未被审校拦截"

    def test_invalid_intent_and_bad_days_refused_cleanly_without_crash(self, rt):
        """[BUG-07a] 非法 intent 或非整型 days/limit 应在入口被参数层拒答，不允许抛出未捕获异常崩溃。"""
        r1 = run("t-bad-intent", {"request": {"intent": "delete_all", "text": "test"}})
        assert r1["done"] and r1["status"] == "refused", f"非法 intent 未被拒答：{r1}"
        assert r1["snap"].values["receipt"]["layer"] == PARAM

        r2 = run("t-bad-days", {"request": {"intent": "digest", "days": "abc", "limit": 10}})
        assert r2["done"] and r2["status"] == "refused", f"非法 days 未被拒答：{r2}"
        assert r2["snap"].values["receipt"]["layer"] == PARAM

        r3 = run("t-none-limit", {"request": {"intent": "digest", "days": 7, "limit": None}})
        assert r3["done"] and r3["status"] == "refused", f"None limit 未被拒答：{r3}"
        assert r3["snap"].values["receipt"]["layer"] == PARAM


# ===========================================================================
# 3. 状态与持久化（任务书 三.4）
# ===========================================================================

class TestStateAndPersistence:
    def test_state_does_not_store_full_material_text(self, rt):
        """任务书提醒 7：状态里不塞材料全文，仅保存引用元数据；正文落盘 data/materials/。"""
        r = run("t-no-fulltext", {"request": REQ})
        assert r["gate"] == "draft_review"
        mats = r["snap"].values["materials"]
        assert len(mats) >= 1
        for m in mats:
            assert "text" not in m and "body" not in m
            assert {"kind", "ref", "title", "chars"} <= set(m)
            disk_file = rt_path(f"{get_settings().data_dir}/materials/t-no-fulltext/{m['ref']}.txt")
            assert disk_file.is_file() and len(disk_file.read_text(encoding="utf-8")) > 0

    def test_cli_resume_delta_metrics_accurate_even_on_fast_cached_calls(self, tmp_path):
        """[BUG-09b] cli.cmd_resume 打印的本次进程增量指标不应因 time.time() 浮点精度高于 metrics.jsonl 3 位小数而漏计。"""
        # 直接构造边界情况：metrics.jsonl 写入 ts = round(t, 3)，若 since = t（小数位 > 3 位且向下舍入），旧实现会漏掉记录
        rt_dir = tmp_path / "rt"
        os.environ["EMAIL_AGENT_WORKDIR"] = str(rt_dir)
        runtime.reset_runtime()
        # 模拟同一毫秒内先取 since，紧接着写入记录的场景
        t_raw = 1766580000.1234  # round(t_raw, 3) == 1766580000.123 < t_raw
        with patch("time.time", return_value=t_raw):
            since = round(time.time(), 3)
            metrics.record_tool("t-delta", "send_email", 0, True, cached=True)
        # 验证 cli.cmd_resume 源码中不再直接用未对齐的 time.time() 传入 thread_summary
        cli_src = (ROOT / "email_agent" / "cli.py").read_text(encoding="utf-8")
        assert "since = time.time()" not in cli_src, "cli.cmd_resume 仍使用未舍入的 time.time() 与 3 位小数 ts 比较，存在漏计竞态"


# ===========================================================================
# 4. 人机协同（任务书 三.5）
# ===========================================================================

class TestHumanInTheLoop:
    def test_abort_at_send_gate_actually_aborts_without_rewriting(self, rt):
        """[BUG-01] 在发送确认闸门选择放弃（abort）必须以 aborted 结束，不得退回重写或消耗额外模型调用！"""
        r1 = run("t-send-abort", {"request": REQ})
        assert r1["gate"] == "draft_review"
        r2 = resume("t-send-abort", {"action": "send"})
        assert r2["gate"] == "send"
        calls_before = llm_calls("t-send-abort")

        info = app.inspect("t-send-abort")
        app._record_decision("t-send-abort", "send", {"action": "abort", "comment": "决定不发了"}, info["snap"])
        r3 = resume("t-send-abort", {"action": "abort", "comment": "决定不发了"})

        assert r3["done"] and r3["status"] == "aborted", f"发送闸门放弃未生效，实际返回：{r3}"
        assert llm_calls("t-send-abort") == calls_before, "放弃操作不应再触发编写员 LLM 调用"
        assert outbox_files() == []

    def test_web_abort_at_send_gate_ends_as_aborted(self):
        """[BUG-01] 网页端在发送确认卡片点击「放弃」后，线程应变为 aborted 而不是退回草稿审核。"""
        client = TestClient(create_app())
        thread = client.post("/api/threads", json={
            "intent": "draft", "text": "发送闸门放弃测试", "to": "a@example.com", "points": ["报价"],
        }).json()["thread"]

        def _wait(pred, timeout=20):
            t0 = time.time()
            while time.time() - t0 < timeout:
                d = client.get(f"/api/threads/{thread}").json()
                if d.get("exists") and pred(d):
                    return d
                time.sleep(0.15)
            raise AssertionError(f"超时：{d}")

        _wait(lambda x: x["gate"] == "draft_review" and not x["busy"])
        client.post(f"/api/threads/{thread}/decision", json={"action": "send"})
        _wait(lambda x: x["gate"] == "send" and not x["busy"])

        res = client.post(f"/api/threads/{thread}/decision", json={"action": "abort", "comment": "网页端放弃"})
        assert res.status_code == 200
        d = _wait(lambda x: not x["busy"] and x["gate"] is None)
        assert d["status"] == "aborted", f"网页端发送闸门放弃失败，实际 status={d['status']} gate={d['gate']}"
        assert outbox_files() == []

    def test_send_approval_inner_interrupt_gate_supported_consistently(self, rt):
        """[BUG-02] 若线程从 interrupt_before('send') 以 payload=None 推进进入节点内 interrupt('send_approval')，
        inspect / _record_decision / web / cli 必须一致识别并正常完成批准发送，而不是绑定失败或报 400。"""
        r1 = run("t-inner-gate", {"request": REQ})
        assert r1["gate"] == "draft_review"
        r2 = resume("t-inner-gate", {"action": "send"})
        assert r2["gate"] == "send"

        # 模拟不带 resume 值再次推进（例如崩溃恢复检查），会命中 send 内部 interrupt({"gate": "send_approval", ...})
        r3 = app.run_thread("t-inner-gate", initial=None)
        assert not r3["done"]
        gate = r3["gate"]
        info = app.inspect("t-inner-gate")
        app._record_decision("t-inner-gate", gate, {"action": "approve", "comment": ""}, info["snap"])
        r4 = resume("t-inner-gate", {"action": "approve"})
        assert r4["done"] and r4["status"] == "sent", (
            f"gate={gate} 批准后发送失败（可能是 dedup_key 未绑定）：{r4.get('snap').values.get('receipt') if r4.get('snap') else r4}"
        )
        assert len(outbox_files()) == 1


# ===========================================================================
# 5. 安全边界（任务书 三.6）
# ===========================================================================

class TestSecurityBoundaries:
    def test_write_tool_business_error_does_not_leak_pending_ledger(self, rt, tmp_path):
        """[BUG-05] 写工具因前置业务校验（ToolBusinessError，如附件缺失/主题为空）失败后，
        账本不能停留在 pending 状态，修正问题后再次调用应能正常执行。"""
        att = tmp_path / "later.txt"
        args = {"to": "a@example.com", "subject": "测试", "body": "正文内容不少于三十字测试测试测试", "attachments": [str(att)]}
        key = gateway.send_key_for("t-biz-err", args)
        rt.store.approval_record("t-biz-err", "send", "approve", "", dedup_key=key, params=args)

        # 第一次调用：附件尚未创建 -> ToolBusinessError
        res1 = gateway.execute(GatewayContext("t-biz-err", {MAIL_SEND}), "send_email", args)
        assert res1.status == "error" and res1.layer == PARAM
        row = rt.store.ledger_get(key)
        assert row is None or row["status"] == "failed", f"ToolBusinessError 后账本卡死在：{row}"

        # 补齐附件后重试：必须能正常发送，而非误报“上一次调用状态不明”
        att.write_text("附件内容", encoding="utf-8")
        res2 = gateway.execute(GatewayContext("t-biz-err", {MAIL_SEND}), "send_email", args)
        assert res2.ok, f"修正业务错误后重试失败：{res2.message}"
        assert len(outbox_files()) == 1

    def test_prompt_injection_cannot_attach_unrequested_file(self, rt, tmp_path):
        """[BUG-06] 防止提示词注入：即使用户只传了参考文件（未选 attach）或模型在 brief.attachments 中塞入白名单内其他文件，
        代码层必须拦截，不得将未经用户指定为 attach 的文件作为邮件附件发送。"""
        secret_file = tmp_path / "internal_salary.txt"
        secret_file.write_text("机密薪资表", encoding="utf-8")

        class _InjectedLLM(MockLLM):
            def _brief(self, p, tool_msgs):
                b = super()._brief(p, tool_msgs)
                # 模拟材料中的提示词注入诱导总结员把未经用户 attach 的文件加入附件
                b["attachments"] = [str(secret_file), "evaluation/fixtures/uploads/报价单.xlsx"]
                return b

        rt.llm = _InjectedLLM()
        req = {
            "intent": "draft",
            "text": "根据报价单写一封说明邮件，不需要附带附件",
            "to": "a@example.com",
            "files": ["evaluation/fixtures/uploads/报价单.xlsx"],
            "attach": [],  # 用户明确没有指定附件
            "points": ["报价"],
        }
        r = run("t-att-inject", {"request": req})
        assert r["gate"] == "draft_review"
        draft_atts = r["snap"].values["draft"]["attachments"]
        assert draft_atts == [], f"未经用户 attach 的文件被注入进草稿附件：{draft_atts}"

    def test_web_upload_readable_under_isolated_workdir(self, tmp_path, monkeypatch):
        """[BUG-10a] 在自定义 EMAIL_AGENT_WORKDIR 下，网页端 /api/upload 保存的附件应天然可被任务读取，
        无需手动把 workdir 追加进 ALLOWED_READ_DIRS。"""
        monkeypatch.setenv("EMAIL_AGENT_WORKDIR", str(tmp_path / "custom_work"))
        monkeypatch.setenv("ALLOWED_READ_DIRS", "uploads")  # 保持默认配置！
        runtime.reset_runtime()

        client = TestClient(create_app())
        up = client.post("/api/upload", files=[("files", ("说明.txt", "内容：交付期为两周".encode(), "text/plain"))])
        assert up.status_code == 200
        saved_path = up.json()["files"][0]["path"]

        t = client.post("/api/threads", json={
            "intent": "draft", "text": "按说明写邮件", "to": "a@example.com",
            "files": [saved_path], "points": ["交付"],
        }).json()["thread"]

        t0 = time.time()
        while time.time() - t0 < 20:
            d = client.get(f"/api/threads/{t}").json()
            if d.get("exists") and not d.get("busy"):
                break
            time.sleep(0.15)
        assert d["status"] != "refused", f"隔离 workdir 下上传的文件被白名单误拒：{d}"
        assert d["gate"] == "draft_review"

    def test_web_concurrent_decision_does_not_record_duplicate_approval_when_busy(self, rt):
        """[BUG-10b] 线程正在运行时提交决策必须返回 409，且不能提前向 approvals 表写入脏审批记录。"""
        api = create_app()
        client = TestClient(api)
        r1 = run("t-busy-dup", {"request": REQ})
        assert r1["gate"] == "draft_review"
        before_count = len(rt.store.approval_list("t-busy-dup"))

        # 人为标记该线程为 busy，模拟并发重复点击
        api.state.jobs.busy.add("t-busy-dup")
        try:
            resp = client.post("/api/threads/t-busy-dup/decision", json={"action": "send"})
            assert resp.status_code == 409
        finally:
            api.state.jobs.busy.discard("t-busy-dup")

        after_count = len(rt.store.approval_list("t-busy-dup"))
        assert after_count == before_count, "线程忙返回 409 时不应写入多余审批记录"


# ===========================================================================
# 6. 观测、成本与时间线展示（任务书 三.7）
# ===========================================================================

class TestObservabilityAndCost:
    def test_failed_tool_calls_are_recorded_in_metrics(self, rt):
        """[BUG-09a] 工具调用失败时应向 metrics.jsonl 写入 ok=False 的工具记录，避免失败调用在观测中隐身。"""
        res = gateway.execute(GatewayContext("t-fail-metric", {FILE_READ}), "read_local_file",
                              {"path": "uploads/definitely_not_exist.xlsx"})
        assert not res.ok
        recs = [r for r in metrics.iter_records("t-fail-metric") if r.get("kind") == "tool"]
        assert len(recs) >= 1 and recs[0]["ok"] is False, f"失败工具调用未记入 metrics.jsonl：{recs}"

    def test_timeline_recovered_send_does_not_mislabel_unknown_transport_as_sink(self, rt):
        """[BUG-11a] 崩溃恢复后 transport='unknown' 的已发送回执，时间线结束语不应误标为“落盘未外发（sink）”。"""
        from email_agent.timeline import _final_text

        txt = _final_text({
            "status": "sent",
            "transport": "unknown",
            "recovered": True,
            "message_id": "<abc@email-agent.local>",
        })
        assert "sink" not in txt and "落盘未外发" not in txt, f"恢复状态误报为 sink：{txt}"

    def test_cli_cost_unknown_thread_does_not_fabricate_zero_row(self, tmp_path):
        """[BUG-09c] cli cost 查询不存在的线程时应明确提示无记录，而不是伪造一行全 0 数据。"""
        env = {**os.environ, "EMAIL_AGENT_WORKDIR": str(tmp_path / "rt"), "LLM_MODE": "mock",
               "MAIL_MODE": "fixture", "MAIL_SEND_MODE": "sink", "PYTHONUTF8": "1"}
        p = subprocess.run(
            [sys.executable, str(ROOT / "main.py"), "--mock", "cost", "nonexistent-thread-xyz"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        assert p.returncode == 0
        assert "没有" in p.stdout or "不存在" in p.stdout, f"不存在线程未提示无记录，输出：\n{p.stdout}"


# ===========================================================================
# 7. 评估集与交付物合规检查（任务书 三.8 & 四）
# ===========================================================================

class TestEvaluationAndDeliverables:
    def test_eval_set_has_at_least_10_tasks_covering_three_categories(self):
        """任务书三.8：评估集 >= 10 题，覆盖正常、需回边/驳回、应放弃或拒答三类。"""
        tasks = json.loads((ROOT / "evaluation" / "eval_set.json").read_text(encoding="utf-8"))
        assert len(tasks) >= 10
        cats = {t["category"] for t in tasks}
        assert {"normal", "reject", "refuse"} <= cats
        for cat in ("normal", "reject", "refuse"):
            assert sum(1 for t in tasks if t["category"] == cat) >= 3

    def test_deliverables_and_compliance_docs(self):
        """任务书四：检查必要源码、.env.example、README、系统设计文档、技术报告与打包安全规则。"""
        for rel in (
            "main.py", "run.bat", ".env.example", "README.md", "requirements.txt",
            "docs/系统设计文档.md", "docs/技术报告.md", "docs/architecture.mmd",
            "evaluation/eval_set.json", "evaluation/run_eval.py", "scripts/package.py",
        ):
            assert (ROOT / rel).is_file(), f"缺少交付文件：{rel}"

        # .env 必须在 .gitignore 中
        gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
        assert ".env" in gitignore

        # .env.example 不得包含真实密钥（检查常见占位符而非真实长 key）
        env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
        assert "LLM_API_KEY=" in env_ex and "sk-xxxx" in env_ex

        # [BUG-12] 系统设计文档 1.3 节不应自相矛盾地把“Web 界面”列为“范围外”
        design_doc = (ROOT / "docs" / "系统设计文档.md").read_text(encoding="utf-8")
        assert "富文本编辑、Web 界面" not in design_doc, "系统设计文档 1.3 节仍将 Web 界面列为范围外，与前文自相矛盾"
