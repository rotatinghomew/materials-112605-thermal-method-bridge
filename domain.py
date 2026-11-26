"""导热垫检测方法互认与试产放行的领域规则。

本模块只依赖标准库，不做 HTTP 与持久化，所有判定都显式传入业务时间，
便于按时间线回放“换探头并行期”里的每一步决定。
"""
from dataclasses import dataclass, field
from datetime import datetime

# 报告在其生命周期内的三类结果：只有签发版可以进入配对与许可证据。
STAGE_RAW = "raw"
STAGE_RETEST = "retest"
STAGE_ISSUED = "issued"
RESULT_STAGES = (STAGE_RAW, STAGE_RETEST, STAGE_ISSUED)

# 放行单状态。
REL_REJECTED = "rejected"                  # 申请被拒，决定永久冻结
REL_PENDING = "pending_receipt"            # 已下达产线，等待产线确认开工
REL_AWAITING = "awaiting_reconcile"        # 遇停用/撤回，等待回执对账
REL_PROTECTED = "protected"                # 回执证实停用前已开工，按已开工处理
REL_STOPPED = "stopped"                    # 回执证实未开工，停用成立
REL_IRREGULAR = "irregular_start"          # 回执显示停用之后才开工，停用成立

# 配对缺项原因码。
GAP_MISSING_METHOD = "MISSING_METHOD"          # 缺另一检测方法的有效签发
GAP_PRESSURE_MISMATCH = "PRESSURE_MISMATCH"    # 同一样件两份报告压力不一致
GAP_PRESSURE_RANGE = "PRESSURE_OUT_OF_RANGE"   # 压力不在本客户认可区间
GAP_METRIC = "METRIC_MISMATCH"                 # 测试项目不一致
GAP_WINDOW = "WINDOW_EXCEEDED"                 # 测量窗口超出本客户允许差值
GAP_VALUE = "GAP_EXCEEDED"                     # 单位换算后差值超限

VALID_RELEASE_STATES = {REL_PENDING, REL_AWAITING, REL_PROTECTED}


class DomainError(Exception):
    """业务规则冲突，HTTP 层映射为 4xx。"""


class ValidationError(DomainError):
    """入参不满足基本完整性要求。"""


class ConflictError(DomainError):
    """当前状态下不允许该操作。"""


def parse_time(text):
    if not isinstance(text, str):
        raise ValidationError("时间须为 ISO 8601 字符串")
    instant = datetime.fromisoformat(text)
    if instant.utcoffset() is None:
        raise ValidationError("时间须包含时区偏移")
    return instant


def _to_base(value, unit):
    """换算到 W/(m·K)，保证不同报告单位可以比较。"""
    if unit.startswith("mW"):
        return value / 1000.0
    return float(value)


@dataclass
class Store:
    methods: dict = field(default_factory=dict)
    samples: dict = field(default_factory=dict)
    reports: dict = field(default_factory=dict)
    customers: dict = field(default_factory=dict)
    work_orders: dict = field(default_factory=dict)
    recognitions: dict = field(default_factory=dict)
    signatures: dict = field(default_factory=dict)
    confirmations: dict = field(default_factory=dict)
    changes: dict = field(default_factory=dict)
    releases: dict = field(default_factory=dict)
    receipts: dict = field(default_factory=dict)
    stops: dict = field(default_factory=dict)
    rechecks: dict = field(default_factory=dict)
    _seq: int = 0

    def next_id(self, prefix):
        self._seq += 1
        return f"{prefix}-{self._seq}"


# ---------------------------------------------------------------- 基础资料

def add_method(store, rec):
    rid = rec.get("id")
    if not rid:
        raise ValidationError("方法缺少 id")
    if rid in store.methods:
        raise ConflictError(f"方法 {rid} 已存在")
    method = dict(rec)
    role = method.get("role")
    if role is None:
        # 启发式兜底：名称里带“原”的视为原探头，其余视为新探头。
        role = "original" if "原" in method.get("name", "") else "new"
    if role not in ("original", "new"):
        raise ValidationError("方法 role 仅支持 original / new")
    method["role"] = role
    store.methods[rid] = method
    return method


def add_sample(store, rec):
    rid = rec.get("id")
    if not rid:
        raise ValidationError("样件缺少 id")
    if rid in store.samples:
        raise ConflictError(f"样件 {rid} 已存在")
    store.samples[rid] = dict(rec)
    return store.samples[rid]


def add_customer(store, rec):
    rid = rec.get("id")
    required = ("id", "plants", "low", "high", "min_pairs", "limit",
                "max_gap_min", "partial", "original")
    missing = [k for k in required if k not in rec]
    if missing:
        raise ValidationError(f"客户 {rid or ''} 缺少字段 {missing}")
    if rid in store.customers:
        raise ConflictError(f"客户 {rid} 已存在")
    store.customers[rid] = dict(rec)
    return store.customers[rid]


