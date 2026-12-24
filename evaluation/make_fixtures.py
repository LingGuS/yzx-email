"""生成评估与演示用的样例材料（全部虚构，不含真实个人信息）。

- evaluation/fixtures/inbox/*.eml        样例邮件（MAIL_MODE=fixture 时作为收件箱）
- evaluation/fixtures/uploads/*          样例文件（docx / xlsx / pdf）
- uploads/*                              同一批样例文件的副本，供手动演示

用法：python evaluation/make_fixtures.py
"""

import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

INBOX = ROOT / "evaluation" / "fixtures" / "inbox"
UPLOADS = ROOT / "evaluation" / "fixtures" / "uploads"
DEMO_UPLOADS = ROOT / "uploads"

NOW = datetime.now(timezone(timedelta(hours=8))).replace(minute=0, second=0, microsecond=0)

EMAILS = [
    ("1001", "li.teacher@example.edu", "李老师", NOW - timedelta(days=1), False,
     "关于周五项目汇报的时间调整",
     "同学你好：\n\n本周的项目汇报调整到周五下午 3:00，地点改到理科楼 A305。\n"
     "请带上系统设计文档的纸质版，汇报时间控制在 10 分钟以内。\n\n李老师"),
    ("1002", "jwc@example.edu", "教务处", NOW - timedelta(days=2), False,
     "期末考试安排通知",
     "各位同学：\n\n本学期期末考试安排已发布，请登录教务系统查询个人考场。\n"
     "请提前 30 分钟到达考场，携带学生证。\n\n教务处"),
    ("1003", "wang.customer@example.com", "王工（客户）", NOW - timedelta(days=3), True,
     "报价单确认与交付时间",
     "您好：\n\n上次沟通的智能体平台项目，请把正式报价单发我确认。\n"
     "另外请说明交付时间，我们希望在 12 月 26 日前完成部署。\n\n王工"),
    ("1004", "promo@example-shop.com", "优选商城", NOW - timedelta(hours=4), False,
     "年终大促，全场五折起",
     "<html><body><h1>年终大促</h1><p>全场五折起，<b>仅限三天</b>。</p>"
     "<p>立即<a href='https://example-shop.com'>抢购</a></p></body></html>"),
    ("1005", "zhang.manager@example.com", "张经理", NOW - timedelta(hours=5), False,
     "周报提醒",
     "各位：\n\n请在本周五 17:00 前提交本周工作周报，模板见共享盘。\n\n张经理"),
    ("1006", "lib@example.edu", "图书馆", NOW - timedelta(days=6), False,
     "图书到期提醒",
     "读者你好：\n\n你借阅的《人工智能导论》将于 7 天后到期，如需续借请在线办理。\n\n图书馆"),
    ("1007", "chen.colleague@example.com", "陈同事", NOW - timedelta(days=1, hours=3), False,
     "会议纪要：智能体项目评审",
     "大家好：\n\n附件是今天评审会的纪要，请查收。\n重点：发送接口的幂等问题要在 12 月 22 日前补齐。\n\n陈同事",
     "评审纪要.txt", "评审纪要（纯文本附件）\n1. 灰度上线时间：12 月 26 日\n2. 审计日志保留 90 天\n"),
    ("1008", "express@example.com", "快递通知", NOW - timedelta(hours=12), False,
     "取件通知",
     "你的包裹已到菜鸟驿站（北门），取件码 8-2-3001，请在 3 天内领取。"),
]


