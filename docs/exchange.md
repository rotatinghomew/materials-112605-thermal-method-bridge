# 产线放行回执

报告压力用 kPa，导热系数用 W/(m·K) 或 mW/(m·K)。客户的测量窗、压力区间和厂线范围互不代用。样件标识由实验室共享。产线校验回执中的批标识、回执标识与实际开工时间。一次停止传递只追加有独立标识的通知。

资料使用 UTF-8 JSON。每个集合各自维护记录 id，跨集合引用使用相应记录 id。事件中的 happened 是业务发生时间，arrived 是对接方可提供该回执的时间。到达时间不能代替业务时间。这些记录来自不同流程阶段，读到一个回执并不代表本地已做过相应操作。

## `methods`

实验室方法和可签发机构。字段为 `id`, `lab`, `name`, `role`, `unit`。`role` 取 `original`（原探头方法）或 `new`（新探头方法），服务据此判定整单同法与原方法回退。

## `samples`

同一实物可有两家实验室的读数。字段为 `id`, `grade`, `batch`。

## `reports`

签发记录。supersedes 为空表示没有上一版。字段为 `id`, `sample`, `method`, `pressure`, `value`, `metric`, `measured`, `supersedes`。

## `customers`

客户接受条件。max_gap_min 为一对报告允许相差的分钟数，limit 为换算后的绝对差。字段为 `id`, `plants`, `low`, `high`, `min_pairs`, `limit`, `max_gap_min`, `partial`, `original`。

## `requests`

工单按客户、产线和施压条件分批。字段为 `id`, `customer`, `lines`。

## `signatures`

客户发来的签认，actual 为客户所见签字时间。expires 为不再适用时点。字段为 `id`, `customer`, `reports`, `plant`, `low`, `high`, `actual`, `expires`。

## `changes`

质量组的收件。报告更正、报告撤销或客户撤回；各类型凭据保留源身份。字段为 `id`, `kind`, `reference`, `effective`。`kind` 取 `correct_report`、`withdraw_report`、`withdraw_signature`。

## `receipts`

设备单位可重送同一 id。happened 是机器动作时间，arrived 是该回执可查询时间。字段为 `id`, `batch`, `phase`, `happened`, `arrived`。

## 回执查询

本机回放只提供对接方的既有回执。`GET /v1/receipts?at=...` 的 `at` 是 URL 编码后的带偏移时间，返回对象中 `receipts` 是在该时间之前及当时可取得的回执。同一条数据可以在连续查询中出现，列表先后不代表业务先后。`503` 表示当前无法查询回执。

指定 `--journal` 时，`POST /v1/dispatches` 接收本地联调请求并登记原文。接收只代表到达对手方，不会生成履约回执。指定 `--drop-reply` 可在接收后断开。请求正文由业务客户端提供，回执仍由交换资料独立给出。