def add_work_order(store, rec):
    rid = rec.get("id")
    if not rid:
        raise ValidationError("工单缺少 id")
    if rid in store.work_orders:
        raise ConflictError(f"工单 {rid} 已存在")
    if rec.get("customer") not in store.customers:
        raise ValidationError(f"客户 {rec.get('customer')} 不存在")
    lines = []
    seen = set()
    for item in rec.get("lines", []):
        if len(item) != 3:
            raise ValidationError("产线行须为 [装配批, 产线, 压力]")
        batch, line, pressure = item
        if batch in seen:
            raise ValidationError(f"装配批 {batch} 在工单中重复")
        seen.add(batch)
        lines.append({"batch": batch, "line": line, "pressure": pressure})
    order = {"id": rid, "customer": rec["customer"], "lines": lines}
    store.work_orders[rid] = order
    return order


def add_report(store, rec, stage=STAGE_ISSUED, arrived=None):
    rid = rec.get("id")
    if not rid:
        raise ValidationError("报告缺少 id")
    if rid in store.reports:
        raise ConflictError(f"报告 {rid} 已存在")
    if stage not in RESULT_STAGES:
        raise ValidationError(f"未知结果阶段 {stage}")
    for key in ("sample", "method", "pressure", "value", "metric", "measured"):
        if key not in rec:
            raise ValidationError(f"报告 {rid} 缺少字段 {key}")
    if rec["sample"] not in store.samples:
        raise ValidationError(f"样件 {rec['sample']} 不存在")
    if rec["method"] not in store.methods:
        raise ValidationError(f"方法 {rec['method']} 不存在")
    supersedes = rec.get("supersedes")
    if supersedes is not None:
        old = store.reports.get(supersedes)
        if old is None:
            raise ValidationError(f"被更正报告 {supersedes} 不存在")
        if old["sample"] != rec["sample"] or old["method"] != rec["method"]:
            raise ValidationError("更正版必须与原版属于同一样件、同一方法")
    report = dict(rec)
    report["stage"] = stage
    report["arrived"] = parse_time(arrived).isoformat() if arrived else rec["measured"]
    store.reports[rid] = report
    return report


def add_receipt(store, rec):
    """产线回执；设备单位可重送同一 id，按 id 覆盖更新。"""
    rid = rec.get("id")
    for key in ("batch", "phase", "happened", "arrived"):
        if key not in rec:
            raise ValidationError(f"回执 {rid or ''} 缺少字段 {key}")
    happened = parse_time(rec["happened"])
    arrived = parse_time(rec["arrived"])
    if happened > arrived:
        raise ValidationError("业务时间不能晚于回执可查询时间")
    if rec["phase"] not in ("started", "no_start"):
        raise ValidationError("回执 phase 仅支持 started / no_start")
    store.receipts[rid] = {
        "id": rid, "batch": rec["batch"], "phase": rec["phase"],
        "happened": happened.isoformat(), "arrived": arrived.isoformat(),
    }
    return store.receipts[rid]


# ---------------------------------------------------------------- 更正生效时间

def correction_notice_at(store, report_id):
    """更正通知的生效时间；没有独立通知则返回 None（对签字证据不构成公布）。"""
    for change in store.changes.values():
        if change["kind"] == "correct_report" and change["reference"] == report_id:
            return parse_time(change["effective"])
    return None


def withdrawn_report_at(store, report_id):
    """报告撤销通知的生效时间；未撤销返回 None。"""
    for change in store.changes.values():
        if change["kind"] == "withdraw_report" and change["reference"] == report_id:
            return parse_time(change["effective"])
    return None


def issued_heads(store, at):
    """在 at 时点仍然有效的签发版报告。

    更正版在其更正通知公布之前不可见；公布之后被它替代的旧版退出。
    原始结果、复测结果不属于签发版，不参与配对与许可证据。
    """
    heads = {}
    for rid, report in store.reports.items():
        if report["stage"] != STAGE_ISSUED:
            continue
        withdrawn_at = withdrawn_report_at(store, rid)
        if withdrawn_at is not None and withdrawn_at <= at:
            continue
        if report.get("supersedes") is not None:
            # 更正版自更正通知公布时刻起才成为有效签发；没有通知则不可见。
            notice_at = correction_notice_at(store, rid)
            if notice_at is None or notice_at > at:
                continue
        superseded_at = None
        for newer in store.reports.values():
            if newer.get("supersedes") == rid and newer["stage"] == STAGE_ISSUED:
                notice_at = correction_notice_at(store, newer["id"])
                if notice_at is not None and notice_at <= at:
                    superseded_at = notice_at
                    break
        if superseded_at is None:
            heads[rid] = report
    return heads