def make_emails() -> None:
    INBOX.mkdir(parents=True, exist_ok=True)
    for old in INBOX.glob("*.eml"):
        old.unlink()
    for uid, addr, name, date, unread, subject, body, *att in EMAILS:
        msg = EmailMessage()
        msg["From"] = f"{name} <{addr}>"
        msg["To"] = "me@example.com"
        msg["Subject"] = subject
        msg["Date"] = format_datetime(date)
        msg["Message-ID"] = f"<{uid}@fixture.local>"
        if "<html>" in body:
            msg.set_content("请使用支持 HTML 的客户端查看。")
            msg.add_alternative(body, subtype="html")
        else:
            msg.set_content(body, charset="utf-8")
        for i in range(0, len(att), 2):
            msg.add_attachment(att[i + 1].encode("utf-8"), maintype="text", subtype="plain", filename=att[i])
        fname = f"{uid}.new.eml" if unread else f"{uid}.eml"  # .new 表示未读
        Path(INBOX, fname).write_bytes(msg.as_bytes())
    print(f"样例邮件 {len(EMAILS)} 封 → {INBOX}")


def make_xlsx(path: Path) -> None:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "报价"
    ws.append(["产品", "型号", "单价（元）", "数量", "交付周期（天）"])
    for row in [("智能体开发平台", "标准版", 48000, 1, 30),
                ("知识库检索模块", "KR-200", 18000, 1, 20),
                ("邮件助手 Agent", "EA-100", 26000, 1, 25),
                ("一年维保服务", "—", 6000, 1, 365)]:
        ws.append(row)
    ws.append([])
    ws.append(["合计", "", 98000, 4, ""])
    note = wb.create_sheet("说明")
    note.append(["报价有效期", "30 天"])
    note.append(["付款方式", "验收后 10 个工作日内一次性付清"])
    note.append(["备注", "以上价格含税；交付周期自合同签订日起算"])
    wb.save(path)


def make_docx(path: Path) -> None:
    import docx

    d = docx.Document()
    d.add_heading("智能体项目评审会纪要", level=1)
    for line in ("时间：12 月 18 日 14:00–15:30", "地点：线上会议", "参会人：张经理、李老师、陈同事、小周"):
        d.add_paragraph(line)
    d.add_heading("决议", level=2)
    for line in ("一、12 月 26 日前完成灰度上线，由小周负责。",
                 "二、审计日志保留 90 天，到期自动归档。",
                 "三、风险：发送接口的幂等保护需在 12 月 22 日前补齐并补充测试。"):
        d.add_paragraph(line)
    d.add_heading("待办", level=2)
    table = d.add_table(rows=1, cols=3)
    for cell, text in zip(table.rows[0].cells, ("事项", "负责人", "截止")):
        cell.text = text
    for a, b, c in (("补齐发送幂等", "小周", "12 月 22 日"), ("灰度上线", "张经理", "12 月 26 日")):
        for cell, text in zip(table.add_row().cells, (a, b, c)):
            cell.text = text
    d.save(str(path))


def make_pdf(path: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    text = ("项目说明\n\n"
            "项目名称：邮件助手 Agent\n"
            "目标：为个人用户起草、审校并经人工审批后发送邮件，同时提供收件箱总结。\n\n"
            "里程碑\n"
            "M1  12 月 22 日  完成幂等保护与跨进程恢复\n"
            "M2  12 月 26 日  灰度上线\n"
            "M3  1 月 9 日    期末验收与答辩\n\n"
            "约束：所有写操作必须人工审批；日志保留 90 天。")
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), text, fontname="china-s", fontsize=12)
    doc.save(str(path))
    doc.close()


def make_uploads() -> None:
    UPLOADS.mkdir(parents=True, exist_ok=True)
    DEMO_UPLOADS.mkdir(parents=True, exist_ok=True)
    files = [UPLOADS / "报价单.xlsx", UPLOADS / "会议纪要.docx", UPLOADS / "项目说明.pdf"]
    make_xlsx(files[0])
    make_docx(files[1])
    make_pdf(files[2])
    for f in files:
        (DEMO_UPLOADS / f.name).write_bytes(f.read_bytes())
    print(f"样例文件 {len(files)} 个 → {UPLOADS} 与 {DEMO_UPLOADS}")


if __name__ == "__main__":
    make_emails()
    make_uploads()
