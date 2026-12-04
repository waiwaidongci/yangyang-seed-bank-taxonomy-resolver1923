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

## 整批借样动作

| 动作 | 说明 |
| --- | --- |
| `open-loan-batch` | 按一批申请项整批配对，可重放；返回每项的馆藏、排名、证据 token 与方案摘要 |
| `loan-batch-plan` | 读取当前方案及每项 `planned`/`issued`/`cancelled` 状态 |
| `replan-loan-batch` | 词典或控制变更后，仅对未签项按新匹配重排，已签项固定 |
| `issue-batch-item` | 事务内重校验后签发单项并占用馆藏数量，重试不重复占量 |
| `revoke-batch-item` | 撤单并归还数量，随后未签项重新配对 |
| `batch-referral` | 按转介号回读原学名路径、来源路径与谱系摘要 |
| `batch-referral-history` | 按客户列出转介回执 |

每个申请项带唯一 `item_ref` 与 `criteria`（学名、分组、数量）。单项数量必须由一份馆藏
整体满足；方案先最大化配齐项数，同数时按申请顺序选择排名靠前的馆藏。