# ---------------------------------------------------------------- 配对判定

def _pair_gap(sample_id, reason, reports, detail):
    return {"sample": sample_id, "reason": reason, "reports": reports, "detail": detail}


def evaluate_pairs(store, customer_id, at):
    """按某客户签署的认可条件评估留存样配对，返回配对与缺项。

    每个客户独立评估：区间、最低配对数、差值都只取本客户的条件，
    绝不拿另一客户的区间补齐，也绝不跨样件拼凑。
    """
    customer = store.customers.get(customer_id)
    if customer is None:
        raise ValidationError(f"客户 {customer_id} 不存在")
    at = parse_time(at) if isinstance(at, str) else at
    heads = issued_heads(store, at)
    by_sample = {}
    for rid, report in heads.items():
        by_sample.setdefault(report["sample"], {})[rid] = report

    pairs, gaps = [], []
    for sample_id, reports in sorted(by_sample.items()):
        sample = store.samples[sample_id]
        methods = {store.reports[r]["method"]: r for r in reports}
        if len(methods) < 2:
            gaps.append(_pair_gap(
                sample_id, GAP_MISSING_METHOD, sorted(reports),
                f"样件 {sample_id}（料号 {sample['grade']}）只有一种检测方法的有效签发，"
                "不能与同料号的其他样件拼凑"))
            continue
        # 同一实物上的跨方法报告两两配对；每方法当前只有一个签发头时即一对一。
        method_ids = sorted(methods)
        report_a = reports[methods[method_ids[0]]]
        report_b = reports[methods[method_ids[1]]]
        pair_reports = [report_a["id"], report_b["id"]]
        unit_a = store.methods[report_a["method"]]["unit"]
        unit_b = store.methods[report_b["method"]]["unit"]

        if report_a["pressure"] != report_b["pressure"]:
            gaps.append(_pair_gap(sample_id, GAP_PRESSURE_MISMATCH, pair_reports,
                                  f"压力 {report_a['pressure']} ≠ {report_b['pressure']}"))
            continue
        pressure = report_a["pressure"]
        if not (customer["low"] <= pressure <= customer["high"]):
            gaps.append(_pair_gap(
                sample_id, GAP_PRESSURE_RANGE, pair_reports,
                f"压力 {pressure} 不在客户 {customer_id} 的认可区间 "
                f"[{customer['low']}, {customer['high']}] 内，不得借用其他客户区间"))
            continue
        if report_a["metric"] != report_b["metric"]:
            gaps.append(_pair_gap(sample_id, GAP_METRIC, pair_reports,
                                  f"测试项目 {report_a['metric']} ≠ {report_b['metric']}"))
            continue
        t_a = parse_time(report_a["measured"])
        t_b = parse_time(report_b["measured"])
        gap_min = abs((t_a - t_b).total_seconds()) / 60.0
        if gap_min > customer["max_gap_min"]:
            gaps.append(_pair_gap(
                sample_id, GAP_WINDOW, pair_reports,
                f"测量窗口相差 {gap_min:g} 分钟，超过允许的 {customer['max_gap_min']} 分钟"))
            continue
        base_a = _to_base(report_a["value"], unit_a)
        base_b = _to_base(report_b["value"], unit_b)
        diff = abs(base_a - base_b)
        if diff > customer["limit"]:
            gaps.append(_pair_gap(
                sample_id, GAP_VALUE, pair_reports,
                f"换算到 W/(m·K) 后差值 {diff:g} 超过限值 {customer['limit']}"))
            continue
        pairs.append({
            "sample": sample_id,
            "grade": sample["grade"],
            "reports": pair_reports,
            "pressure": pressure,
            "window_min": gap_min,
            "converted": {"unit": "W/(m·K)",
                          "values": {report_a["id"]: base_a, report_b["id"]: base_b},
                          "difference": diff},
        })

    return {
        "customer": customer_id,
        "at": at.isoformat(),
        "pair_count": len(pairs),
        "min_pairs": customer["min_pairs"],
        "meets_min": len(pairs) >= customer["min_pairs"],
        "pairs": pairs,
        "gaps": gaps,
    }


# ---------------------------------------------------------------- 认可申请

def create_recognition(store, rec):
    rid = rec.get("id")
    customer_id = rec.get("customer")
    grade = rec.get("grade")
    at = parse_time(rec.get("at"))
    if not rid or not customer_id or not grade:
        raise ValidationError("认可申请须提供 id、customer、grade")
    if rid in store.recognitions:
        raise ConflictError(f"认可申请 {rid} 已存在")
    evaluation = evaluate_pairs(store, customer_id, at)
    evidence = sorted({r for pair in evaluation["pairs"] for r in pair["reports"]})
    record = {
        "id": rid, "customer": customer_id, "grade": grade,
        "created_at": at.isoformat(), "evidence": evidence,
        "supported": evaluation["meets_min"],
        "snapshot": evaluation, "stale": False,
    }
    store.recognitions[rid] = record
    return record


