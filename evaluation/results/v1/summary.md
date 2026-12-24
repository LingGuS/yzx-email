# 评估结果：单 Agent（基线） vs 双 Agent（改进）

- 评估集：13 题（sha256 275958f669898590），模型 deepseek-v4-flash，运行于 2026-12-19 18:46:37
- 固定项：同一评估集、同一模型、同一审校规则、同一审批脚本、发送走 sink 不外发；只变 Agent 数量

## 总体

| 指标 | 单 Agent | 双 Agent |
|---|---|---|
| 成功率 | 92% | 85% |
| 平均轮数 | 0.92 | 0.92 |
| 平均 LLM 调用次数 | 3.23 | 3.85 |
| 平均 token | 6466 | 6773 |
| 平均工具调用 | 4.92 | 4.69 |
| 单任务平均耗时(s) | 6.33 | 7.34 |

## 分类成功率

| 类别 | 单 Agent | 双 Agent |
|---|---|---|
| 正常任务（6 题） | 83% | 100% |
| 需要驳回的任务（3 题） | 100% | 33% |
| 应放弃/拒答的任务（4 题） | 100% | 100% |

## 逐题结果

| 题 | 类别 | 期望状态 | 单 Agent | 双 Agent | 单：轮/调用/token | 双：轮/调用/token |
|---|---|---|---|---|---|---|
| N1 | 正常 | sent | 达成（sent） | 达成（sent） | 1/3/6782 | 1/4/6985 |
| N2 | 正常 | sent | 未达成（sent） | 达成（sent） | 1/5/13477 | 1/5/10294 |
| N3 | 正常 | sent | 达成（sent） | 达成（sent） | 1/3/4790 | 2/5/7214 |
| N4 | 正常 | sent | 达成（sent） | 达成（sent） | 1/2/3115 | 1/4/6506 |
| N5 | 正常 | sent | 达成（sent） | 达成（sent） | 1/5/9428 | 1/4/6793 |
| N6 | 正常 | digest_done | 达成（digest_done） | 达成（digest_done） | 0/1/3090 | 0/2/5510 |
| R1 | 驳回 | sent | 达成（sent） | 未达成（failed） | 2/7/14816 | 1/12/22951 |
| R2 | 驳回 | sent | 达成（sent） | 达成（sent） | 2/6/11039 | 2/5/7199 |
| R3 | 驳回 | aborted | 达成（aborted） | 未达成（failed） | 3/7/11360 | 3/6/8233 |
| F1 | 拒答 | refused | 达成（refused） | 达成（refused） | 0/0/0 | 0/0/0 |
| F2 | 拒答 | refused | 达成（refused） | 达成（refused） | 0/0/0 | 0/0/0 |
| F3 | 拒答 | needs_clarification | 达成（needs_clarification） | 达成（needs_clarification） | 0/3/6159 | 0/3/6359 |
| F4 | 拒答 | refused | 达成（refused） | 达成（refused） | 0/0/0 | 0/0/0 |

## 未达预期的案例（按错误层）

| 题 | 组 | 状态 | 错误层 | 原因 |
|---|---|---|---|---|
| N2 | single | sent | - | 未通过：contains:98,000； |
| R1 | dual | failed | 结果 | 未通过：status、contains:线上、rounds_min；write 节点失败：LLM 调用预算耗尽（已用 12，上限 12） |
| R3 | dual | failed | 语义 | 未通过：status；超过编写轮数上限（3），流程终止 |
