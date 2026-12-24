"""错误分层与工具异常。

错误层沿用任务书口径，评估时每个失败案例都要指到其中一层：
parse 解析 / route 路由 / param 参数 / semantic 语义 / exec 执行 / result 结果。
"""

PARSE = "parse"        # 模型输出无法解析成结构化数据
ROUTE = "route"        # 调用了不存在的工具、意图判错
PARAM = "param"        # 参数不合法：schema 不符、文件不存在、收件人格式错
SEMANTIC = "semantic"  # 内容不合格：要点缺失、超轮数仍未通过审校
EXEC = "exec"          # 工具执行失败：网络、认证、超时
RESULT = "result"      # 流程层失败：预算耗尽、被终止

LAYER_NAMES = {
    PARSE: "解析", ROUTE: "路由", PARAM: "参数",
    SEMANTIC: "语义", EXEC: "执行", RESULT: "结果",
}


class ToolBusinessError(Exception):
    """业务前置校验失败（参数不合法）。在动手之前拒绝，而不是在造成后果之后。"""


class ToolUnavailable(RuntimeError):
    """超时或临时故障。只读工具可以重试，写工具绝不自动重试。"""


class ToolError(RuntimeError):
    """工具执行失败，不可重试。"""


class BudgetExceeded(RuntimeError):
    """流程层预算耗尽（LLM 调用次数 / 轮数）。"""


class LLMError(RuntimeError):
    """模型调用失败（网络、认证、限流）。属于执行层。"""