def _recognitions_touching(store, report_ids):
    touched = []
    for rec in store.recognitions.values():
        if set(rec["evidence"]) & set(report_ids):
            touched.append(rec["id"])
    return touched


def rejudge(store, customer_id, at):
    """撤销或更正之后重新判断：配对现状、受影响的认可申请与许可。"""
    at = parse_time(at) if isinstance(at, str) else at
    evaluation = evaluate_pairs(store, customer_id, at)
    current_heads = set(issued_heads(store, at))
    impacted = []
    for rec in store.recognitions.values():
        if rec["customer"] != customer_id:
            continue
        lost = [r for r in rec["evidence"] if r not in current_heads]
        if lost:
            rec["stale"] = True
            impacted.append({"recognition": rec["id"], "superseded_reports": lost})
    signatures = [s["id"] for s in store.signatures.values()
                  if s["customer"] == customer_id]
    return {"evaluation": evaluation, "impacted_recognitions": impacted,
            "signatures": signatures}


# ---------------------------------------------------------------- 客户许可

def create_signature(store, rec):
    sid = rec.get("id")
    customer_id = rec.get("customer")
    if not sid or not customer_id:
        raise ValidationError("许可须提供 id、customer")
    if sid in store.signatures:
        raise ConflictError(f"许可 {sid} 已存在")
    if customer_id not in store.customers:
        raise ValidationError(f"客户 {customer_id} 不存在")
    reports = rec.get("reports", [])
    if not reports:
        raise ValidationError("许可须覆盖至少一份证据报告")
    for rid in reports:
        report = store.reports.get(rid)
        if report is None:
            raise ValidationError(f"报告 {rid} 不存在")
        if report["stage"] != STAGE_ISSUED:
            raise ValidationError(f"报告 {rid} 尚未签发，不能作为签字证据")
    for key in ("plant", "low", "high", "actual", "expires"):
        if key not in rec:
            raise ValidationError(f"许可 {sid} 缺少字段 {key}")
    actual = parse_time(rec["actual"])
    expires = parse_time(rec["expires"])
    if expires <= actual:
        raise ValidationError("许可到期时间必须晚于签字时间")
    record = {
        "id": sid, "customer": customer_id, "reports": list(reports),
        "plant": list(rec["plant"]), "low": rec["low"], "high": rec["high"],
        "actual": actual.isoformat(), "expires": expires.isoformat(),
        "withdrawn": False,
    }
    store.signatures[sid] = record
    return record


def _withdrawn_at(store, signature_id):
    for change in store.changes.values():
        if (change["kind"] == "withdraw_signature"
                and change["reference"] == signature_id):
            return parse_time(change["effective"])
    return None


def _confirmed_head(store, signature, report_id, at):
    for conf in store.confirmations.values():
        if (conf["signature"] == signature["id"] and conf["report"] == report_id
                and conf["confirmed"] and parse_time(conf["decided_at"]) <= at):
            return conf
    return None


def signature_state(store, signature_id, at):
    """许可在 at 时点的状态；过期许可不会自动复活。"""
    sig = store.signatures.get(signature_id)
    if sig is None:
        raise ValidationError(f"许可 {signature_id} 不存在")
    at = parse_time(at) if isinstance(at, str) else at
    withdrawn = _withdrawn_at(store, signature_id)
    if withdrawn is not None and withdrawn <= at:
        return {"state": "withdrawn", "since": withdrawn.isoformat()}
    if at >= parse_time(sig["expires"]):
        return {"state": "expired", "since": sig["expires"]}
    if at < parse_time(sig["actual"]):
        return {"state": "not_yet_signed", "since": sig["actual"]}
    stale_reports = []
    confirmed_reports = []
    for rid in sig["reports"]:
        report = store.reports.get(rid)
        if report is None:
            stale_reports.append(rid)
            continue
        gone_at = withdrawn_report_at(store, rid)
        if gone_at is not None and gone_at <= at:
            stale_reports.append(rid)
            continue
        superseder = next((n for n in store.reports.values()
                           if n.get("supersedes") == rid), None)
        if superseder is not None:
            # 许可只对签字时看到的证据版本负责：没有独立更正通知的更正版，
            # 不改变签字证据的有效性。
            notice_at = correction_notice_at(store, superseder["id"])
            if notice_at is not None and notice_at <= at:
                if _confirmed_head(store, sig, superseder["id"], at):
                    confirmed_reports.append(superseder["id"])
                else:
                    stale_reports.append(rid)
    if stale_reports:
        return {"state": "stale", "superseded_reports": stale_reports}
    if confirmed_reports:
        return {"state": "confirmed", "confirmed_reports": confirmed_reports}
    return {"state": "active"}


