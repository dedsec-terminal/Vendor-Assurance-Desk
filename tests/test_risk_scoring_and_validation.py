import copy
import csv
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from assessment import assess, build_control_review, export, read_json, render_memo, review_context
from control_review import evaluate_controls, export_population_csv
from risk_scoring import build_matrix_summary, classify_band, load_risk_matrix, record_risk_confirmation, score_finding
from scripts.validate_evidence import validate_case_schema


class RiskScoringAndValidationTests(unittest.TestCase):
    def setUp(self):
        self.case = read_json(ROOT / "case-study/data.json")
        self.oracle = read_json(ROOT / "case-study/expected_checks.json")
        self.matrix = load_risk_matrix(ROOT / "case-study/risk_matrix.json")

    def test_schema_validator_passes_case_and_rejects_missing_expiry(self):
        self.assertEqual(validate_case_schema(self.case), [])
        broken = copy.deepcopy(self.case)
        del broken["evidence"][0]["expiry_date"]
        errors = validate_case_schema(broken)
        self.assertTrue(any("expiry_date" in e for e in errors))

    def test_unconfirmed_risk_stays_proposed_and_boundary_bands_hold(self):
        result = assess(self.case, self.oracle, risk_matrix=self.matrix)
        self.assertEqual(result["metrics"]["rated_findings"], {"actual": 0, "expected": 3})
        for finding in result["findings"]:
            self.assertEqual(finding["rating_status"], "proposed")
            self.assertIn("Unrated - reviewer judgment required", finding["risk_rating"])
        self.assertEqual(classify_band(1, self.matrix), "Low")
        self.assertEqual(classify_band(5, self.matrix), "Medium")
        self.assertEqual(classify_band(10, self.matrix), "High")
        self.assertEqual(classify_band(25, self.matrix), "Critical")

    def test_confirmed_risk_is_hash_bound_and_invalidates_on_evidence_change(self):
        baseline_res = assess(self.case, self.oracle, risk_matrix=self.matrix)
        target = next(f for f in baseline_res["findings"] if f["id"] == "CERT-EXPIRY")
        risk_reviews = record_risk_confirmation(
            target, [], 4, 4, "Risk Reviewer", "Confirmed high risk due to expired certificate.", review_context(self.case)
        )
        confirmed = assess(self.case, self.oracle, risk_matrix=self.matrix, risk_reviews=risk_reviews)
        cert_finding = next(f for f in confirmed["findings"] if f["id"] == "CERT-EXPIRY")
        self.assertEqual(cert_finding["rating_status"], "confirmed")
        self.assertEqual(cert_finding["confirmed_score"], 16)
        self.assertEqual(confirmed["metrics"]["rated_findings"], {"actual": 1, "expected": 3})
        grid = build_matrix_summary(confirmed["findings"], self.matrix)
        self.assertEqual(grid["confirmed_ratings"], 1)

        mutated = copy.deepcopy(self.case)
        mutated["evidence"][0]["expiry_date"] = "2026-10-30"
        reverted = assess(mutated, self.oracle, risk_matrix=self.matrix, risk_reviews=risk_reviews)
        self.assertEqual(next(f for f in reverted["findings"] if f["id"] == "CERT-EXPIRY")["rating_status"], "proposed")

    def test_recommendation_decision_table_distinguishes_gap_missing_and_clean(self):
        gap_res = assess(self.case, self.oracle, risk_matrix=self.matrix)
        self.assertEqual(gap_res["recommendation"]["status"], "Hold onboarding")
        self.assertIn("E01", gap_res["recommendation"]["blocking_evidence_ids"])

        missing_case = copy.deepcopy(self.case)
        for e in missing_case["evidence"]:
            if e["evidence_id"] == "E01":
                e["expiry_date"] = "2027-10-31"
        missing_case["evidence"] = [e for e in missing_case["evidence"] if e["evidence_id"] not in ("E03", "E03-v2")]
        missing_res = assess(missing_case, risk_matrix=self.matrix)
        self.assertEqual(missing_res["recommendation"]["status"], "Request required evidence")
        self.assertEqual(missing_res["recommendation"]["human_approval"], "Pending")

        clean_case = copy.deepcopy(self.case)
        for e in clean_case["evidence"]:
            if e["evidence_id"] == "E01":
                e["expiry_date"] = "2027-10-31"
            elif e["evidence_id"] == "E02":
                e["system_scope"] = ["Payroll processing"]
                e["excluded_services"] = []
            elif e["evidence_id"] == "E03":
                e["mfa_enabled"] = True
        clean_res = assess(clean_case, risk_matrix=self.matrix)
        self.assertEqual(clean_res["recommendation"]["status"], "Ready for onboarding decision")
        self.assertEqual(clean_res["recommendation"]["human_approval"], "Pending")

    def test_itgc_retest_cannot_pass_when_failing_record_is_dropped(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        target = Path(temp.name) / "case"
        shutil.copytree(ROOT / "case-study", target / "case-study")
        change_retest = target / "case-study/itgc/ITGC-CHANGE/retest/change_population.csv"
        with change_retest.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
            fields = rows[0].keys()
        rows[0]["record_id"] = "CHG-999"
        rows[0]["approval_date"] = "2026-11-01"
        rows[0]["deployment_date"] = "2026-11-05"
        with change_retest.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        res = evaluate_controls(target)
        chg = next(c for c in res["controls"] if c["id"] == "ITGC-CHANGE")
        self.assertEqual(chg["status"], "incomplete_retest")
        self.assertEqual(chg["missing_baseline_record_ids"], ["CHG-201"])
        pop_csv = Path(temp.name) / "control_population.csv"
        export_population_csv(res, pop_csv)
        with pop_csv.open(newline="", encoding="utf-8") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), res["metrics"]["baseline_population_rows"])

    def test_itgc_retest_cannot_pass_when_failing_record_is_reclassified_to_test(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        target = Path(temp.name) / "case"
        shutil.copytree(ROOT / "case-study", target / "case-study")
        shutil.copy2(ROOT / "control_review.py", target / "control_review.py")
        change_retest = target / "case-study/itgc/ITGC-CHANGE/retest/change_population.csv"
        with change_retest.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
            fields = rows[0].keys()
        for r in rows:
            if r["record_id"] == "CHG-201":
                r["environment"] = "test"
        with change_retest.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        res = evaluate_controls(target)
        chg = next(c for c in res["controls"] if c["id"] == "ITGC-CHANGE")
        self.assertEqual(chg["status"], "incomplete_retest")
        self.assertEqual(chg["missing_baseline_record_ids"], ["CHG-201"])

    def test_build_control_review_propagates_incomplete_retest_status(self):
        import assessment as assessment_mod
        original_eval = __import__("control_review").evaluate_controls
        try:
            def fake_eval(_root):
                res = original_eval(ROOT)
                for ctrl in res["controls"]:
                    if ctrl["id"] == "ITGC-CHANGE":
                        ctrl["status"] = "incomplete_retest"
                        ctrl["retest_count"] = 0
                        ctrl["missing_baseline_record_ids"] = ["CHG-201"]
                return res
            import control_review as cr_mod
            cr_mod.evaluate_controls = fake_eval
            cr_res = assessment_mod.build_control_review()
        finally:
            cr_mod.evaluate_controls = original_eval
        chg_cov = next(c for c in cr_res["coverage"] if c["control_id"] == "TPRM-CHG-01")
        self.assertEqual(chg_cov["status"], "Incomplete retest")

    def test_render_memo_reflects_clean_missing_and_confirmed_states(self):
        # Confirmed rating state
        res = assess(self.case, self.oracle, risk_matrix=self.matrix)
        target = next(f for f in res["findings"] if f["id"] == "CERT-EXPIRY")
        reviews = record_risk_confirmation(
            target, [], 4, 4, "Risk Reviewer", "Confirmed high risk due to expired certificate.", review_context(self.case)
        )
        confirmed_res = assess(self.case, self.oracle, risk_matrix=self.matrix, risk_reviews=reviews)
        memo_confirmed = render_memo(confirmed_res)
        self.assertIn("1/3 business risk rating(s) confirmed", memo_confirmed)
        self.assertNotIn("remain unrated pending", memo_confirmed)

        # Clean state
        clean_case = copy.deepcopy(self.case)
        for e in clean_case["evidence"]:
            if e["evidence_id"] == "E01":
                e["expiry_date"] = "2027-10-31"
            elif e["evidence_id"] == "E02":
                e["system_scope"] = ["Payroll processing"]
                e["excluded_services"] = []
            elif e["evidence_id"] == "E03":
                e["mfa_enabled"] = True
        clean_res = assess(clean_case, risk_matrix=self.matrix)
        memo_clean = render_memo(clean_res)
        self.assertIn("## Recommendation: Ready for onboarding decision", memo_clean)
        self.assertNotIn("Current supplier assurance is not established", memo_clean)

    def test_schema_and_risk_guards_reject_missing_context_bool_and_unknown_baseline(self):
        broken_ctx = copy.deepcopy(self.case)
        del broken_ctx["assessment_scope"]["business_context"]
        errs = validate_case_schema(broken_ctx)
        self.assertTrue(any("business_context" in e for e in errs))

        with self.assertRaises(ValueError):
            classify_band(True, self.matrix)

        sample = {"id": "CERT-EXPIRY", "retest_evidence_sha256": "abc"}
        scored = score_finding(sample, "unknown", "pass", "ctx", self.matrix)
        self.assertEqual(scored["proposed_residual_score"], scored["inherent_score"])

        bad_entity = copy.deepcopy(self.case)
        bad_entity["evidence"][0]["entity"] = 12345
        self.assertTrue(validate_case_schema(bad_entity))
        null_ev = copy.deepcopy(self.case)
        null_ev["evidence"][0] = None
        self.assertTrue(validate_case_schema(null_ev))

    def test_baseline_evidence_change_invalidates_risk_and_backup_requires_new_observation(self):
        scope_res = assess(self.case, self.oracle, risk_matrix=self.matrix)
        target = next(f for f in scope_res["findings"] if f["id"] == "ASSURANCE-SCOPE")
        reviews = record_risk_confirmation(
            target, [], 3, 4, "Risk Reviewer", "Confirmed scope gap risk rating.", review_context(self.case)
        )
        mutated = copy.deepcopy(self.case)
        for ev in mutated["evidence"]:
            if ev["evidence_id"] == "E02":
                ev["excluded_services"] = []
                ev["system_scope"] = ["Payroll processing"]
        reassessed = assess(mutated, self.oracle, risk_matrix=self.matrix, risk_reviews=reviews)
        self.assertFalse(any(f["id"] == "ASSURANCE-SCOPE" and f.get("rating_status") == "confirmed" for f in reassessed["findings"]))

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        target_dir = Path(temp.name) / "case"
        shutil.copytree(ROOT / "case-study", target_dir / "case-study")
        bkp_retest = target_dir / "case-study/itgc/ITGC-BACKUP/retest/backup_population.csv"
        with bkp_retest.open(newline="", encoding="utf-8") as handle:
            rows = [r for r in csv.DictReader(handle) if r["record_id"] == "BKP-302"]
            fields = rows[0].keys()
        with bkp_retest.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        cr = evaluate_controls(target_dir)
        bkp = next(c for c in cr["controls"] if c["id"] == "ITGC-BACKUP")
        self.assertEqual(bkp["status"], "incomplete_retest")

    def test_exported_synced_outputs_match_platform_snapshot_and_escape_tabs(self):
        from scripts.build_scorecard import canonical_json_sha256

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        out_dir = Path(temp.name) / "out"
        platform = read_json(ROOT / "platform/status.json")
        res = assess(self.case, self.oracle, [], platform, risk_matrix=self.matrix)
        res["findings"][0]["owner"] = "\t=CMD()"
        res["control_review"] = build_control_review()
        export(res, out_dir)
        self.assertTrue((out_dir / "risk_matrix.json").is_file())
        self.assertTrue((out_dir / "risk_assessment.json").is_file())
        self.assertIn("'\t=CMD()", (out_dir / "risk_register.csv").read_text(encoding="utf-8"))

        snap = read_json(ROOT / "output/platform_sync.json")
        clean_res = assess(self.case, self.oracle, [], platform, risk_matrix=self.matrix)
        clean_res["control_review"] = build_control_review()
        clean_dir = Path(temp.name) / "clean_out"
        export(clean_res, clean_dir)
        self.assertEqual(canonical_json_sha256(clean_dir / "assessment.json"), snap["source_file_sha256"]["assessment.json"])
        self.assertEqual(canonical_json_sha256(clean_dir / "control_review.json"), snap["source_file_sha256"]["control_review.json"])


if __name__ == "__main__":
    unittest.main()
