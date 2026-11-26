# 互认与试产放行服务

`service.py` 在回环地址 8088 端口提供 HTTP 服务，供实验室、质量组和客户对接系统调用。
只依赖标准库；所有需要按时间线判定的接口都显式接收带时区的业务时间，服务端不用本机时钟代替业务时间。
启动默认载入 `fixtures/exchange.json` 的静态资料与客户许可；更正通知、撤回通知与产线回执属于运行期事件，通过接口显式登记。

## 角色与判定口径

- **配对**只在同一留存样上的两种检测方法有效签发之间成立，要求实物一致、报告装配压力相同、测试项目相同、测量时间差不超过该客户允许的分钟数，且换算到 `W/(m·K)` 后的差值不超过该客户限值。
- 每个客户的压力区间、最低有效配对数、允许差值、适用工厂各自独立；不允许跨客户借区间，也不允许把同料号不同样件拼成一对。证据不足时 `gaps` 给出逐样件的缺项原因。
- 原始结果（`raw`）、复测结果（`retest`）只留痕，不能进入配对与许可证据；只有签发版（`issued`）可以。
- **许可**（签字）固定签字时看到的证据报告版本、产线、压力范围与时段。许可过期不自动复活，客户可撤回尚未消耗的许可。
- 更正版只有在独立更正通知公布之后才成为有效签发；未获原签署方确认前，新方法证据失效，客户若同时接受原方法则只能继续使用原方法。
- **放行申请的决定在申请时点冻结**：后来补签不能把已拒绝的请求改写成成功，被拒批只能重新发起申请。同一装配批同时只能持有一份有效放行。
- 客户允许部分放行时各批独立判定；要求整单同法时，全单必须落在同一种检测方法上，否则整单各批拒绝。
- 更正或撤回生效时，已下达产线、尚未经产线确认开工的放行进入停用对账。回执证实开工早于停用的，按已开工保护，保留原来获准采用的报告并登记补验范围；回执显示停用后才开工的，停用成立并记违规；无回执的装配批保持不确定，同工单的后续未对账批一并列示。

## 接口

除 `GET /health` 外，时间参数均为带偏移的 ISO 8601 字符串。错误统一返回 `400` 与中文 `message`，未知路径返回 `404`。

### 基础资料

- `POST /v1/methods`：检测方法，`role` 取 `original`/`new`，缺省按名称是否含“原”推断。
- `POST /v1/samples`：留存样件（`id`、`grade`、`batch`）。
- `POST /v1/customers`：认可条件（压力区间、`min_pairs`、`limit`、`max_gap_min`、`partial`、`original`、适用工厂）。
- `POST /v1/work-orders`：工单与装配批 `[批, 产线, 压力]`。

### 实验室上报

- `POST /v1/reports`：报告。正文可带 `stage`（`raw`/`retest`/`issued`，默认 `issued`）与 `arrived`；更正版用 `supersedes` 指向同一样件、同一方法的上一版。
- `POST /v1/receipts`：《产线放行回执》，设备单位可重送同一 `id`，按 `id` 覆盖；`happened` 不得晚于 `arrived`，`phase` 取 `started`/`no_start`。
- `POST /v1/partner/sync`：从对接方回执服务（如 `partner.py`）拉取 `at` 之前可查见的回执并登记；对接方不可用时返回 `400`，不产生假回执。

### 质量组判定

- `GET /v1/evaluations?customer=&at=`：某客户在该时点的配对结果与缺项。
- `POST /v1/recognitions`：创建认可申请，记录创建时的证据版本与是否满足最低配对数。
- `GET /v1/rejudge?customer=&at=`：更正/撤回之后重新判断，返回当前配对、受影响的认可申请与该客户全部许可 id。
- `POST /v1/changes`：登记变更通知。`kind` 取 `correct_report`（报告更正，`reference` 指向更正版）、`withdraw_report`（整份结果撤销，该报告自 `effective` 起退出有效签发）或 `withdraw_signature`（客户撤回许可），返回生成的停用通知（每条有独立 id）。
- `POST /v1/confirmations`：就仍符合约定的更正版向原签署方申请确认；更正后不再符合约定会被拒绝。
- `POST /v1/confirmations/{id}/decisions`：签署方确认或驳回，只能决定一次。
- `GET /v1/signatures/{id}?at=`：许可在该时点的状态（`active`/`stale`/`confirmed`/`expired`/`withdrawn`/`not_yet_signed`）。

### 放行与对账

- `POST /v1/releases`：正文 `{"work_order": ..., "at": ...}`，返回各装配批的放行决定及依据的许可与证据报告。
- `POST /v1/reconcile`：按 `at` 时点可查见的回执对账停用批，返回 `reconciled`、`uncertain` 与受影响后续批。
- `GET /v1/uncertain-batches?at=`：只读查看当前仍缺回执、无法对账的装配批及受影响后续批，不改变任何状态。
- `POST /v1/rechecks/{id}/close`：补验完成后关闭补验记录。

### 客户对接系统

- `GET /v1/customers/{customer}/work-orders/{work_order}?at=`：客户按自己的工单编号查询。
  工单不属于该客户时与不存在同样返回 `400`，避免存在性外泄；返回内容只含本客户的认可、许可、放行、回执与待补验项。

## 本机运行

```bash
python3 service.py            # 默认 8088，载入 fixtures/exchange.json
python3 service.py --empty    # 空库启动
python3 service.py --port 0   # 自动分配端口，启动时打印实际地址
```

时间线回放顺序见 `tests/test_service.py` 的完整工作流用例：
放行 → 更正停用 → 撤回停用 → 回执登记 → 对账（保护/停用/违规开工/不确定）→ 客户隔离查询。