def _signature_covers(sig, line, pressure, at):
    if isinstance(at, str):
        at = parse_time(at)
    return (line in sig["plant"] and sig["low"] <= pressure <= sig["high"]
            and parse_time(sig["actual"]) <= at < parse_time(sig["expires"]))


def request_confirmation(store, rec):
    """报告更正后仍符合约定时，质量组可请原签署方确认更正版。"""
    cid = rec.get("id")
    sig_id = rec.get("signature")
    new_report_id = rec.get("report")
    at = parse_time(rec.get("at"))
    sig = store.signatures.get(sig_id)
    if sig is None:
        raise ValidationError(f"许可 {sig_id} 不存在")
    new_report = store.reports.get(new_report_id)
    if new_report is None or new_report.get("supersedes") is None:
        raise ValidationError(f"报告 {new_report_id} 不是更正版")
    if new_report["sample"] != store.reports[new_report["supersedes"]]["sample"]:
        raise ValidationError("更正版与原版必须属于同一实物")
    # 更正版仍须满足该客户的配对条件，才允许提请确认。
    evaluation = evaluate_pairs(store, sig["customer"], at)
    still_ok = any(new_report_id in pair["reports"] for pair in evaluation["pairs"])
    if not still_ok:
        raise ConflictError("更正后不再符合约定条件，不能申请确认；只能继续使用原方法")
    record = {"id": cid, "signature": sig_id, "report": new_report_id,
              "requested_at": at.isoformat(), "confirmed": False,
              "decided_at": None}
    store.confirmations[cid] = record
    return record


def decide_confirmation(store, confirmation_id, confirmed, at):
    conf = store.confirmations.get(confirmation_id)
    if conf is None:
        raise ValidationError(f"确认申请 {confirmation_id} 不存在")
    if conf["decided_at"] is not None:
        raise ConflictError("签署方已经作出决定，不可重复确认")
    at = parse_time(at) if isinstance(at, str) else at
    conf["confirmed"] = bool(confirmed)
    conf["decided_at"] = at.isoformat()
    return conf


# ---------------------------------------------------------------- 放行判定

def _method_kind(store, method_id):
    return store.methods[method_id]["role"]


def _current_head(store, signature, report_id, at):
    """沿更正链找到该证据在 at 时点的当前有效头。

    更正版未经原签署方确认前不能替代原证据；未到公布时间的更正版也不可见。
    返回 None 表示该证据在 at 时点没有可用的有效签发（已被更正但未确认）。
    """
    current = report_id
    while True:
        gone_at = withdrawn_report_at(store, current)
        if gone_at is not None and gone_at <= at:
            return None
        superseder = next((n for n in store.reports.values()
                           if n.get("supersedes") == current), None)
        if superseder is None:
            return current
        notice_at = correction_notice_at(store, superseder["id"])
        if notice_at is None or notice_at > at:
            return current
        if _confirmed_head(store, signature, superseder["id"], at):
            current = superseder["id"]
            continue
        return None


def _eligible_signature(store, customer_id, line, pressure, at, kind):
    """找出在 at 时点能支撑该批、该方法的有效许可及其当前有效证据。"""
    candidates = []
    for sig in store.signatures.values():
        if sig["customer"] != customer_id:
            continue
        if not _signature_covers(sig, line, pressure, at):
            continue
        state = signature_state(store, sig["id"], at)["state"]
        # 更正未确认时，新方法证据失效；原方法（客户同时接受）仍可继续使用。
        usable = {"active", "confirmed"} if kind == "new" else {"active", "confirmed", "stale"}
        if state not in usable:
            continue
        heads = {_current_head(store, sig, rid, at) for rid in sig["reports"]
                 if rid in store.reports}
        reports = sorted(rid for rid in heads
                         if rid is not None
                         and _method_kind(store, store.reports[rid]["method"]) == kind)
        if not reports:
            continue
        candidates.append((sig, reports, state))
    if not candidates:
        return None
    # 多个许可都可用时，取签字时间最晚者，保证用的是客户最新承诺。
    candidates.sort(key=lambda item: parse_time(item[0]["actual"]), reverse=True)
    sig, reports, state = candidates[0]
    return {"signature": sig["id"], "state": state, "reports": reports}


def _batch_options(store, customer, line, pressure, at):
    options = {}
    new_choice = _eligible_signature(store, customer["id"], line, pressure, at, "new")
    if new_choice:
        options["new"] = new_choice
    if customer["original"]:
        original_choice = _eligible_signature(
            store, customer["id"], line, pressure, at, "original")
        if original_choice:
            options["original"] = original_choice
    return options


