# 种质资源分类学名称操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `stage-taxonomy` | version |
| 2 | `activate-taxonomy` | activation |
| 3 | `submit-accession` | admitted |
| 4 | `submit-accession` | admitted |
| 5 | `declare-loan-terms` | control_version |
| 6 | `declare-loan-terms` | control_version |
| 7 | `resolve-loan-name` | total, policy_version |
| 8 | `resolve-loan-name` | HTTP 422 |
| 9 | `issue-loan-referral` | status, key |
| 10 | `submit-accession` | admitted |
| 11 | `get-accession` | source |
| 12 | `stage-taxonomy` | version |
| 13 | `activate-taxonomy` | activation |
| 14 | `resolve-loan-name` | total, policy_version |
| 15 | `declare-loan-terms` | control_version |
| 16 | `resolve-loan-name` | total |
| 17 | `activate-taxonomy` | activation, version |
| 18 | `resolve-loan-name` | total, policy_version |
| 19 | `submit-accession` | admitted |
| 20 | `resolve-loan-name` | total |
| 21 | `loan-referral-history` | 动作执行成功 |
