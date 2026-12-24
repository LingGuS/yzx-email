# 邮件助手 Agent

《生成式大模型：原理和应用》模块四独立 Agent 项目（选题③邮件助手 Agent）。

一个命令行邮件助手：给一段需求，可附 Word / Excel / PDF 文件或让它查收件箱；**总结员**读材料出要点，**编写员**据此起草；草稿先给人审核，发送前再确认一次结构化参数，才真正发出去。驳回就带着意见退回重写。另外能把最近收件箱总结成简报。

| 要点 | 做法 |
|---|---|
| 编排 | LangGraph 状态图：显式的节点、边、3 条回边、3 个终止条件 |
| 协作 | 两个 Agent 分工不重叠：总结员只读材料出 Brief，编写员只消费 Brief 写正文 |
| 状态 | 8 个字段，覆盖/追加逐个标注，追加型的合并规则显式声明 |
| 恢复 | SQLite 检查点，**跨进程**从断点接着跑，恢复后模型调用 0 次 |
| 审批 | 两级人工闸门：草稿审核、发送前展示结构化参数 |
| 安全 | 权限 scope、审批记录、幂等键 + 账本、一行一个 JSON 的审计日志 |
| 观测 | 每次调用的次数、token、耗时；`cost` 出单任务成本 |
| 评估 | 13 题固定任务集，单 Agent vs 双 Agent 对照，一次只变一个变量 |

## 架构

```mermaid
flowchart TD
    S([START]) --> intake
    intake -->|参数不合法 / 安全规则| refuse --> E([END])
    intake -->|digest| fetch_inbox --> summarize
    intake -->|draft| summarize
    summarize -->|缺收件人 / 预算耗尽| E
    summarize -->|简报| E
    summarize -->|Brief| write
    write -->|要补材料| summarize
    write -->|草稿| review
    review -->|附件没读| summarize
    review -->|要点 / 格式未过| write
    review -->|超轮数| E
    review -->|通过| draft_gate
    draft_gate -->|"中断① 人工修改"| write
    draft_gate -->|放弃| E
    draft_gate -->|发送| send
    send -->|"中断② 人工看结构化参数"| send
    send -->|"驳回：意见写入状态"| write
    send -->|批准 → send_email（幂等）| E
```

六层分工：模型接入 `llm.py` → 工具接入 `gateway.py` + `tools_*.py` → 编排 `graph.py` / `nodes.py` / `state.py` → 持久化 `storage.py` → 人机协同 `draft_gate` / `send` / `cli.py` / `web.py` → 观测 `metrics.py` / `security.audit`。框架只占编排一层。详见 [docs/系统设计文档.md](docs/系统设计文档.md) 与 [docs/技术报告.md](docs/技术报告.md)。

## 网页端

```bat
run.bat web
```

然后打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)。

> 直接敲 `python main.py web` 报 `ModuleNotFoundError`，是因为命令行里的 `python` 是系统自带的解释器，不是装了依赖的那个 venv。三种办法任选：
>
> ```bat
> run.bat web                                                   :: 1. 最省事，内部用 venv 的解释器
> & "E:\netease-ai-companion\venv\Scripts\python.exe" main.py web  :: 2. PowerShell 里直接写全路径
> E:\netease-ai-companion\venv\Scripts\Activate.ps1               :: 3. 先激活 venv，再用 python main.py web
> ```

左栏是会话记录（命令行创建的会话也在里面），中间是时间线和输入框；两个闸门是两张需要你操作的卡片。网页只是换了一个人机接口：推进、恢复、审批记账走的是和命令行完全相同的代码，状态照样在 SQLite 检查点里，刷新页面或重启服务后都能从断点继续。

| 布局 | 草稿审核卡片 | 发送确认卡片 |
|---|---|---|
| ![布局](docs/images/web_1_home.png) | ![草稿审核](docs/images/web_2_draft_gate.png) | ![发送确认](docs/images/web_3_send_gate.png) |

真实模式（真实模型 + 真实邮箱）下走完一次"草稿通过 → 确认发送 → 已发送"：[docs/images/web_5_real_mode.png](docs/images/web_5_real_mode.png)。

## 环境安装

- Python 3.13（本项目复用 `E:\netease-ai-companion\venv`）。**下文的 `python main.py …` 都要用这个 venv 的解释器**：把命令开头的 `python main.py` 换成 `run.bat` 即可，例如 `run.bat check`、`run.bat web`。
- 依赖见 `requirements.txt`；其中 `langgraph-checkpoint-sqlite` 钉在 `3.1.0`（更高的版本会升级共享环境里的 `langgraph-checkpoint`）

```bash
pip install -r requirements.txt
copy .env.example .env      # 然后填写
```