def _existing_valid_release(store, batch):
    for rel in store.releases.values():
        if rel["batch"] == batch and rel["status"] in VALID_RELEASE_STATES:
            return rel
    return None


def create_release(store, work_order_id, at):
    """生产系统为工单申请放行；申请结果在申请时点冻结，事后不改写。"""
    at = parse_time(at) if isinstance(at, str) else at
    order = store.work_orders.get(work_order_id)
    if order is None:
        raise ValidationError(f"工单 {work_order_id} 不存在")
    customer = store.customers[order["customer"]]

    # 同一个装配批只能持有一份有效放行；被拒/已停用的批允许重新申请。
    for row in order["lines"]:
        held = _existing_valid_release(store, row["batch"])
        if held is not None:
            raise ConflictError(
                f"装配批 {row['batch']} 已持有有效放行 {held['id']}，不可重复申请")

    per_batch = []
    for row in order["lines"]:
        options = _batch_options(store, customer, row["line"], row["pressure"], at)
        per_batch.append((row, options))

    decisions = []
    if customer["partial"]:
        for row, options in per_batch:
            decisions.append(_decide_batch(store, order, row, options, at))
    else:
        # 整单必须使用同一检测方法：取所有批都能支撑的方法，优先新方法。
        common_new = all("new" in opt for _, opt in per_batch)
        common_original = all("original" in opt for _, opt in per_batch)
        chosen = "new" if common_new else ("original" if common_original else None)
        for row, options in per_batch:
            if chosen is not None and chosen in options:
                decisions.append(_decide_batch(store, order, row, options, at, chosen))
            else:
                reason = "整单须使用同一检测方法，但本批缺少可共用方法的有效许可"
                if not options:
                    reason = "没有覆盖本批产线、压力与约定时段的有效许可"
                decisions.append(_rejected(store, order, row, at, reason))
    return {"work_order": work_order_id, "at": at.isoformat(),
            "releases": [store.releases[d] for d in decisions]}


def _decide_batch(store, order, row, options, at, force_method=None):
    # 默认优先使用新探头方法；新方法不可用且客户同时接受原方法时才回退原方法。
    method = force_method or ("new" if "new" in options else
                              ("original" if "original" in options else None))
    if method is None:
        return _rejected(store, order, row, at,
                         "没有覆盖本批产线、压力与约定时段的有效许可")
    choice = options[method]
    rid = store.next_id("REL")
    record = {
        "id": rid, "work_order": order["id"], "customer": order["customer"],
        "batch": row["batch"], "line": row["line"], "pressure": row["pressure"],
        "decided_at": at.isoformat(), "status": REL_PENDING,
        "method_kind": method, "basis": choice,
        "rejected_reason": None,
    }
    store.releases[rid] = record
    return rid


def _rejected(store, order, row, at, reason):
    rid = store.next_id("REL")
    record = {
        "id": rid, "work_order": order["id"], "customer": order["customer"],
        "batch": row["batch"], "line": row["line"], "pressure": row["pressure"],
        "decided_at": at.isoformat(), "status": REL_REJECTED,
        "method_kind": None, "basis": None, "rejected_reason": reason,
    }
    store.releases[rid] = record
    return rid


# ---------------------------------------------------------------- 停用与回执对账

def register_change(store, rec):
    """登记更正或撤回通知，并立即停用受影响且尚未确认开工的放行。"""
    cid = rec.get("id")
    if not cid:
        raise ValidationError("变更通知缺少 id")
    if cid in store.changes:
        raise ConflictError(f"变更通知 {cid} 已存在")
    kind = rec.get("kind")
    if kind not in ("correct_report", "withdraw_signature", "withdraw_report"):
        raise ValidationError(
            "变更 kind 仅支持 correct_report / withdraw_signature / withdraw_report")
    effective = parse_time(rec.get("effective"))
    reference = rec.get("reference")
    if kind == "correct_report":
        target = store.reports.get(reference)
        if target is None:
            raise ValidationError(f"报告 {reference} 不存在")
        if target.get("supersedes") is None:
            raise ValidationError(f"报告 {reference} 不是更正版")
    elif kind == "withdraw_report":
        if reference not in store.reports:
            raise ValidationError(f"报告 {reference} 不存在")
    else:
        if reference not in store.signatures:
            raise ValidationError(f"许可 {reference} 不存在")
    change = {"id": cid, "kind": kind, "reference": reference,
              "effective": effective.isoformat()}
    store.changes[cid] = change

    affected = _affected_pending(store, kind, reference)
    notices = []
    for rel in affected:
        stop_id = store.next_id("ST")
        notice = {"id": stop_id, "change": cid, "kind": kind,
                  "release": rel["id"], "batch": rel["batch"],
                  "effective": effective.isoformat()}
        store.stops[stop_id] = notice
        rel["status"] = REL_AWAITING
        notices.append(notice)

    # 受影响的认可申请标记为需要重新判断。
    if kind == "correct_report":
        touched = [reference, store.reports[reference]["supersedes"]]
    elif kind == "withdraw_report":
        touched = [reference]
    else:
        touched = []
    for recognition_id in _recognitions_touching(store, touched):
        store.recognitions[recognition_id]["stale"] = True
    return {"change": change, "stop_notices": notices}


