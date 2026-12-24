"""模型接入层：OpenAI 兼容接口（DeepSeek）与离线桩。

每次调用都记录 token 与耗时（logs/metrics.jsonl）。把不同厂商的接口差异收口成
一个 chat()：流式输出的分片、结构化输出、错误码语义都在这一层处理，上层只认字典。
"""

import json
import logging
import re
import time

import httpx
from openai import OpenAI

from email_agent import metrics
from email_agent.config import get_settings
from email_agent.errors import LLMError

logger = logging.getLogger(__name__)


class LLMClient:
    """真实模型客户端。"""

    mode = "openai"

    def __init__(self):
        s = get_settings()
        if not s.llm_api_key:
            raise RuntimeError("LLM_API_KEY 未配置：请检查项目根目录 .env（或改用 LLM_MODE=mock）")
        self.model = s.llm_model
        self.client = OpenAI(
            api_key=s.llm_api_key,
            base_url=s.llm_api_base,
            http_client=httpx.Client(timeout=s.llm_timeout),
        )

    def chat(self, messages: list[dict], tools: list[dict] | None = None, *,
             node: str = "", thread_id: str = "") -> dict:
        """返回 {"content", "tool_calls", "usage"}。失败抛 LLMError，不静默返回默认值。"""
        kwargs = {}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        t0 = time.perf_counter()
        try:
            resp = self.client.chat.completions.create(
                model=self.model, messages=messages,
                temperature=get_settings().llm_temperature, **kwargs,
            )
        except Exception as e:  # openai 的异常体系很多，这里统一收口
            raise LLMError(f"LLM 调用失败：{type(e).__name__}: {e}") from e
        latency = int((time.perf_counter() - t0) * 1000)
        msg = resp.choices[0].message
        usage = resp.usage
        prompt = usage.prompt_tokens if usage else 0
        completion = usage.completion_tokens if usage else 0
        metrics.record_llm(thread_id, node, prompt, completion, latency, self.model)
        return {
            "content": msg.content or "",
            "tool_calls": [tc.model_dump() for tc in (msg.tool_calls or [])],
            "finish_reason": resp.choices[0].finish_reason,
            "usage": {"prompt": prompt, "completion": completion},
        }


# ---------------------------------------------------------------------------
# 离线桩：不联网、不花 token。用于演示跨进程恢复、跑单元测试。
# 它和真实模型走同一条代码路径（同样的提示词、同样的工具循环、同样的网关），
# 只是"想问题"的部分换成固定规则。
# ---------------------------------------------------------------------------

def _json_block(text: str, marker: str):
    """取 marker 之后出现的第一个 JSON 对象。"""
    i = text.find(marker)
    if i < 0:
        return None
    j = text.find("{", i)
    if j < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[j:])
        return obj
    except json.JSONDecodeError:
        return None


class MockLLM:
    mode = "mock"

    def __init__(self):
        self.model = "mock"
        self.calls = 0

    def chat(self, messages: list[dict], tools: list[dict] | None = None, *,
             node: str = "", thread_id: str = "") -> dict:
        self.calls += 1
        time.sleep(0.01)
        params = next((p for m in reversed(messages) if m["role"] == "user"
                       and (p := _json_block(m["content"], "【任务参数】")) is not None), None) or {}
        brief = next((b for m in reversed(messages) if m["role"] == "user"
                      and (b := _json_block(m["content"], "【Brief】")) is not None), None)
        tool_msgs = [m for m in messages if m["role"] == "tool"]

        content, tool_calls = "", []
        if tools and not tool_msgs and node != "write":
            # 第一轮：把用户附带的文件都读一遍，再列一次收件箱（只有草稿任务不列）
            for f in params.get("files") or []:
                tool_calls.append({"id": f"call_{len(tool_calls)}", "type": "function",
                                   "function": {"name": "read_local_file", "arguments": json.dumps({"path": f}, ensure_ascii=False)}})
            if params.get("intent") == "digest" or params.get("need_inbox"):
                tool_calls.append({"id": f"call_{len(tool_calls)}", "type": "function",
                                   "function": {"name": "list_inbox", "arguments": json.dumps({"days": params.get("days", 7), "limit": 10})}})
        elif node == "summarize":
            content = json.dumps(self._brief(params, tool_msgs), ensure_ascii=False)
        elif node == "single":
            b = self._brief(params, tool_msgs)
            content = json.dumps({"brief": b, **self._draft(b)}, ensure_ascii=False)
        else:
            content = json.dumps(self._draft(brief or {}), ensure_ascii=False)

        metrics.record_llm(thread_id, node, 100, 50, 10, "mock")
        return {"content": content, "tool_calls": tool_calls, "finish_reason": "stop",
                "usage": {"prompt": 100, "completion": 50}}

    @staticmethod
    def _brief(p: dict, tool_msgs: list[dict]) -> dict:
        failed = [m["content"] for m in tool_msgs if '"status": "error"' in m["content"] or '"status":"error"' in m["content"]]
        points = p.get("points") or ["要点一"]
        return {
            "recipient": {"to": p.get("to") or "", "confidence": "explicit" if p.get("to") else "missing"},
            "subject": p.get("subject") or "关于近期工作安排的说明",
            "style": p.get("style") or "正式、简洁的中文邮件",
            "must_include": points,
            "facts": [{"point": f, "source": "用户提供"} for f in (p.get("files") or [])],
            "attachments": p.get("attach") or [],
            "missing_info": (["收件人"] if not p.get("to") else []) + [f"附件读取失败：{x}" for x in failed],
            "needs_clarification": (not p.get("to")) or bool(failed),
            "clarification": "请补充收件人" if not p.get("to") else "",
        }

    @staticmethod
    def _draft(b: dict) -> dict:
        to = (b.get("recipient") or {}).get("to") or ""
        body = "您好：\n\n" + "\n".join(f"- {p}" for p in (b.get("must_include") or ["要点一"]))
        body += "\n\n以上事项请知悉，如有疑问欢迎随时沟通。\n\n此致\n敬礼"
        return {"to": to, "subject": b.get("subject") or "", "body": body,
                "attachments": b.get("attachments") or [], "needs_materials": False, "note": ""}


def make_llm():
    """按配置创建模型客户端。"""
    return MockLLM() if get_settings().llm_mode == "mock" else LLMClient()


def extract_json(text: str) -> tuple[dict | None, str | None]:
    """从模型输出里取第一个 JSON 对象（容忍 markdown 代码块和前后闲话）。"""
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    for start in (0, cleaned.find("{")):
        if start < 0:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(cleaned[start:])
            if isinstance(obj, dict):
                return obj, None
        except json.JSONDecodeError:
            continue
    return None, "模型输出不是合法的 JSON 对象"
