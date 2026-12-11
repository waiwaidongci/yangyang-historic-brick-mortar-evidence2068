# 砖墙保护项目的砂浆相容性实验批次的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`find-mortar-compatibility-records` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `open-evidence-shelf` | `clock` |
| 2 | `register-audience` | `epoch` |
| 3 | `stage-mortar-lab-bundle` | `accepted`、`rejected` |
| 4 | `stage-mortar-lab-bundle` | `replayed` |
| 5 | `publish-mortar-lab-bundle` | `generation` |
| 6 | `find-mortar-compatibility-records` | `decision`、`edition` |
| 7 | `open-mortar-citation-question` | `turn`、`decision` |
| 8 | `prepare-evidence-copy` | `status` |
| 9 | `issue-evidence-copy` | `status` |
| 10 | `stage-mortar-lab-bundle` | `accepted` |
| 11 | `find-mortar-compatibility-records` | `decision`、`generation` |
| 12 | `publish-mortar-lab-bundle` | `generation` |
| 13 | `read-current-evidence` | `changed`、`decision` |
| 14 | `issue-evidence-copy` | HTTP 410 |
| 15 | `diagnose-mortar-compatibility` | `diagnostic`、`issuable`、`violation_count` |
| 16 | `record-evidence-diagnostic` | `diagnostic`、`issuable` |
| 17 | `stage-mortar-lab-bundle` | `accepted` |
| 18 | `publish-mortar-lab-bundle` | `generation` |
| 19 | `record-evidence-diagnostic` | `diagnostic`、`issuable` |
| 20 | `diagnose-mortar-compatibility` | `diagnostic`、`issuable`、`violation_count` |
| 21 | `diagnostic-run-history` | `runs` |
| 22 | `refine-evidence-question` | `turn`、`decision` |
| 23 | `prepare-evidence-copy` | `status` |
| 24 | `issue-evidence-copy` | `status`、`edition` |
| 25 | `revoke-audience` | `epoch` |
| 26 | `read-current-evidence` | HTTP 403 |
