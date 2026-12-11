# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 西窗查证与砖位复查

西窗查证动作 `verify-west-window-batch` 按墙段与 28 天参照带返回精确的超限试件
集合（59 张七天卡只计数、不入超限集合，归档前后一致）。砖位复查动作族为
`open-brick-recheck-order`（不可行返回 409 `brick_recheck_infeasible` 且不落单）、
`plan-brick-recheck-order`（只试算 Pareto 前沿）、`claim-brick-recheck-task`
（并发领取去重、重试不重复计费）、`submit-brick-recheck-reply`
（揭查回 `specimen`，底片回 `positive`）、`read-brick-recheck-order`
（已花灰缝/夜数、待回话任务、已坐实与存疑砖位）和 `list-brick-recheck-orders`。
这些动作同时注册了 `open-brick-position-recheck-order`、
`read-brick-recheck`、`claim-recheck-task`、`reply-recheck`、
`find-west-window-overlimit` 等别名；字段名兼容 `positions/samples/overlimit_specimens/
max_uncover/max_wait_nights/rolls` 等拼写。完整契约与经典算例指标见
[BRICK_RECHECK.md](BRICK_RECHECK.md)。
