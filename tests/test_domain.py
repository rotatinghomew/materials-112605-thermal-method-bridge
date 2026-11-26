"""导热垫互认与放行的领域规则测试。"""
from copy import deepcopy
import json
from pathlib import Path
import unittest

import domain
from domain import (
    Store, DomainError, ValidationError, ConflictError, load_fixture,
    STAGE_RAW, STAGE_RETEST, STAGE_ISSUED,
    REL_REJECTED, REL_PENDING, REL_AWAITING, REL_PROTECTED,
    REL_STOPPED, REL_IRREGULAR,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures" / "exchange.json"


def seed(include_events=False):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    store = Store()
    load_fixture(store, data, include_events=include_events)
    return store, data


class PairingTests(unittest.TestCase):
    def setUp(self):
        self.store, self.data = seed()

    def test_pairing_requires_same_sample_and_method_pair(self):
        ev = domain.evaluate_pairs(self.store, "OEM-A",
                                   "2027-01-18T10:30:00+08:00")
        samples = {p["sample"] for p in ev["pairs"]}
        # 只有 SP-11、SP-12 压力落在 A 的区间且窗口、差值达标。
        self.assertEqual(samples, {"SP-11", "SP-12"})
        for pair in ev["pairs"]:
            methods = {self.store.reports[r]["method"] for r in pair["reports"]}
            self.assertEqual(len(methods), 2)
            samples = {self.store.reports[r]["sample"] for r in pair["reports"]}
            self.assertEqual(len(samples), 1)

    def test_same_grade_different_sample_cannot_be_joined(self):
        # SP-13 与 SP-14 同料号同批次/不同批次，但不允许互相拼凑，各自单列缺项。
        ev = domain.evaluate_pairs(self.store, "OEM-B",
                                   "2027-01-18T10:30:00+08:00")
        gap_samples = {g["sample"] for g in ev["gaps"]}
        self.assertIn("SP-13", gap_samples)
        # 没有任何一对的两份报告来自不同样件。
        for pair in ev["pairs"]:
            sample_ids = {self.store.reports[r]["sample"] for r in pair["reports"]}
            self.assertEqual(len(sample_ids), 1)

    def test_pressure_mismatch_cannot_pair(self):
        domain.add_sample(self.store,
                          {"id": "SP-15", "grade": "TK-9", "batch": "LOT-9"})
        domain.add_report(self.store, {
            "id": "R15-O", "sample": "SP-15", "method": "M0", "pressure": 130,
            "value": 3.2, "metric": "导热系数",
            "measured": "2027-01-18T08:00:00+08:00", "supersedes": None})
        domain.add_report(self.store, {
            "id": "R15-N", "sample": "SP-15", "method": "M1", "pressure": 132,
            "value": 3200, "metric": "导热系数",
            "measured": "2027-01-18T08:40:00+08:00", "supersedes": None})
        ev = domain.evaluate_pairs(self.store, "OEM-A",
                                   "2027-01-18T10:30:00+08:00")
        gap = next(g for g in ev["gaps"] if g["sample"] == "SP-15")
        self.assertEqual(gap["reason"], domain.GAP_PRESSURE_MISMATCH)

    def test_customer_ranges_are_not_shared(self):
        ev_a = domain.evaluate_pairs(self.store, "OEM-A",
                                     "2027-01-18T10:30:00+08:00")
        ev_b = domain.evaluate_pairs(self.store, "OEM-B",
                                     "2027-01-18T10:30:00+08:00")
        # SP-14 压力 120：A 区间 125~145 不接受，B 区间 115~160 接受。
        self.assertTrue(any(g["sample"] == "SP-14"
                            and g["reason"] == domain.GAP_PRESSURE_RANGE
                            for g in ev_a["gaps"]))
        self.assertIn("SP-14", {p["sample"] for p in ev_b["pairs"]})

    def test_unit_conversion_and_value_limit(self):
        ev = domain.evaluate_pairs(self.store, "OEM-A",
                                   "2027-01-18T10:30:00+08:00")
        pair = next(p for p in ev["pairs"] if p["sample"] == "SP-11")
        # 3.2 W/(m·K) 与 3230 mW/(m·K) 换算后差值 0.03，限值 0.06。
        self.assertAlmostEqual(pair["converted"]["difference"], 0.03, places=6)
        self.assertLessEqual(pair["converted"]["difference"],
                             self.store.customers["OEM-A"]["limit"])

    def test_window_gap_uses_customer_minutes(self):
        # SP-13 两报告相隔 150 分钟：A、B 的窗口都不满足。
        ev_b = domain.evaluate_pairs(self.store, "OEM-B",
                                     "2027-01-18T10:30:00+08:00")
        gap = next(g for g in ev_b["gaps"] if g["sample"] == "SP-13")
        self.assertEqual(gap["reason"], domain.GAP_WINDOW)

    def test_min_pairs_flag(self):
        ev = domain.evaluate_pairs(self.store, "OEM-A",
                                   "2027-01-18T10:30:00+08:00")
        self.assertTrue(ev["meets_min"])
        # 构造一个只允许一对的客户，验证最低配对数门槛。
        domain.add_customer(self.store, {
            "id": "OEM-C", "plants": ["L1"], "low": 125, "high": 145,
            "min_pairs": 3, "limit": 0.06, "max_gap_min": 60,
            "partial": True, "original": True})
        ev_c = domain.evaluate_pairs(self.store, "OEM-C",
                                     "2027-01-18T10:30:00+08:00")
        self.assertFalse(ev_c["meets_min"])
        self.assertEqual(ev_c["pair_count"], 2)

    def test_raw_and_retest_reports_are_not_evidence(self):
        # 用原始结果顶替一份签发：不进入配对。
        rec = deepcopy(self.data["reports"][1])
        rec["id"] = "R11-N-RAW"
        rec["supersedes"] = None
        domain.add_report(self.store, rec, stage=STAGE_RAW)
        # 原始结果不影响配对数量。
        ev = domain.evaluate_pairs(self.store, "OEM-A",
                                   "2027-01-18T10:30:00+08:00")
        self.assertEqual(ev["pair_count"], 2)
        self.assertNotIn("R11-N-RAW",
                         [r for p in ev["pairs"] for r in p["reports"]])

    def test_correction_only_visible_after_notice(self):
        before = domain.issued_heads(
            self.store, domain.parse_time("2027-01-18T10:59:00+08:00"))
        self.assertIn("R12-N", before)
        self.assertNotIn("R12-C", before)
        domain.register_change(self.store, self.data["changes"][0])
        after = domain.issued_heads(
            self.store, domain.parse_time("2027-01-18T11:01:00+08:00"))
        self.assertNotIn("R12-N", after)
        self.assertIn("R12-C", after)

    def test_correction_rejudges_pairs_and_recognitions(self):
        rec = domain.create_recognition(self.store, {
            "id": "RG-1", "customer": "OEM-A", "grade": "TK-9",
            "at": "2027-01-18T10:30:00+08:00"})
        self.assertTrue(rec["supported"])
        self.assertIn("R12-N", rec["evidence"])
        domain.register_change(self.store, self.data["changes"][0])
        result = domain.rejudge(self.store, "OEM-A",
                                "2027-01-18T11:05:00+08:00")
        self.assertFalse(result["evaluation"]["meets_min"])
        impacted = {i["recognition"] for i in result["impacted_recognitions"]}
        self.assertIn("RG-1", impacted)
        self.assertTrue(self.store.recognitions["RG-1"]["stale"])


class SignatureTests(unittest.TestCase):
    def setUp(self):
        self.store, self.data = seed()

    def test_signature_lifecycle(self):
        s = domain.signature_state(self.store, "A-V1",
                                   "2027-01-18T10:00:00+08:00")
        self.assertEqual(s["state"], "active")
        # 过期不会自动复活。
        s = domain.signature_state(self.store, "A-V1",
                                   "2027-01-18T16:00:00+08:00")
        self.assertEqual(s["state"], "expired")
        s = domain.signature_state(self.store, "A-V1",
                                   "2027-01-20T09:00:00+08:00")
        self.assertEqual(s["state"], "expired")

    def test_withdrawn_signature(self):
        domain.register_change(self.store, self.data["changes"][1])
        s = domain.signature_state(self.store, "B-V1",
                                   "2027-01-18T11:30:00+08:00")
        self.assertEqual(s["state"], "withdrawn")

    def test_correction_makes_new_method_stale_until_confirmed(self):
        domain.register_change(self.store, self.data["changes"][0])
        s = domain.signature_state(self.store, "A-V1",
                                   "2027-01-18T11:05:00+08:00")
        self.assertEqual(s["state"], "stale")
        self.assertEqual(s["superseded_reports"], ["R12-N"])

    def test_confirmation_blocked_when_correction_fails_terms(self):
        domain.register_change(self.store, self.data["changes"][0])
        with self.assertRaises(ConflictError):
            domain.request_confirmation(self.store, {
                "id": "CF-1", "signature": "A-V1", "report": "R12-C",
                "at": "2027-01-18T11:05:00+08:00"})

    def test_confirmation_allowed_when_correction_still_meets_terms(self):
        # 构造一份仍满足 A 限值的更正版（差值 0.05 <= 0.06）。
        domain.add_report(self.store, {
            "id": "R11-C", "sample": "SP-11", "method": "M1",
            "pressure": 130, "value": 3250, "metric": "导热系数",
            "measured": "2027-01-18T08:40:00+08:00", "supersedes": "R11-N"})
        domain.register_change(self.store, {
            "id": "C-9", "kind": "correct_report", "reference": "R11-C",
            "effective": "2027-01-18T11:00:00+08:00"})
        conf = domain.request_confirmation(self.store, {
            "id": "CF-1", "signature": "A-V1", "report": "R11-C",
            "at": "2027-01-18T11:05:00+08:00"})
        self.assertFalse(conf["confirmed"])
        domain.decide_confirmation(self.store, "CF-1", True,
                                   "2027-01-18T11:40:00+08:00")
        s = domain.signature_state(self.store, "A-V1",
                                   "2027-01-18T11:45:00+08:00")
        self.assertEqual(s["state"], "confirmed")
        self.assertIn("R11-C", s["confirmed_reports"])

    def test_signature_cannot_pin_non_issued_report(self):
        rec = deepcopy(self.data["reports"][0])
        rec["id"] = "R11-O-RE"
        rec["supersedes"] = None
        domain.add_report(self.store, rec, stage=STAGE_RETEST)
        with self.assertRaises(ValidationError):
            domain.create_signature(self.store, {
                "id": "S-BAD", "customer": "OEM-A", "reports": ["R11-O-RE"],
                "plant": ["L1"], "low": 125, "high": 145,
                "actual": "2027-01-18T09:00:00+08:00",
                "expires": "2027-01-18T15:00:00+08:00"})

    def test_evidence_version_is_pinned(self):
        sig = self.store.signatures["A-V1"]
        self.assertEqual(set(sig["reports"]),
                         {"R11-O", "R11-N", "R12-O", "R12-N"})
        domain.register_change(self.store, self.data["changes"][0])
        # 许可里的证据版本不被自动改写。
        self.assertIn("R12-N", self.store.signatures["A-V1"]["reports"])
        self.assertNotIn("R12-C", self.store.signatures["A-V1"]["reports"])


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.store, self.data = seed()

    def test_release_uses_new_method_when_evidence_valid(self):
        result = domain.create_release(self.store, "WO-10",
                                       "2027-01-18T10:45:00+08:00")
        for rel in result["releases"]:
            self.assertEqual(rel["status"], REL_PENDING)
            self.assertEqual(rel["method_kind"], "new")
            self.assertEqual(rel["basis"]["signature"], "A-V1")

    def test_partial_vs_whole_order_policy(self):
        # B 允许部分放行：两批独立判定。
        result = domain.create_release(self.store, "WO-11",
                                       "2027-01-18T10:45:00+08:00")
        self.assertTrue(all(r["status"] == REL_PENDING for r in result["releases"]))
        # A 要求整单同法：让其中一批失去新方法许可后，整单一起回退原方法。
        domain.register_change(self.store, self.data["changes"][0])
        domain.add_work_order(self.store, {
            "id": "WO-30", "customer": "OEM-A",
            "lines": [["B-10", "L1", 138], ["B-11", "L2", 136]]})
        result = domain.create_release(self.store, "WO-30",
                                       "2027-01-18T11:05:00+08:00")
        methods = {r["method_kind"] for r in result["releases"]}
        self.assertEqual(methods, {"original"})

    def test_whole_order_rejects_when_any_batch_uncovered(self):
        # 整单同法客户：一批落在许可厂线之外，整单各批都拒绝。
        domain.add_work_order(self.store, {
            "id": "WO-70", "customer": "OEM-A",
            "lines": [["B-50", "L1", 138], ["B-51", "L9", 136]]})
        result = domain.create_release(self.store, "WO-70",
                                       "2027-01-18T10:45:00+08:00")
        self.assertTrue(all(r["status"] == REL_REJECTED
                            for r in result["releases"]))
        self.assertTrue(any("有效许可" in r["rejected_reason"]
                            for r in result["releases"]))

    def test_whole_order_rejects_when_no_common_method(self):
        # B 不接受原方法；撤回许可后整单各批都拒绝。
        domain.register_change(self.store, self.data["changes"][1])
        domain.add_work_order(self.store, {
            "id": "WO-31", "customer": "OEM-B",
            "lines": [["B-12", "L2", 120], ["B-13", "L3", 150]]})
        result = domain.create_release(self.store, "WO-31",
                                       "2027-01-18T11:30:00+08:00")
        for rel in result["releases"]:
            self.assertEqual(rel["status"], REL_REJECTED)
            self.assertTrue(rel["rejected_reason"])

    def test_rejection_is_frozen_and_not_healed_by_later_signature(self):
        domain.register_change(self.store, self.data["changes"][1])
        domain.add_work_order(self.store, {
            "id": "WO-32", "customer": "OEM-B",
            "lines": [["B-14", "L2", 120]]})
        first = domain.create_release(self.store, "WO-32",
                                      "2027-01-18T11:30:00+08:00")
        rejected_id = first["releases"][0]["id"]
        self.assertEqual(first["releases"][0]["status"], REL_REJECTED)
        # 后来补签一份新许可：旧的拒绝记录保持拒绝，不能改写成成功。
        domain.create_signature(self.store, {
            "id": "B-V2", "customer": "OEM-B",
            "reports": ["R11-O", "R11-N", "R14-O", "R14-N"],
            "plant": ["L2", "L3"], "low": 115, "high": 160,
            "actual": "2027-01-18T13:00:00+08:00",
            "expires": "2027-01-18T18:00:00+08:00"})
        self.assertEqual(self.store.releases[rejected_id]["status"], REL_REJECTED)
        # 被拒批允许重新申请，新申请独立判定成功。
        second = domain.create_release(self.store, "WO-32",
                                       "2027-01-18T13:10:00+08:00")
        self.assertEqual(second["releases"][0]["status"], REL_PENDING)

    def test_one_batch_holds_only_one_valid_release(self):
        domain.create_release(self.store, "WO-10",
                              "2027-01-18T10:45:00+08:00")
        with self.assertRaises(ConflictError):
            domain.create_release(self.store, "WO-10",
                                  "2027-01-18T10:50:00+08:00")

    def test_expired_permit_cannot_release(self):
        domain.add_work_order(self.store, {
            "id": "WO-33", "customer": "OEM-A",
            "lines": [["B-15", "L1", 138]]})
        result = domain.create_release(self.store, "WO-33",
                                       "2027-01-18T15:30:00+08:00")
        self.assertEqual(result["releases"][0]["status"], REL_REJECTED)

    def test_original_method_continues_after_unconfirmed_correction(self):
        domain.create_release(self.store, "WO-10",
                              "2027-01-18T10:45:00+08:00")
        domain.register_change(self.store, self.data["changes"][0])
        domain.add_work_order(self.store, {
            "id": "WO-34", "customer": "OEM-A",
            "lines": [["B-16", "L1", 138]]})
        result = domain.create_release(self.store, "WO-34",
                                       "2027-01-18T11:05:00+08:00")
        rel = result["releases"][0]
        self.assertEqual(rel["status"], REL_PENDING)
        self.assertEqual(rel["method_kind"], "original")
        self.assertEqual(rel["basis"]["signature"], "A-V1")


class StopAndReceiptTests(unittest.TestCase):
    def setUp(self):
        self.store, self.data = seed()
        domain.create_release(self.store, "WO-10",
                              "2027-01-18T10:45:00+08:00")
        domain.create_release(self.store, "WO-11",
                              "2027-01-18T10:45:00+08:00")

    def test_correction_stops_only_affected_method_releases(self):
        out = domain.register_change(self.store, self.data["changes"][0])
        stopped_batches = {n["batch"] for n in out["stop_notices"]}
        # R12-C 是新探头 M1 的更正：只停用 A 的新方法批，不波及 B 的许可。
        self.assertEqual(stopped_batches, {"B-1", "B-2"})
        for rel in self.store.releases.values():
            if rel["batch"] in {"B-1", "B-2"}:
                self.assertEqual(rel["status"], REL_AWAITING)
            else:
                self.assertEqual(rel["status"], REL_PENDING)

    def test_withdrawal_stops_releases_relying_on_signature(self):
        out = domain.register_change(self.store, self.data["changes"][1])
        self.assertEqual({n["batch"] for n in out["stop_notices"]},
                         {"B-3", "B-4"})

    def test_reconcile_protected_stopped_irregular_and_uncertain(self):
        domain.register_change(self.store, self.data["changes"][0])
        domain.register_change(self.store, self.data["changes"][1])
        # 先只到 LH-02（B-2 no_start 可查）：B-1/B-3/B-4 都不确定。
        domain.add_receipt(self.store, self.data["receipts"][1])
        partial = domain.reconcile(self.store,
                                   "2027-01-18T11:17:00+08:00")
        self.assertEqual({u["batch"] for u in partial["uncertain"]},
                         {"B-1", "B-3", "B-4"})
        reconciled = {r["batch"]: r["outcome"] for r in partial["reconciled"]}
        self.assertEqual(reconciled, {"B-2": REL_STOPPED})
        # 已停用的 B-2 不应再作为 B-1 的受影响后续批出现。
        for item in partial["impacted_followups"]:
            if item["uncertain_batch"] == "B-1":
                self.assertNotIn("B-2", item["followup_batches"])

        # 全部回执到齐。
        domain.add_receipt(self.store, self.data["receipts"][0])
        domain.add_receipt(self.store, self.data["receipts"][2])
        final = domain.reconcile(self.store,
                                 "2027-01-18T11:45:00+08:00")
        outcomes = {r["batch"]: r["outcome"] for r in final["reconciled"]}
        # B-1 开工 10:59 早于停用 11:00：保护；B-3 开工 11:21 晚于撤回 11:20：违规开工。
        self.assertEqual(outcomes["B-1"], REL_PROTECTED)
        self.assertEqual(outcomes["B-3"], REL_IRREGULAR)
        # B-4 永远没有回执：保持不确定。
        self.assertEqual({u["batch"] for u in final["uncertain"]}, {"B-4"})
        statuses = {rel["batch"]: rel["status"] for rel in self.store.releases.values()}
        self.assertEqual(statuses["B-1"], REL_PROTECTED)
        self.assertEqual(statuses["B-2"], REL_STOPPED)
        self.assertEqual(statuses["B-3"], REL_IRREGULAR)
        self.assertEqual(statuses["B-4"], REL_AWAITING)

    def test_protected_batch_keeps_original_report_and_opens_recheck(self):
        domain.register_change(self.store, self.data["changes"][0])
        domain.add_receipt(self.store, self.data["receipts"][0])
        domain.reconcile(self.store, "2027-01-18T11:45:00+08:00")
        rel = next(r for r in self.store.releases.values() if r["batch"] == "B-1")
        recheck = next(rc for rc in self.store.rechecks.values()
                       if rc["batch"] == "B-1")
        # 保留该批原来获准采用的报告（更正前的新方法证据）。
        self.assertEqual(recheck["retained_report_basis"]["reports"],
                         rel["basis"]["reports"])
        self.assertIn("R12-N", recheck["retained_report_basis"]["reports"])
        # 补验范围按该客户认可条件给出缺项。
        gap_codes = {g["reason"] for g in recheck["scope"]["gaps"]}
        self.assertIn(domain.GAP_VALUE, gap_codes)
        closed = domain.close_recheck(self.store, recheck["id"],
                                      "2027-01-19T09:00:00+08:00")
        self.assertIsNotNone(closed["closed_at"])
        with self.assertRaises(ConflictError):
            domain.close_recheck(self.store, recheck["id"],
                                 "2027-01-19T10:00:00+08:00")

    def test_receipt_after_stop_with_no_start_confirms_stop(self):
        domain.register_change(self.store, self.data["changes"][0])
        domain.add_receipt(self.store, self.data["receipts"][1])
        out = domain.reconcile(self.store, "2027-01-18T11:45:00+08:00")
        self.assertEqual(
            next(r for r in out["reconciled"] if r["batch"] == "B-2")["outcome"],
            REL_STOPPED)

    def test_receipt_replay_same_id_overwrites(self):
        first = dict(self.data["receipts"][1])
        domain.add_receipt(self.store, first)
        replay = dict(first, phase="started",
                      happened="2027-01-18T10:58:00+08:00")
        domain.add_receipt(self.store, replay)
        self.assertEqual(self.store.receipts[first["id"]]["phase"], "started")

    def test_withdrawn_report_rejudges_and_stops_affected_releases(self):
        domain.create_recognition(self.store, {
            "id": "RG-W", "customer": "OEM-A", "grade": "TK-9",
            "at": "2027-01-18T10:30:00+08:00"})
        out = domain.register_change(self.store, {
            "id": "C-W", "kind": "withdraw_report", "reference": "R12-N",
            "effective": "2027-01-18T11:00:00+08:00"})
        # R12-N 是新方法报告：只停用 A 的新方法批，不波及 B 的许可。
        self.assertEqual({n["batch"] for n in out["stop_notices"]},
                         {"B-1", "B-2"})
        heads = domain.issued_heads(
            self.store, domain.parse_time("2027-01-18T11:05:00+08:00"))
        self.assertNotIn("R12-N", heads)
        ev = domain.evaluate_pairs(self.store, "OEM-A",
                                   "2027-01-18T11:05:00+08:00")
        self.assertFalse(ev["meets_min"])
        state = domain.signature_state(self.store, "A-V1",
                                       "2027-01-18T11:05:00+08:00")
        self.assertEqual(state["state"], "stale")
        self.assertIn("R12-N", state["superseded_reports"])
        self.assertTrue(self.store.recognitions["RG-W"]["stale"])
        # 撤销生效之前的历史判断不被追溯改写。
        heads_before = domain.issued_heads(
            self.store, domain.parse_time("2027-01-18T10:59:00+08:00"))
        self.assertIn("R12-N", heads_before)

    def test_business_time_not_later_than_arrival(self):
        bad = dict(self.data["receipts"][0],
                   happened="2027-01-18T12:00:00+08:00",
                   arrived="2027-01-18T11:00:00+08:00")
        with self.assertRaises(ValidationError):
            domain.add_receipt(self.store, bad)


class CustomerViewTests(unittest.TestCase):
    def setUp(self):
        self.store, self.data = seed()
        domain.create_release(self.store, "WO-10",
                              "2027-01-18T10:45:00+08:00")
        domain.create_release(self.store, "WO-11",
                              "2027-01-18T10:45:00+08:00")
        domain.register_change(self.store, self.data["changes"][0])
        domain.register_change(self.store, self.data["changes"][1])
        for rec in self.data["receipts"]:
            domain.add_receipt(self.store, rec)
        domain.reconcile(self.store, "2027-01-18T11:45:00+08:00")

    def test_customer_sees_only_own_data(self):
        view_a = domain.customer_view(
            self.store, "OEM-A", "WO-10", "2027-01-18T11:45:00+08:00")
        self.assertEqual({r["batch"] for r in view_a["releases"]},
                         {"B-1", "B-2"})
        self.assertEqual({s["id"] for s in view_a["signatures"]}, {"A-V1"})
        self.assertTrue(all(rc["customer"] == "OEM-A"
                            for rc in view_a["rechecks"]))
        view_b = domain.customer_view(
            self.store, "OEM-B", "WO-11", "2027-01-18T11:45:00+08:00")
        self.assertEqual({r["batch"] for r in view_b["releases"]},
                         {"B-3", "B-4"})
        self.assertEqual({s["id"] for s in view_b["signatures"]}, {"B-V1"})

    def test_cross_customer_query_is_rejected(self):
        with self.assertRaises(ValidationError):
            domain.customer_view(
                self.store, "OEM-B", "WO-10", "2027-01-18T11:45:00+08:00")
        with self.assertRaises(ValidationError):
            domain.customer_view(
                self.store, "OEM-A", "WO-99", "2027-01-18T11:45:00+08:00")

    def test_uncertain_batch_visible_to_owner(self):
        view_b = domain.customer_view(
            self.store, "OEM-B", "WO-11", "2027-01-18T11:45:00+08:00")
        self.assertEqual({u["batch"] for u in view_b["uncertain_batches"]},
                         {"B-4"})

    def test_customer_view_is_read_only(self):
        before = {rid: rel["status"] for rid, rel in self.store.releases.items()}
        domain.customer_view(
            self.store, "OEM-B", "WO-11", "2027-01-18T11:45:00+08:00")
        after = {rid: rel["status"] for rid, rel in self.store.releases.items()}
        self.assertEqual(before, after)


class ValidationTests(unittest.TestCase):
    def test_time_requires_offset(self):
        with self.assertRaises(ValidationError):
            domain.parse_time("2027-01-18T10:00:00")

    def test_supersede_requires_same_sample_and_method(self):
        store, data = seed()
        bad = {
            "id": "R-BAD", "sample": "SP-11", "method": "M0",
            "pressure": 130, "value": 3.21, "metric": "导热系数",
            "measured": "2027-01-18T09:00:00+08:00", "supersedes": "R11-N"}
        with self.assertRaises(ValidationError):
            domain.add_report(store, bad)

    def test_duplicate_identities_rejected(self):
        store, data = seed()
        with self.assertRaises(ConflictError):
            domain.add_method(store, data["methods"][0])
        with self.assertRaises(ConflictError):
            domain.create_signature(store, data["signatures"][0])


if __name__ == "__main__":
    unittest.main()
