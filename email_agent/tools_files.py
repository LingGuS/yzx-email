"""文件工具：读本地文件（docx / xlsx / pdf / txt / md / csv）、把草稿写进 temp/。

路径是否在白名单目录内由网关统一校验（security.resolve_allowed），这里拿到的已是绝对路径。
"""

from pathlib import Path

from email_agent.config import get_settings, rt_path
from email_agent.errors import ToolBusinessError, ToolError

MAX_XLSX_ROWS = 200
MAX_PDF_PAGES = 20


def read_local_file(path: str) -> dict:
    p = Path(path)
    if not p.is_file():
        raise ToolBusinessError(f"文件不存在：{p.name}")
    ext = p.suffix.lower().lstrip(".")
    allowed = get_settings().allowed_ext_list
    if ext not in allowed:
        raise ToolBusinessError(f"不支持的文件类型 .{ext}（支持：{', '.join(allowed)}）")
    size_mb = p.stat().st_size / 1024 / 1024
    if size_mb > get_settings().max_file_mb:
        raise ToolBusinessError(f"文件过大：{size_mb:.1f}MB（上限 {get_settings().max_file_mb}MB）")
    try:
        if ext == "docx":
            text = _read_docx(p)
        elif ext == "xlsx":
            text = _read_xlsx(p)
        elif ext == "pdf":
            text = _read_pdf(p)
        else:
            text = _read_text(p)
    except ToolBusinessError:
        raise
    except Exception as e:
        raise ToolError(f"文件解析失败：{type(e).__name__}: {e}") from e
    return {"kind": "file", "title": p.name, "path": str(p), "ext": ext,
            "chars": len(text), "text": text}


def _read_docx(p: Path) -> str:
    import docx

    d = docx.Document(str(p))
    lines = [para.text.strip() for para in d.paragraphs if para.text.strip()]
    for t in d.tables:
        for row in t.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                lines.append(" | ".join(cells))
    return "\n".join(lines)


def _read_xlsx(p: Path) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(str(p), read_only=True, data_only=True)
    out = []
    try:
        for ws in list(wb.worksheets)[:6]:
            out.append(f"[工作表] {ws.title}")
            n = 0
            for row in ws.iter_rows(values_only=True):
                vals = ["" if v is None else str(v) for v in row]
                if any(v.strip() for v in vals):
                    out.append("\t".join(vals).rstrip("\t"))
                    n += 1
                if n >= MAX_XLSX_ROWS:
                    out.append(f"…（仅取前 {MAX_XLSX_ROWS} 行）")
                    break
    finally:
        wb.close()
    return "\n".join(out)


def _read_pdf(p: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(p))
    parts = []
    for i, page in enumerate(reader.pages[:MAX_PDF_PAGES]):
        parts.append(f"[第 {i + 1} 页]\n{page.extract_text() or ''}")
    text = "\n\n".join(parts)
    if len(text.strip()) < 20:
        text += "\n（提示：该 PDF 没有可提取的文本层，可能是扫描件）"
    if len(reader.pages) > MAX_PDF_PAGES:
        text += f"\n…（共 {len(reader.pages)} 页，仅提取前 {MAX_PDF_PAGES} 页）"
    return text


def _read_text(p: Path) -> str:
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "gb18030", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ToolBusinessError("无法识别文本文件编码（尝试过 utf-8 / gb18030 / utf-16）")


def save_draft(thread_id: str, to: str, subject: str, body: str,
               attachments: list[str] | None = None, version: int = 1) -> dict:
    """把草稿写进 temp/ 供人审核。按版本号命名，重跑同一版本只会覆盖同名文件。"""
    d = rt_path(get_settings().temp_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"draft_{thread_id}_v{version}.md"
    att = "\n".join(f"- {Path(a).name}" for a in (attachments or [])) or "- 无"
    content = (
        f"# 邮件草稿 v{version}\n\n"
        f"- 收件人：{to}\n- 主题：{subject}\n- 附件：\n{att}\n\n"
        f"---\n\n{body}\n"
    )
    path.write_text(content, encoding="utf-8")
    return {"kind": "draft", "path": str(path), "chars": len(body)}
