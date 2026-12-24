"""测试用的小工具：跑流程、恢复、审批、数文件。"""

from email_agent import app, metrics
from email_agent.config import get_settings, rt_path
from email_agent.llm import MockLLM

REQ = {"intent": "draft", "text": "根据报价单写一封报价说明邮件", "to": "a@example.com",
       "files": ["evaluation/fixtures/uploads/报价单.xlsx"],
       "attach": ["evaluation/fixtures/uploads/报价单.xlsx"],
       "points": ["报价", "交付时间"]}


def run(thread, initial, decide=None):
    return app.run_thread(thread, initial=initial, decide=decide)


def resume(thread, action):
    from langgraph.types import Command

    return app.run_thread(thread, initial=Command(resume=action))


def approve_send(thread):
    """人在发送闸门口点了同意：先落审批记录（网关要查），再恢复。"""
    info = app.inspect(thread)
    assert info["gate"] == "send", info["gate"]
    app._record_decision(thread, "send", {"action": "approve", "comment": ""}, info["snap"])
    return resume(thread, {"action": "approve"})


def outbox_files():
    box = rt_path(get_settings().outbox_dir)
    return sorted(box.glob("*.eml")) if box.exists() else []


def llm_calls(thread):
    return metrics.thread_summary(thread)["llm_calls"]


class DroppingLLM(MockLLM):
    """离线桩的变体：前 drop_times 次让草稿漏掉第一条必写要点，用来触发审校回边。"""

    def __init__(self, drop_times=1):
        super().__init__()
        self.drop = drop_times

    def _draft(self, b):
        d = MockLLM._draft(b)
        if self.drop > 0 and b.get("must_include"):
            self.drop -= 1
            d["body"] = d["body"].replace(b["must_include"][0], "（略）", 1)
        return d