`.env` 要填三类东西：

| 变量 | 说明 |
|---|---|
| `LLM_API_BASE` / `LLM_API_KEY` / `LLM_MODEL` | OpenAI 兼容接口（DeepSeek） |
| `MAIL_USER` / `MAIL_AUTH_CODE` | QQ 邮箱地址与**授权码**（不是 QQ 密码）：网页版设置 → 账号 → 开启 IMAP/SMTP 服务后生成 |
| `MAIL_MODE` / `MAIL_SEND_MODE` | `imap` + `smtp` 是真实收发；`fixture` + `sink` 读样例邮件、把邮件落到 `temp/outbox/` 而不外发（测试、评估用） |

没有模型 Key 也能把流程跑起来：加 `--mock` 用离线桩。

## 快速开始

```bash
# 0. 邮箱连接自检（只登录，不发送）
python main.py check

# 1. 写邮件：读报价单，附件带上，发给客户。停在草稿审核
python main.py run "根据报价单给客户写一封报价说明邮件，说明总价和交付周期" ^
    --file uploads/报价单.xlsx --attach uploads/报价单.xlsx --to someone@example.com --pause

# 2. 草稿没问题，进入发送确认（会打印结构化参数）
python main.py resume <线程号> --send --pause

# 3. 第二次确认后才真正发送
python main.py resume <线程号> --approve

# 看进度 / 回放轨迹 / 算成本
python main.py status <线程号>
python main.py replay <线程号>
python main.py cost
```

不加 `--pause` 就是交互模式：在两个闸门处直接问你。无论哪种模式，每一步都落检查点，随时 Ctrl+C 都能用 `resume` 接着跑。

收件箱总结：

```bash
python main.py digest --days 7
```

## 四幕演示

```bash
# 第一幕 正常任务：从输入到产出
python main.py run "给李老师写一封请假邮件：周五家中有事请假一天，作业按时提交" --to li@example.com --pause
python main.py resume <线程> --send --pause
python main.py resume <线程> --approve
python main.py replay <线程>        # 轨迹与编排图一一对应

# 第二幕 失败：文件不存在，在入口被参数层拦下，不花一次模型调用
python main.py run "根据这个文件写封邮件" --file uploads/没有这个文件.xlsx --to a@example.com --pause
# 模型传错参数时，网关拦下并把错误回灌，模型下一轮自行纠正（见 logs/audit.jsonl 的 gate_blocked / tool_call）

# 第三幕 跨进程恢复：发送成功后、账本提交前进程被杀，新进程恢复不重发
python main.py run "测试" --to me@qq.com --points "报价" --pause --thread demo3
python main.py resume demo3 --send --pause
python main.py --fault crash_after_send resume demo3 --approve     # 进程以 137 退出
python main.py resume demo3 --approve                              # dedup recovered=True，发件箱里仍只有 1 封

# 第四幕 人工驳回：发送前驳回并给意见，退回编写员重写，而不是从头开始
python main.py resume <线程> --reject "语气太生硬，加一句感谢客户长期支持"
python main.py replay <线程>        # 审批记录里看得到这次驳回；LLM 调用只多了编写员的一次
```

## 评估

```bash
python main.py eval --tag v2       # 单 Agent 与双 Agent 各跑一遍，再对比
```

- 评估集：`evaluation/eval_set.json`，13 题（正常 6 / 需驳回 3 / 应放弃或拒答 4），人由脚本扮演
- 结果：`evaluation/results/<tag>/summary.md`、`results_<组>.jsonl`、`summary_<组>.json`
- 固定评估集、模型、审校规则、审批脚本、发送后端，只变 Agent 数量

## 命令一览

| 命令 | 作用 |
|---|---|
| `run` | 写邮件：总结员 → 编写员 → 审校 → 草稿审核 → 发送确认 |
| `digest` | 收件箱总结 |
| `resume` | 恢复停下的线程并带上人的决定：`--send` `--approve` `--revise "意见"` `--reject "意见"` `--abort` |
| `status` | 进度、下一个节点、上一步是谁、待审批的结构化参数 |
| `replay` | 快照时间线 + 审批记录 + 审计事件 + 成本 |
| `cost` | 单任务成本 / 汇总（平均模型调用、token、活跃耗时） |
| `graph` | 导出编排图（Mermaid） |
| `check` | 邮箱连接自检 |
| `eval` | 跑评估集 |
| `web` | 启动网页端（左栏会话记录，中间时间线与输入框） |
| `threads` | 列出所有线程 |

全局选项：`--mock` 离线桩；`--pause` 在闸门处退出；`--mode single` 单 Agent 基线；`--workdir` 隔离运行产物；`--fault` 崩溃注入。

