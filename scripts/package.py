"""打包交付物：源码 + README + 文档 + 评估集与结果 + 一份真实运行日志。

明确排除：.env（含真实 API Key 与邮箱授权码）、检查点数据库、草稿、outbox、缓存。

用法：python scripts/package.py [--name 模块四_独立Agent项目_组号.zip]
"""

import argparse
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

INCLUDE_DIRS = ["email_agent", "docs", "evaluation", "scripts", "tests", "uploads"]
INCLUDE_FILES = ["main.py", "run.bat", "requirements.txt", ".env.example", "README.md", ".gitignore"]
EXCLUDE_DIR_NAMES = {"__pycache__", "runs", ".pytest_cache"}  # evaluation/results 是交付物，要打包
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".db", ".eml"}  # .eml：fixtures 里的样例邮件单独放行


def wanted(path: Path) -> bool:
    parts = set(path.relative_to(ROOT).parts)
    if parts & EXCLUDE_DIR_NAMES:
        return False
    if path.name == ".env" or path.suffix in {".pyc", ".pyo", ".db"}:
        return False
    if path.suffix == ".eml" and "fixtures" not in parts:
        return False
    if path.name.startswith("_"):
        return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="模块四_独立Agent项目_组号.zip")
    args = ap.parse_args()
    out = ROOT / args.name

    files = [p for p in (ROOT / f for f in INCLUDE_FILES) if p.exists()]
    for d in INCLUDE_DIRS:
        files += [p for p in (ROOT / d).rglob("*") if p.is_file() and wanted(p)]

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in sorted(files):
            zf.write(p, Path("email-agent") / p.relative_to(ROOT))

    names = zipfile.ZipFile(out).namelist()
    leaked = [n for n in names if n.endswith("/.env") or n.endswith(".db")]
    print(f"已打包 {len(files)} 个文件 → {out}（{out.stat().st_size / 1024:.0f} KB）")
    print("合规自检：", "发现敏感文件 " + str(leaked) if leaked else "无 .env、无数据库文件")
    return 1 if leaked else 0


if __name__ == "__main__":
    sys.exit(main())
