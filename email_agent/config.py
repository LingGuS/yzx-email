"""全局配置：集中在项目根目录的 .env 中管理，避免各模块散落硬编码。

LLM 变量口径与 enterprise-kb-qa 一致（LLM_API_BASE / LLM_API_KEY / LLM_MODEL），
其 .env 中这三项可直接复制到本项目使用。邮箱登录用 QQ 授权码，不是 QQ 密码。
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# .env 固定在项目根目录（本包的上一级）；无论从哪个目录启动都能找到
_PROJECT_ROOT_ENV = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=[_PROJECT_ROOT_ENV, ".env"], env_file_encoding="utf-8", extra="ignore"
    )

    # ---- LLM（OpenAI 兼容接口，DeepSeek）----
    llm_api_base: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_temperature: float = 0.2
    llm_timeout: float = 60.0
    llm_mode: str = "openai"  # openai=真实模型；mock=离线桩，用于演示恢复与跑测试

    # ---- 邮箱（QQ：IMAP 读 / SMTP 发，登录用授权码）----
    mail_mode: str = "imap"  # imap=真实邮箱；fixture=读本地样例邮件
    mail_send_mode: str = "smtp"  # smtp=真实发送；sink=把真实 MIME 落到 outbox，不外发
    mail_user: str = ""
    mail_auth_code: str = ""
    mail_imap_host: str = "imap.qq.com"
    mail_imap_port: int = 993
    mail_smtp_host: str = "smtp.qq.com"
    mail_smtp_port: int = 465
    mail_timeout: float = 15.0
    sender_name: str = ""
    fixture_dir: str = "evaluation/fixtures/inbox"

    # ---- 目录（相对路径）----
    workdir: str = Field("", validation_alias="EMAIL_AGENT_WORKDIR")  # 评估与测试用它隔离运行产物
    logs_dir: str = "logs"
    temp_dir: str = "temp"
    data_dir: str = "data"
    outbox_dir: str = "temp/outbox"
    uploads_dir: str = "uploads"
    log_level: str = "INFO"

    # ---- 安全边界 ----
    allowed_read_dirs: str = "uploads"  # 逗号分隔；读工具只能读这些目录下的文件
    max_file_mb: int = 10
    allowed_extensions: str = "docx,xlsx,pdf,txt,md,csv"
    max_recipients: int = 5  # 收件人数超过即视为群发，直接拒答

    # ---- 编排与预算（终止条件）----
    max_rounds: int = 3  # 编写轮数上限
    max_llm_calls: int = 16  # 单线程 LLM 调用预算（v1 设为 12 时，驳回重写链路在评估中触顶）
    max_tool_rounds: int = 4  # 总结员工具循环上限
    default_style: str = "正式、简洁的中文邮件"

    @property
    def allowed_ext_list(self) -> list[str]:
        return [e.strip().lower().lstrip(".") for e in self.allowed_extensions.split(",") if e.strip()]

    @property
    def allowed_read_dir_list(self) -> list[str]:
        return [e.strip() for e in self.allowed_read_dirs.split(",") if e.strip()]

    @property
    def db_path(self) -> str:
        return f"{self.data_dir}/agent.db"  # LangGraph 检查点

    @property
    def ledger_path(self) -> str:
        return f"{self.data_dir}/ledger.db"  # 幂等账本 / 审批 / 快照


@lru_cache
def get_settings() -> Settings:
    return Settings()


def project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def runtime_root() -> Path:
    """运行产物的根目录：设置了 workdir 就用 workdir，否则是项目根。"""
    s = get_settings()
    p = Path(s.workdir)
    return (p if p.is_absolute() else project_root() / p).resolve() if s.workdir else project_root()


def abs_path(rel: str | Path) -> Path:
    """把输入类路径解析为基于项目根的绝对路径。"""
    p = Path(rel)
    return p if p.is_absolute() else project_root() / p


def rt_path(rel: str | Path) -> Path:
    """把运行产物路径（日志、草稿、数据库）解析到运行根目录下。"""
    p = Path(rel)
    return p if p.is_absolute() else runtime_root() / p
