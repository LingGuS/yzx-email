"""运行时：一个进程一份。设置、模型客户端、账本、检查点、编译好的图都从这里拿。

节点、工具、网关都在函数内部延迟导入 get_runtime()，避免循环导入。
"""

import threading

from email_agent import graph as graph_mod
from email_agent import storage
from email_agent.config import get_settings
from email_agent.logutil import setup_logging


class Runtime:
    def __init__(self, agent_mode: str = "dual", fault: str = ""):
        self.agent_mode = agent_mode
        self.fault = fault            # 崩溃注入：crash_before_send / crash_after_send
        self._llm = None
        self.store = storage.open_store()
        self.checkpointer, self._conn = storage.open_checkpointer()
        self.graph = graph_mod.build_graph(self.checkpointer, agent_mode)

    @property
    def llm(self):
        if self._llm is None:
            from email_agent.llm import make_llm
            self._llm = make_llm()
        return self._llm

    @llm.setter
    def llm(self, value) -> None:  # 测试可以换成桩
        self._llm = value

    def close(self) -> None:
        for closer in (self.store.close, self._conn.close):
            try:
                closer()
            except Exception:
                pass


_runtime: Runtime | None = None
_lock = threading.Lock()


def get_runtime(agent_mode: str = "dual") -> Runtime:
    """首次调用时才建连接和图。网页端多个请求可能同时首次触发，所以要加锁，
    否则会各建一套连接去抢同一个 SQLite 文件。"""
    global _runtime
    with _lock:
        if _runtime is None:
            setup_logging()
            _runtime = Runtime(agent_mode)
        return _runtime


def reset_runtime() -> None:
    """换 workdir、换 Agent 模式、换配置后调用：关掉旧连接，清掉配置缓存。"""
    global _runtime
    with _lock:
        if _runtime is not None:
            _runtime.close()
        _runtime = None
        get_settings.cache_clear()
        setup_logging(force=True)