## 目录结构

```
email-agent/
├── main.py, run.bat            入口与启动脚本
├── email_agent/                源码
│   ├── config.py logutil.py    配置、日志
│   ├── llm.py                  模型接入（真实模型 + 离线桩）
│   ├── gateway.py              工具规格与网关闸门
│   ├── tools_files.py          读文件 / 存草稿
│   ├── tools_mail.py           IMAP 读、SMTP 发送、已发送核对
│   ├── state.py                8 个状态字段与合并规则
│   ├── agents.py nodes.py      两个角色的提示词、图上的节点
│   ├── graph.py                编排图组装
│   ├── storage.py security.py  检查点、快照、账本、审计
│   ├── metrics.py              观测与成本
│   ├── runtime.py app.py       运行时、流程驱动（命令行与网页共用）
│   ├── timeline.py web.py      对话时间线拼装、网页接口
│   ├── cli.py static/          命令行、网页页面（原生 HTML/CSS/JS）
├── docs/                       系统设计文档、技术报告、编排图、演示日志、网页截图
├── evaluation/                 评估集、runner、结果、样例材料
├── tests/                      单元测试与跨进程测试
├── scripts/package.py          打包（自动排除 .env）
├── logs/ temp/ data/ uploads/  运行期目录（日志 / 草稿 / 数据库 / 用户文件）
```

## 一次真实运行日志

真机环境：模型 `deepseek-v4-flash`，QQ 邮箱 IMAP / SMTP，收发都是真实的。完整输出在 `docs/demo_logs/`，邮箱地址已打码。

**第一幕：正常任务**（`1_normal_*.log`）

```
$ python main.py run "根据会议纪要给小周写一封跟进邮件，提醒他在截止日期前补齐发送接口的幂等保护并补充测试" \
    --file uploads/会议纪要.docx --to 3690*****@qq.com --pause --thread demo-normal
线程：demo-normal
[审计] tool_call tool=read_local_file key=abe20290… status=ok attempt=1 latency_ms=170 side_effect=read
[审计] tool_call tool=list_inbox key=d9644a2b… status=ok attempt=1 latency_ms=847 side_effect=read
[审计] tool_call tool=save_draft key=383d7e0c… status=ok attempt=1 latency_ms=5 side_effect=write
[审计] review passed=True
──────── 已暂停：等待人工处理（闸门 draft_review） ────────────────
收件人：3690*****@qq.com
主题：跟进：发送接口幂等保护补齐与测试（12 月 22 日截止）
草稿文件：…\temp\draft_demo-normal_v1.md
小周：
你好。根据 12 月 18 日评审会的决议，以下两项工作已列入后续安排：
1. 发送接口幂等保护需在 12 月 22 日前补齐并补充测试，由你负责；
2. 12 月 26 日灰度上线，由张经理负责。
请按上述时间节点推进，如遇困难或需要协调资源，请及时告知。…

$ python main.py resume demo-normal --send --pause
[审计] approval_decided gate=draft_review decision=send
[恢复] 本次进程新增：LLM 调用 0 次，工具调用 0 次
──────── 已暂停：等待人工处理（闸门 send） ────────────────
{
  "to": "3690*****@qq.com",
  "subject": "跟进：发送接口幂等保护补齐与测试（12 月 22 日截止）",
  "attachments": [],
  "body_chars": 160
}

$ python main.py resume demo-normal --approve
[审计] approval_decided gate=send key=78d871bb… decision=approve
[审计] tool_call tool=send_email key=78d871bb… status=ok attempt=1 latency_ms=2244 side_effect=write
[恢复] 本次进程新增：LLM 调用 0 次，工具调用 1 次
──────── 结束：sent ────────────────
message_id：<78d871bb3e5b8bfb2df4ad79@email-agent.local>
transport：smtp
```

**第二幕：失败**（`2_fail_missing_file.log`）——文件不存在，在入口被参数层拦下，没有调用模型

```
[审计] refused layer=param detail=['文件不存在：uploads/没有这个文件.xlsx']
──────── 结束：refused ────────────────
layer：param
```

模型自己传错参数的情况（真实运行，网页端）：给 `search_inbox` 传了不存在的 `days`，网关按 Schema 拦下并把错误回灌，模型下一轮改正。

```
[系统] 网关拦下（schema）：search_inbox (根): Additional properties are not allowed ('days' was unexpected)
[step] 检索邮件（847 ms）
```

**第三幕：跨进程恢复**（`3_crash_*.log`）——真实发送成功后、账本提交前进程被杀

