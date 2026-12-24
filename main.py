"""启动脚本：python main.py <子命令>。各子命令见 email_agent/cli.py。

依赖装在共享 venv（E:\netease-ai-companion\venv）里，所以要用 run.bat 启动，
或先激活该 venv 再运行本命令；直接用系统 Python 会缺包。
"""

import sys

try:
    from email_agent.cli import main
except ModuleNotFoundError as e:
    sys.exit(
        f"缺少依赖：{e.name}\n"
        f"当前解释器：{sys.executable}\n"
        "本项目的依赖装在共享 venv 里，请改用 run.bat 启动（例如 run.bat web），"
        "或先激活该 venv 再运行 python main.py。"
    )

if __name__ == "__main__":
    main()