def _affected_pending(store, kind, reference):
    affected = []
    # 更正链上的所有报告版本都与本次停用相关。
    chain = set()
    if kind == "correct_report":
        node = reference
        while node is not None:
            chain.add(node)
            node = store.reports[node].get("supersedes")
    elif kind == "withdraw_report":
        chain.add(reference)
    for rel in store.releases.values():
        if rel["status"] != REL_PENDING or not rel["basis"]:
            continue
        if kind == "withdraw_signature":
            if rel["basis"]["signature"] == reference:
                affected.append(rel)
        else:
            method_id = store.reports[reference]["method"]
            if _method_kind(store, method_id) != rel["method_kind"]:
                continue
            if chain & set(rel["basis"]["reports"]):
                affected.append(rel)
    return affected


def _latest_receipts_by_batch(visible):
    """同一装配批可能有多条回执，取业务时间、到达时间都最新的一条。"""
    receipt_by_batch = {}
    for receipt in visible:
        old = receipt_by_batch.get(receipt["batch"])
        if old is None or (parse_time(receipt["happened"]),
                           parse_time(receipt["arrived"])) > \
                (parse_time(old["happened"]), parse_time(old["arrived"])):
            receipt_by_batch[receipt["batch"]] = receipt
    return receipt_by_batch


def uncertain_batches(store, at):
    """只读查询：按 at 可查见的回执，列出仍无法对账的停用批与受影响后续批。"""
    at = parse_time(at) if isinstance(at, str) else at
    visible = [r for r in store.receipts.values()
               if parse_time(r["arrived"]) <= at]
    receipt_by_batch = _latest_receipts_by_batch(visible)
    uncertain = []
    for rel in store.releases.values():
        if rel["status"] != REL_AWAITING:
            continue
        if rel["batch"] not in receipt_by_batch:
            uncertain.append({"release": rel["id"], "batch": rel["batch"],
                              "reason": "回执尚未到齐，无法确认开工时间"})
    return {"uncertain": uncertain,
            "impacted_followups": _followup_batches(store, uncertain)}


def reconcile(store, at):
    """按 at 时点可查见的回执对账停用批次，并登记补验范围。"""
    at = parse_time(at) if isinstance(at, str) else at
    visible = [r for r in store.receipts.values()
               if parse_time(r["arrived"]) <= at]
    receipt_by_batch = _latest_receipts_by_batch(visible)

    uncertain, reconciled = [], []
    for rel in store.releases.values():
        if rel["status"] != REL_AWAITING:
            continue
        stop = max((n for n in store.stops.values() if n["release"] == rel["id"]),
                   key=lambda n: parse_time(n["effective"]))
        receipt = receipt_by_batch.get(rel["batch"])
        if receipt is None:
            uncertain.append({"release": rel["id"], "batch": rel["batch"],
                              "reason": "回执尚未到齐，无法确认开工时间"})
            continue
        effective = parse_time(stop["effective"])
        happened = parse_time(receipt["happened"])
        if receipt["phase"] == "started" and happened < effective:
            rel["status"] = REL_PROTECTED
            scope = evaluate_pairs(store, rel["customer"], effective)
            recheck_id = store.next_id("RC")
            recheck = {
                "id": recheck_id, "release": rel["id"], "batch": rel["batch"],
                "customer": rel["customer"],
                "opened_at": at.isoformat(),
                "retained_report_basis": rel["basis"],
                "scope": {"pair_count": scope["pair_count"],
                          "min_pairs": scope["min_pairs"],
                          "gaps": scope["gaps"]},
                "closed_at": None,
            }
            store.rechecks[recheck_id] = recheck
            reconciled.append({"release": rel["id"], "batch": rel["batch"],
                               "outcome": REL_PROTECTED, "receipt": receipt["id"],
                               "recheck": recheck_id})
        elif receipt["phase"] == "started":
            rel["status"] = REL_IRREGULAR
            reconciled.append({"release": rel["id"], "batch": rel["batch"],
                               "outcome": REL_IRREGULAR, "receipt": receipt["id"],
                               "detail": "开工不早于停用时间，停用成立"})
        else:
            rel["status"] = REL_STOPPED
            reconciled.append({"release": rel["id"], "batch": rel["batch"],
                               "outcome": REL_STOPPED, "receipt": receipt["id"]})

    return {"at": at.isoformat(), "uncertain": uncertain,
            "reconciled": reconciled,
            "impacted_followups": _followup_batches(store, uncertain)}