```
$ python main.py --fault crash_after_send resume demo-crash2 --approve
exit code: 137

$ python main.py status demo-crash2          # 新进程
进度：第 7 步（超步号，-1 为输入检查点）
下一个节点：send
上一步是谁：draft_gate

$ python main.py resume demo-crash2 --approve
[审计] dedup tool=send_email key=167061d6… recovered=True side_effect=write
[恢复] 本次进程新增：LLM 调用 0 次，工具调用 1 次（其中缓存命中 1 次），token 0
──────── 结束：sent ────────────────
transport：unknown        # 账本停在 pending，服务端核对确认已发出，没有重发
```

**第四幕：人工驳回**（`4_reject_*.log`）——发送前驳回并给意见，只重跑编写员

```
$ python main.py resume demo-reject --reject "语气太生硬。请加一句感谢他一直以来的支持，并说明如果时间冲突可以线上参加" --pause
[审计] approval_decided gate=send key=5755af5d… decision=reject comment=语气太生硬。请加一句…
[审计] tool_call tool=save_draft key=fc14346a… status=ok attempt=1 latency_ms=5 side_effect=write
[审计] review passed=True
[恢复] 本次进程新增：LLM 调用 1 次，工具调用 1 次，token 1020
──────── 已暂停：等待人工处理（闸门 draft_review） ────────────────
──────── 草稿 v2 ────────────────
…感谢您一直以来的支持。如时间安排有冲突，您可以线上参加…
```

**回放与成本**（`6_replay.log`、`7_cost.log`）

```
$ python main.py replay demo-reject
step -1  input                  → __start__
step  0  __start__              → intake
step  1  intake                 → summarize
step  2  summarize              → write
step  3  write                  → review
step  4  review                 → draft_gate   [闸门 draft_review]
step  5  draft_gate             → send   [闸门 send]
step  6  send                   → write
step  7  write                  → review
step  8  review                 → draft_gate   [闸门 draft_review]
step  9  draft_gate             → send   [闸门 send]
step 10  send                   → END

$ python main.py cost
线程                    LLM调用    token   工具调用   耗时(s)
demo-normal                 4     6543       4      10.6
demo-fail                   0        0       0       0.0
demo-crash                  5     7793       4      13.0
demo-crash2                 3     3197       3       7.2
demo-reject                 3     3526       3       9.3
demo-digest2                2     5049       7      10.0
w-20261219-193610-efdead    3     5336       3       9.8
平均                      3.9     6838     3.7      11.9

（平均一行覆盖全部 9 个线程，含上表省略的两个。）
```

**网页端真实发送**（`8_web_real.log`）：上传项目说明 PDF → 3 次模型调用、5336 token、9.8 秒 → 草稿审核 → 发送确认（附件在结构化参数里）→ 已发送（真实 SMTP）。

## 常见问题

**邮箱登录失败**
QQ 邮箱要用授权码，不是 QQ 密码；先在网页版"设置 → 账号"里开启 IMAP/SMTP 服务并生成授权码。`python main.py check` 会分别报告 IMAP 和 SMTP 的登录结果，不发送任何邮件。

**发件人必须是登录账号**
`From` 固定写成 `MAIL_USER`。想改显示名就填 `SENDER_NAME`。

**控制台中文乱码**
Windows 控制台可能是 GBK。`run.bat` 已设置 UTF-8；手动运行请带 `PYTHONUTF8=1`。

**提示缺少权限 / 路径不在允许目录**
读工具只读 `ALLOWED_READ_DIRS`（默认 `uploads/`）里的文件。把文件拷进 `uploads/`，或在 `.env` 里追加目录（逗号分隔）。

**停在闸门不动了**
这是设计行为：草稿审核和发送确认都要人点头。`status <线程>` 看在等什么，`resume <线程> --send / --approve / --reject "意见"` 给决定。

**评估会不会真的发邮件**
不会。评估固定用 `MAIL_MODE=fixture` + `MAIL_SEND_MODE=sink`，邮件落到 `evaluation/runs/<tag>/<组>/temp/outbox/`。

**网页端和命令行是什么关系**
同一套后端的两个入口，共用 SQLite 检查点。命令行 `--pause` 停下的会话，网页左栏里能看到并接着处理；网页上停在闸门的会话，也可以用命令行 `resume` 继续。

**收件箱总结提示"没有这封邮件"或邮件头是空的**
早期版本在真实 QQ 邮箱上解析 IMAP 返回值有误，已修复并有专门的单测（`tests/test_imap_parsing.py`）。更新代码后重试即可。

**想换模型 / 换邮箱服务商**
改 `.env` 的 `LLM_API_BASE` / `LLM_MODEL` 或 `MAIL_IMAP_HOST` / `MAIL_SMTP_HOST` 即可，代码里不写死厂商。
