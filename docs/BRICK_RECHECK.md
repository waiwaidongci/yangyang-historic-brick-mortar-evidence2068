# 西窗砖位复查（Brick-position recheck）

西窗墙板四件 28 天砂浆试件中一件吸水超限。证据查证（`verify-west-window-batch`
或既有 `find-mortar-compatibility-records`）先给出**超限试件编号集合**；
砖位复查单负责回答“超限件取自哪块砖”。

## 查证入口

- `verify-west-window-batch`（别名：`verify-west-window`、
  `find-west-window-overlimit`、`west-window-verification` 等）从当前已发布版次
  （或指定 `edition`）读取结构化记录，按墙段键与 28 天参照带计算超限试件：
  - 7 天龄期卡只计数（`observed.seven_day_card_count`），不进入 28 天超限集合；
  - 发布新档把 59 张七天卡归档（remove 行）后，`overlimit_specimens` 与归档前
    完全一致，一件不少、一件不多；
  - 30 次连续回读 P95 远低于 150 ms（本地 SQLite 实测约 6 ms）。
- 既有 `find-mortar-compatibility-records` 的引文上限不再吞掉整份决策：
  文档数超过 64 时保留真实相容性决策，并优先保留参照、登记与同养护龄期批次。

## 复查单动作

| 动作 | 作用 |
| --- | --- |
| `open-brick-recheck-order` | 归一化登记/底片目录/预算，规划并持久化复查单；不可行返回 409 `brick_recheck_infeasible`，不动墙 |
| `plan-brick-recheck-order` | 只试算，返回选定查法与 Pareto 前沿，不落库 |
| `claim-brick-recheck-task` | 领取当前唯一项；并发领取同一 `(order,node)` 只产生一个任务，重试返回同一任务且不重复计费 |
| `submit-brick-recheck-reply` | 提交回话（揭查给 `specimen`；底片给 `positive` 布尔），推进决策树 |
| `read-brick-recheck-order` | 回读单状态、已花灰缝/夜数、待回话任务、已坐实/存疑/排除砖位与最终砖位 |
| `list-brick-recheck-orders` | 列出复查单 |

所有动作同时是 CLI 子命令与 `POST /v1/actions/<name>` HTTP 动作。

## 开单输入（字段名兼容常见拼写）

```json
{
  "order_id": "west-window-recheck-1",
  "bricks": ["B1", "B2", "B3", "B4"],
  "specimens": ["W01", "W02", "W03", "W04"],
  "overlimit": ["W03"],
  "allowed": {"W01": ["B1","B2","B3","B4"], "W02": ["B1","B2","B3","B4"],
              "W03": ["B1","B2","B3","B4"], "W04": ["B1","B2","B3","B4"]},
  "films": [["B1"], ["B2"], ["B3"], ["B4"],
            ["B1","B2"], ["B1","B3"], ["B1","B4"],
            ["B2","B3"], ["B2","B4"], ["B3","B4"]],
  "max_uncovers": 2,
  "max_nights": 1,
  "selection": "damage-first"
}
```

也可以只给 `shelf` 与墙段范围、`bricks` 和预算，`specimens/overlimit`
由西窗查证自动补全（“从查证入口发起”）。

## 规划与两个承诺数

登记允许的每种完整一一对应算作等可能世界（本例 4! = 24 个）。规划器枚举全部
世界，构造自适应决策树（揭查立即得到该砖试件号；底片只回答组内是否有超限件），
在 `max_uncovers`、`max_nights` 硬预算内保证对每种属实回话都能认全超限砖位；
随后在 `(最坏伤灰缝数 D, 平均夜数 E)` 上做 Pareto 筛选。

题设经典算例（四试件均可来自任一砖位、一件超限、底片含所有单砖与砖对、
准揭 2 处、等 1 夜）的 Pareto 前沿为：

| 查法 | 最坏伤缝 D | 平均夜数 E | 最坏夜数 W |
| --- | --- | --- | --- |
| 先调一对砖底片，命中的一对中再揭一处（默认 `damage-first`） | **1** | **1.0** | 1 |
| 顺序揭两处，仍剩两块时用单砖底片区分（`selection:"nights-first"`） | 2 | **0.5**（1/2） | 1 |

默认按“先保不可恢复的灰缝、再保平均等待”选第一行；响应同时在
`pareto_frontier` / `alternatives` 中给出全部非支配查法及精确分数
`expected_nights_ratio=[分子,分母]`。任何被另一查法两项不劣且一项更优的方案
都不会被选为当前单。

## 现场执行与恢复契约

- 领揭查任务即计 1 处灰缝，领底片任务即计 1 夜；费用由任务行聚合，
  同一任务的并发/重试不会产生第二条计费记录。
- 两班并发领同一单：事务串行 + `UNIQUE(order_id,node_id)`，两边拿到同一
  `task_id`。
- 进程中断后用原 `order_id` 调 `read-brick-recheck-order`：
  `joints_spent`/`nights_spent` 认回已花代价，`current_task` 仍是
  `status:"claimed"`、`reply:null` 的原任务，可继续提交原回话。
- 每次回话后回读：`confirmed_overlimit_bricks` 是所有剩余对应关系中必为超限的
  砖位，`ambiguous_bricks` 是仍有两种说法、留给下一项的位置，
  `ruled_out_bricks` 是已排除位置。
- 最后一项回话使决策树到达叶节点时，订单置 `completed`，
  `overlimit_bricks` 与现场揭查认出的试件/底片回话推导出的真相一致；
  `fulfillment.promise_kept` 核对实际伤缝/夜数不超过开单承诺。
