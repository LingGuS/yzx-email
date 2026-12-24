"""日志：文件落盘（5MB×3 滚动）+ 控制台双输出；压制三方库刷屏。

Windows 控制台可能是 GBK，日志文案避免使用 emoji。
"""

import logging
from logging.handlers import RotatingFileHandler

from email_agent.config import get_settings, rt_path

_CONFIGURED = False


def setup_logging(force: bool = False) -> logging.Logger:
    global _CONFIGURED
    settings = get_settings()
    log_dir = rt_path(settings.logs_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    if _CONFIGURED and not force:
        return logging.getLogger("email_agent")
    for h in list(root.handlers):
        root.removeHandler(h)
        try:
            h.close()  # 换 workdir 时关掉旧文件句柄（Windows 上不关会让临时目录删不掉）
        except Exception:
            pass

    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root.setLevel(level)
    file_handler = RotatingFileHandler(
        log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.setLevel(logging.WARNING)  # 控制台只出告警；常规过程走 CLI 自己的输出
    root.addHandler(console)
    for noisy in ("httpx", "httpcore", "openai", "urllib3", "aiosqlite", "http.client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _CONFIGURED = True
    return logging.getLogger("email_agent")