def _followup_batches(store, uncertain):
    """受影响后续批：不确定批之后、自身尚未进入对账结论的同工单装配批。

    已经在 uncertain 中直接列出的批不重复计入后续批；已得出停用/保护等
    结论的批也不再列为受影响。
    """
    impacted = []
    uncertain_batches = {u["batch"] for u in uncertain}
    awaiting = {rel["batch"] for rel in store.releases.values()
                if rel["status"] == REL_AWAITING}
    for order in store.work_orders.values():
        names = [row["batch"] for row in order["lines"]]
        for idx, batch in enumerate(names):
            if batch in uncertain_batches:
                later = [b for b in names[idx + 1:]
                         if b in awaiting and b not in uncertain_batches]
                if later:
                    impacted.append({"work_order": order["id"],
                                     "uncertain_batch": batch,
                                     "followup_batches": later})
    return impacted


def close_recheck(store, recheck_id, at):
    recheck = store.rechecks.get(recheck_id)
    if recheck is None:
        raise ValidationError(f"补验记录 {recheck_id} 不存在")
    if recheck["closed_at"] is not None:
        raise ConflictError("补验已经关闭")
    recheck["closed_at"] = parse_time(at).isoformat()
    return recheck


# ---------------------------------------------------------------- 客户视图

def customer_view(store, customer_id, work_order_id, at):
    """客户按自己的工单编号查询，只能看到本客户的数据。"""
    at = parse_time(at) if isinstance(at, str) else at
    order = store.work_orders.get(work_order_id)
    # 查不到或属于别的客户都返回不存在，避免存在性外泄。
    if order is None or order["customer"] != customer_id:
        raise ValidationError(f"客户 {customer_id} 查不到工单 {work_order_id}")
    releases = []
    for rel in store.releases.values():
        if rel["work_order"] != work_order_id:
            continue
        view = {k: rel[k] for k in ("id", "batch", "line", "pressure",
                                    "status", "method_kind", "decided_at",
                                    "rejected_reason", "basis")}
        view["stops"] = [n for n in store.stops.values() if n["release"] == rel["id"]]
        view["receipts"] = [r for r in store.receipts.values()
                            if r["batch"] == rel["batch"]
                            and parse_time(r["arrived"]) <= at]
        releases.append(view)
    rechecks = [dict(r) for r in store.rechecks.values()
                if r["customer"] == customer_id
                and any(rel["work_order"] == work_order_id
                        for rel in store.releases.values()
                        if rel["id"] == r["release"])]
    sig_views = []
    for sig in store.signatures.values():
        if sig["customer"] != customer_id:
            continue
        sig_views.append({"id": sig["id"], "plant": sig["plant"],
                          "low": sig["low"], "high": sig["high"],
                          "actual": sig["actual"], "expires": sig["expires"],
                          "reports": sig["reports"],
                          "state": signature_state(store, sig["id"], at)})
    uncertain = [u for u in uncertain_batches(store, at)["uncertain"]
                 if any(rel["work_order"] == work_order_id
                        for rel in store.releases.values()
                        if rel["id"] == u["release"])]
    return {
        "customer": customer_id, "work_order": work_order_id, "at": at.isoformat(),
        "recognitions": [{"id": r["id"], "grade": r["grade"],
                          "supported": r["supported"], "stale": r["stale"],
                          "evidence": r["evidence"]}
                         for r in store.recognitions.values()
                         if r["customer"] == customer_id],
        "signatures": sig_views,
        "releases": releases,
        "rechecks": rechecks,
        "uncertain_batches": uncertain,
    }


# ---------------------------------------------------------------- 装种子数据

def load_fixture(store, data, include_events=False):
    """按交换资料格式装入本机联调数据；报告默认作为签发版。

    变更通知与产线回执属于运行期事件，默认不装，以便按业务时间线显式重放；
    需要一次性回放完整资料时传 include_events=True。
    """
    for rec in data.get("methods", []):
        add_method(store, rec)
    for rec in data.get("samples", []):
        add_sample(store, rec)
    for rec in data.get("customers", []):
        add_customer(store, rec)
    for rec in data.get("reports", []):
        add_report(store, rec)
    for rec in data.get("requests", []):
        add_work_order(store, {"id": rec["id"], "customer": rec["customer"],
                               "lines": rec["lines"]})
    for rec in data.get("signatures", []):
        create_signature(store, rec)
    if include_events:
        for rec in data.get("changes", []):
            register_change(store, rec)
        for rec in data.get("receipts", []):
            add_receipt(store, rec)
    return store
