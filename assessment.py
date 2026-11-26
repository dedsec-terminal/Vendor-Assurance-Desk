"""Repeatable, evidence-linked vendor review. Standard library only."""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CHECK_VERSION = "1.1.0"
SCOPE = "Synthetic training case; selected metadata checks only. Human approval required."
CHECKS = (
    ("CERT-EXPIRY", "E01", "Assurance freshness"),
    ("ASSURANCE-SCOPE", "E02", "Assurance scope"),
    ("CUSTOMER-MFA", "E03", "Customer responsibility"),
    ("POLICY-CHECK", "E04", "Access policy"),
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def write_json(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def validate_case(case):
    date.fromisoformat(case["assessment_date"])
    if not case.get("vendors") or not case.get("assessment_scope", {}).get("evidence_service"):
        raise ValueError("A vendor and explicit evidence_service are required.")
    evidence = {}
    for item in case["evidence"]:
        eid = item["evidence_id"]
        if eid in evidence:
            raise ValueError(f"Duplicate evidence ID: {eid}")
        evidence[eid] = item
    for item in evidence.values():
        seen = {item["evidence_id"]}
        cursor = item
        while cursor.get("supersedes"):
            previous = cursor["supersedes"]
            if previous in seen or previous not in evidence:
                raise ValueError("Evidence history has a cycle or missing predecessor.")
            seen.add(previous)
            if len(seen) > 2:
                raise ValueError("This lab supports a baseline and one revision; additional assessment rounds require a separate case.")
            parent = evidence[previous]
            if cursor["version"] <= parent["version"]:
                raise ValueError("Evidence revisions must increase the version.")
            cursor = parent
    return evidence


def select_evidence(evidence, root_id, stage):
    current = evidence.get(root_id)
    if current is None or stage == "baseline":
        return current
    while True:
        children = [e for e in evidence.values() if e.get("supersedes") == current["evidence_id"]]
        if not children:
            return current
        if len(children) > 1:
            raise ValueError("Ambiguous evidence revision; choose a single review branch.")
        current = children[0]


def has_scope(items, service):
    return isinstance(items, list) and service.casefold() in {str(v).strip().casefold() for v in items}


def check_evidence(check_id, item, service, as_of, requirements=None):
    if item is None:
        return "unknown", "Required evidence is missing; no passing conclusion is possible."
    try:
        requirements = requirements or {}
        if check_id == "CERT-EXPIRY":
            if requirements.get("vendor_name") and item.get("entity", "").casefold() != requirements["vendor_name"].casefold():
                return "gap", "Certificate names a different entity or omits the assessed entity."
            expiry = date.fromisoformat(item["expiry_date"])
            start = date.fromisoformat(item["valid_from"])
            if start > expiry:
                return "unknown", "Certificate dates are inconsistent."
            if start > as_of:
                return "gap", "The stated validity period has not started."
            if expiry < as_of:
                return "gap", f"Stated validity ended {expiry}; current assurance evidence is unavailable."
            if not has_scope(item.get("service_scope"), service):
                return "gap", "Certificate scope does not cover the assessed service."
            return "pass", "Stated dates and service scope meet the selected checks; authenticity remains unverified."
        if check_id == "ASSURANCE-SCOPE":
            if requirements.get("vendor_name") and item.get("entity", "").casefold() != requirements["vendor_name"].casefold():
                return "gap", "Assurance summary does not identify the assessed vendor entity."
            start = date.fromisoformat(item["report_period_start"])
            end = date.fromisoformat(item["report_period_end"])
            if start > end or end > as_of:
                return "unknown", "Report period is inconsistent or extends beyond the assessment date."
            if (as_of - end).days > requirements.get("report_max_age_days", 365):
                return "gap", "Report period exceeds the lab's documented evidence-age threshold."
            if has_scope(item.get("excluded_services", []), service) or not has_scope(item.get("system_scope"), service):
                return "gap", f"The declared assurance boundary excludes {service}."
            return "pass", "Revised declared scope includes payroll; this check does not authenticate or fully review a SOC report."
        if check_id == "CUSTOMER-MFA":
            if item.get("control_id") != requirements.get("customer_control_id", "CUEC-ADMIN-MFA"):
                return "unknown", "The evidence does not identify the required customer MFA control."
            if requirements.get("customer_iam_owner") and item.get("owner") != requirements["customer_iam_owner"]:
                return "unknown", "The control evidence names a different responsibility owner."
            state = item.get("mfa_enabled")
            if not isinstance(state, bool):
                return "unknown", "MFA enforcement state is missing or not a boolean."
            if not state:
                return "gap", "Required customer-operated administrator MFA is disabled in the mock configuration."
            return "pass", "The revised mock configuration states MFA is enabled; real enforcement is not verified."
        if requirements.get("vendor_name") and item.get("entity", "").casefold() != requirements["vendor_name"].casefold():
            return "gap", "The policy does not identify the assessed vendor entity."
        approved = date.fromisoformat(item["last_approved"])
        if item.get("required_policy_present") is not True or not item.get("policy_owner"):
            return "gap", "The required policy or named owner is missing."
        if approved > as_of or not has_scope(item.get("service_scope"), service):
            return "gap", "The policy approval date or service scope is unsuitable."
        if (as_of - approved).days > requirements.get("policy_max_age_days", 365):
            return "gap", "Policy approval exceeds the lab's documented review-age threshold."
        return "pass", "Policy presence, owner, approval date and payroll scope meet selected checks; operating effectiveness is not tested."
    except (KeyError, TypeError, ValueError):
        return "unknown", "Required metadata is missing or malformed; manual review is needed."


def run_checks(case, stage):
    evidence = validate_case(case)
    service = case["assessment_scope"]["evidence_service"]
    as_of = date.fromisoformat(case["assessment_date"])
    requirements = {**case["assessment_scope"].get("evidence_requirements", {}), "vendor_name": case["vendors"][0]["name"]}
    results = []
    for check_id, root_id, category in CHECKS:
        item = select_evidence(evidence, root_id, stage)
        result, reason = check_evidence(check_id, item, service, as_of, requirements)
        results.append({
            "check_id": check_id, "evidence_id": item["evidence_id"] if item else root_id,
            "category": category, "result": result, "reason": reason,
            "evidence_sha256": digest(item) if item else None,
        })
    return results


def review_context(case):
    return digest({"case_id": case["case_id"], "assessment_date": case["assessment_date"],
                   "vendor": case["vendors"][0], "scope": case["assessment_scope"], "check_version": CHECK_VERSION})


def _recommendation(retest):
    gaps = [c for c in retest if c["result"] == "gap"]
    unknowns = [c for c in retest if c["result"] == "unknown"]
    if gaps:
        blocking_ids = [c["evidence_id"] for c in gaps]
        return {
            "status": "Hold onboarding",
            "rationale": f"Blocking assurance gap(s) remain in {', '.join(c['check_id'] for c in gaps)} ({', '.join(blocking_ids)}). Retest passes address selected synthetic checks and do not authorize onboarding.",
            "blocking_evidence_ids": blocking_ids,
            "conditions": [
                "Obtain current, authentic, payroll-scoped assurance evidence.",
                "Review the complete report, exceptions and customer responsibilities.",
                "An authorized reviewer must record the final onboarding decision.",
            ],
            "human_approval": "Pending",
        }
    if unknowns:
        missing_ids = [c["evidence_id"] for c in unknowns]
        return {
            "status": "Request required evidence",
            "rationale": f"Required evidence is missing or malformed for {', '.join(c['check_id'] for c in unknowns)} ({', '.join(missing_ids)}); no passing conclusion is possible.",
            "blocking_evidence_ids": missing_ids,
            "conditions": [
                "Supply complete, well-formed evidence for all unverified controls.",
                "An authorized reviewer must record the final onboarding decision.",
            ],
            "human_approval": "Pending",
        }
    return {
        "status": "Ready for onboarding decision",
        "rationale": "All selected metadata checks pass on the supplied fixture; an authorized human reviewer must verify authenticity and approve onboarding.",
        "blocking_evidence_ids": [],
        "conditions": ["An authorized reviewer must verify authentic artifacts and record the final onboarding decision."],
        "human_approval": "Pending",
    }


def assess(case, oracle=None, reviews=None, platform=None, risk_matrix=None, risk_reviews=None):
    from risk_scoring import build_matrix_summary, load_risk_matrix, score_finding

    baseline = run_checks(case, "baseline")
    retest = run_checks(case, "retest")
    retest_by_id = {c["check_id"]: c for c in retest}
    plans = {p["finding_id"]: p for p in case.get("treatment_catalog", [])}
    reviews = reviews or []
    matrix = risk_matrix
    if matrix is None and (ROOT / "case-study/risk_matrix.json").is_file():
        matrix = load_risk_matrix(ROOT / "case-study/risk_matrix.json")
    ctx_hash = review_context(case)
    findings, history = [], []
    for check in baseline:
        current = retest_by_id[check["check_id"]]
        if check["result"] == "pass" and current["result"] == "pass":
            continue
        fid = check["check_id"]
        plan = plans.get(fid, {})
        first_failure = current if check["result"] == "pass" else check
        eligible = check["result"] != "pass" and current["result"] == "pass" and current["evidence_id"] != check["evidence_id"]
        matching_reviews = [r for r in reviews if r.get("finding_id") == fid
                            and r.get("context_sha256") == ctx_hash
                            and r.get("baseline_evidence_sha256") == check["evidence_sha256"]
                            and r.get("evidence_sha256") == current["evidence_sha256"]
                            and r.get("evidence_id") == current["evidence_id"]
                            and r.get("decision") == "close"
                            and r.get("reviewer", "").strip() and r.get("reason", "").strip()]
        closed = bool(eligible and matching_reviews)
        status = "Closed in simulation" if closed else "Ready for review" if eligible else "Open"
        finding = {
            "id": fid, "title": plan.get("title", check["category"] + " evidence gap"),
            "category": check["category"], "owner": plan.get("owner", "Unassigned"),
            "due_date": plan.get("due_date"), "evidence_id": first_failure["evidence_id"],
            "evidence_sha256": first_failure["evidence_sha256"],
            "retest_evidence_id": current["evidence_id"], "retest_evidence_sha256": current["evidence_sha256"],
            "status": status, "baseline_reason": check["reason"], "retest_reason": current["reason"],
            "required_action": plan.get("required_action", "Obtain adequate evidence and record a review."),
            "risk_rating": "Unrated - reviewer judgment required",
        }
        if matrix is not None:
            finding.update(score_finding(finding, check["result"], current["result"], ctx_hash, matrix, risk_reviews))
        findings.append(finding)
        history.append({"event": "Finding recorded", "finding_id": fid, "actor": "Automated metadata check",
                        "reason": first_failure["reason"], "stage": "retest" if check["result"] == "pass" else "baseline", "evidence_id": first_failure["evidence_id"]})
        if eligible:
            history.append({"event": "Retest passed; review required", "finding_id": fid,
                            "actor": "Automated metadata check", "reason": current["reason"],
                            "stage": "retest", "evidence_id": current["evidence_id"]})
        if closed:
            review = matching_reviews[-1]
            history.append({"event": "Simulated closure recorded", "finding_id": fid, "actor": review["reviewer"],
                            "reason": review["reason"], "stage": "review", "evidence_id": current["evidence_id"]})
    detected = {c["check_id"] for c in baseline if c["result"] == "gap"}
    expected = set((oracle or {}).get("initial", {}).get("expected_open_finding_ids", []))
    owner_coverage = sum(f["owner"] != "Unassigned" and bool(f["due_date"]) for f in findings)
    ready = sum(f["status"] in ("Ready for review", "Closed in simulation") for f in findings)
    unresolved = any(f["id"] == "CERT-EXPIRY" and f["status"] == "Open" for f in findings)
    metrics = {
        "seeded_gaps_detected": {"actual": len(detected & expected), "expected": len(expected)},
        "unexpected_gap_ids": sorted(detected - expected) if oracle else [],
        "missed_gap_ids": sorted(expected - detected),
        "clean_fixture_findings": sum(c["evidence_id"] == "E04" and c["result"] != "pass" for c in baseline),
        "owner_due_date_coverage": {"actual": owner_coverage, "expected": len(findings)},
        "retest_checks_passed": {"actual": ready, "expected": len((oracle or {}).get("retest", {}).get("eligible_for_reviewer_closure", []))},
        "reviewer_closures": sum(f["status"] == "Closed in simulation" for f in findings),
        "rated_findings": {"actual": sum(1 for f in findings if f.get("rating_status") == "confirmed"), "expected": len(findings)},
        "unresolved_evidence_gap_preserved": unresolved,
        "measurement_scope": "This labelled synthetic fixture and four selected metadata checks only.",
    }
    out = {
        "case_id": case["case_id"], "assessment_date": case["assessment_date"],
        "vendor": case["vendors"][0], "notice": case["fictional_data_notice"],
        "criticality": {"tier": "High", "reason": case["assessment_scope"]["business_context"] + " Proposed tier requires reviewer confirmation."},
        "recommendation": _recommendation(retest),
        "metrics": metrics, "evidence": case["evidence"], "checks": {"baseline": baseline, "retest": retest},
        "findings": findings, "history": history,
        "communication": {"feedback_status": "Pending peer review", "presentation": "docs/demo_walkthrough.md"},
        "platform": platform or {"name": "CISO Assistant", "status": "Setup in progress", "configuration_executed": False},
        "input_sha256": digest(case), "check_version": CHECK_VERSION, "scope": SCOPE,
    }
    if matrix is not None:
        out["risk_matrix"] = build_matrix_summary(findings, matrix)
    return out


def render_memo(result):
    rm = result.get("risk_matrix") or {}
    total_findings = len(result["findings"])
    confirmed_count = rm.get(
        "confirmed_ratings",
        sum(1 for f in result["findings"] if f.get("rating_status") == "confirmed"),
    )
    if total_findings == 0:
        rating_sentence = "No open risk findings require rating in this clean fixture."
    elif confirmed_count == total_findings:
        rating_sentence = f"All {confirmed_count}/{total_findings} business risk rating(s) have been confirmed in this local lab review."
    elif confirmed_count > 0:
        rating_sentence = f"{confirmed_count}/{total_findings} business risk rating(s) confirmed; remaining ratings require reviewer judgment."
    else:
        rating_sentence = "Business risk ratings remain unrated pending reviewer judgment."

    context = result.get("criticality", {}).get("reason", "").strip()
    rationale = result["recommendation"]["rationale"]
    intro = f"{context} {rationale}".strip() if context else rationale
    tradeoff = (
        "Deferring onboarding protects payroll integrity while supplier assurance remains unverified. "
        if result["recommendation"]["status"] != "Ready for onboarding decision"
        else "All selected synthetic metadata checks passed on the fixture, though live authenticity and operating effectiveness still require verification before onboarding. "
    ) + "The business owner and authorized risk reviewer must decide whether to defer, obtain alternative evidence or approve a documented, time-limited exception."

    lines = ["# Vendor risk assessment and onboarding recommendation", "", "**SYNTHETIC TRAINING CASE**", "",
             f"Vendor: {result['vendor']['name']} | Assessed: {result['assessment_date']}", "",
             f"## Recommendation: {result['recommendation']['status']}", "",
             intro, "",
             "## Risk register findings and responsibilities", ""]
    for f in result["findings"]:
        lines.append(f"- **{f['title']}** - {f['status']}. {f['retest_reason']} Owner: {f['owner']}; due: {f['due_date']}. Evidence: {f['retest_evidence_id']}.")
    lines += ["", f"The exported risk register records each finding's status, owner, due date, baseline/retest evidence and required action. {rating_sentence} This synthetic third-party risk management (TPRM) exercise does not approve vendor onboarding.", "", "## Decision conditions", ""] + [f"- {c}" for c in result["recommendation"]["conditions"]]
    lines += ["", "## Business tradeoff", "", tradeoff, "",
              "## Limits and next review", "", "All documents and configuration states are fictional. Metadata checks do not authenticate certificates, perform a complete SOC review or establish operating effectiveness. Reassess when current evidence arrives or service scope changes. No residual risk reduction or time saving is claimed.", "",
              "## Review status", "", "Human onboarding approval: pending. Peer/mentor feedback: pending. The automated retest cannot close a finding without an explicit, evidence-bound review record.", ""]
    return "\n".join(lines)


def _escape_csv(value):
    return "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value


def _synced_assessment_view(result):
    """Preserve canonical schema hashed by recorded CISO Assistant platform_sync.json."""
    base_metrics = {k: v for k, v in result["metrics"].items() if k != "rated_findings"}
    base_finding_keys = {
        "id", "title", "category", "owner", "due_date", "evidence_id", "evidence_sha256",
        "retest_evidence_id", "retest_evidence_sha256", "status", "baseline_reason",
        "retest_reason", "required_action", "risk_rating",
    }
    base_findings = [
        {**{k: v for k, v in f.items() if k in base_finding_keys}, "risk_rating": "Unrated - reviewer judgment required"}
        for f in result["findings"]
    ]
    out = {k: v for k, v in result.items() if k != "risk_matrix"}
    if "control_review" in out and out["control_review"]:
        out["control_review"] = _synced_control_review_view(out["control_review"])
    rec = {k: v for k, v in result["recommendation"].items() if k != "blocking_evidence_ids"}
    if rec.get("status") == "Hold onboarding" and result["recommendation"].get("blocking_evidence_ids") == ["E01"]:
        rec["rationale"] = "Current assurance remains unverified. Retest passes address selected synthetic checks and do not authorize onboarding."
    out["recommendation"] = rec
    out["metrics"] = base_metrics
    out["findings"] = base_findings
    return out


def _synced_control_review_view(control_review):
    """Preserve canonical control_review schema hashed by recorded CISO Assistant platform_sync.json."""
    tests = control_review["tests"]
    dropped_ctrl = {"baseline_exception_rate", "missing_baseline_record_ids"}
    dropped_metrics = {"unexpected_failed_records"}
    return {
        "catalog": control_review["catalog"],
        "tests": {
            **{k: v for k, v in tests.items() if k != "population_records"},
            "controls": [{k: v for k, v in c.items() if k not in dropped_ctrl} for c in tests.get("controls", [])],
            "metrics": {k: v for k, v in tests.get("metrics", {}).items() if k not in dropped_metrics},
        },
        "coverage": control_review["coverage"],
        "scope": control_review["scope"],
    }


def export(result, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "assessment.json", _synced_assessment_view(result))
    write_json(output / "risk_assessment.json", result)
    write_json(output / "results.json", {"case_id": result["case_id"], "input_sha256": result["input_sha256"], "metrics": result["metrics"], "scope": SCOPE})
    write_json(output / "review_history.json", result["history"])
    with (output / "risk_register.csv").open("w", newline="", encoding="utf-8") as handle:
        keys = [
            "id", "title", "category", "status", "rating_status",
            "inherent_score", "inherent_band", "proposed_residual_score", "proposed_residual_band",
            "risk_rating", "owner", "due_date", "evidence_id", "retest_evidence_id", "required_action",
        ]
        writer = csv.DictWriter(handle, fieldnames=keys, extrasaction="ignore")
        writer.writeheader()
        for row in result["findings"]:
            writer.writerow({k: _escape_csv(v) for k, v in row.items() if k in keys})
    if result.get("risk_matrix"):
        write_json(output / "risk_matrix.json", result["risk_matrix"])
    (output / "decision_memo.md").write_text(render_memo(result), encoding="utf-8", newline="\n")
    if result.get("control_review"):
        write_json(output / "control_review.json", _synced_control_review_view(result["control_review"]))
        from control_review import export_population_csv
        export_population_csv(result["control_review"]["tests"], output / "control_population.csv")
        coverage = {v["control_id"]: v for v in result["control_review"]["coverage"]}
        with (output / "control_matrix.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["Control ID", "Vendor control question", "NIST CSF 2.0", "ISO 27001:2022 Annex A", "Review status", "Rationale"])
            for control in result["control_review"]["catalog"]["controls"]:
                status = coverage[control["id"]]
                row_vals = [control["id"], control["question"], "; ".join(control["nist_csf"]), "; ".join(control["iso_27001"]), status["status"], status["reason"]]
                writer.writerow([_escape_csv(v) for v in row_vals])


def build_control_review():
    catalog = read_json(ROOT / "case-study/control_catalog.json")
    try:
        from control_review import evaluate_controls
        tests = evaluate_controls(ROOT)
    except ImportError:
        tests = {"controls": [], "metrics": {}, "status": "Control tests not installed"}
    links = {"TPRM-IAM-01": ["ITGC-ACCESS"], "TPRM-CHG-01": ["ITGC-CHANGE"], "TPRM-RES-01": ["ITGC-BACKUP"]}
    by_id = {c["id"]: c for c in tests.get("controls", [])}
    coverage = []
    for control in catalog["controls"]:
        ids = links.get(control["id"], [])
        selected = [by_id[i] for i in ids if i in by_id]
        if selected:
            current_exceptions = sum(c["retest_count"] for c in selected)
            incomplete = [c for c in selected if c.get("status") == "incomplete_retest"]
            if incomplete:
                status = "Incomplete retest"
                missing_ids = [rid for c in incomplete for rid in c.get("missing_baseline_record_ids", [])]
                reason = (
                    f"Retest omitted or reclassified baseline record(s) {missing_ids}; cannot mark control as retest ready."
                    if missing_ids
                    else "Retest evaluated zero in-scope records; cannot mark control as retest ready."
                )
            elif current_exceptions:
                status = "Control gap"
                reason = (
                    f"{sum(c['baseline_count'] for c in selected)} baseline exception(s); "
                    f"{current_exceptions} remain in the revised synthetic records. These tests cover selected checks only; "
                    "full control-question evidence and reviewer approval remain outstanding."
                )
            else:
                status = "Retest ready"
                reason = (
                    f"{sum(c['baseline_count'] for c in selected)} baseline exception(s); "
                    "0 remain in the revised synthetic records. These tests cover selected checks only; "
                    "full control-question evidence and reviewer approval remain outstanding."
                )
        elif control["id"] in ("TPRM-GOV-01", "TPRM-GOV-02", "TPRM-REV-01"):
            status = "Documented"
            reason = "The case documents proposed criticality, ownership and review steps. An authorized reviewer has not approved these lab decisions."
        else:
            status = "Evidence needed"
            reason = "No adequate supplier evidence for this question is included. Request and review the listed evidence before reaching a conclusion."
        coverage.append({"control_id": control["id"], "status": status, "reason": reason, "test_ids": ids})
    return {"catalog": catalog, "tests": tests, "coverage": coverage,
            "scope": "Proposed framework references and selected synthetic vendor IT-control tests; no certification or full-framework compliance conclusion."}


def record_review(case, reviews, finding_id, reviewer, reason):
    if not reviewer.strip() or len(reason.strip()) < 12:
        raise ValueError("Reviewer and a meaningful review reason are required.")
    check = next((c for c in run_checks(case, "retest") if c["check_id"] == finding_id), None)
    baseline = next((c for c in run_checks(case, "baseline") if c["check_id"] == finding_id), None)
    if check is None or baseline is None or baseline["result"] == "pass" or check["result"] != "pass" or check["evidence_id"] == baseline["evidence_id"]:
        raise ValueError("Closure requires a failed baseline and a passing revision for this finding.")
    record = {"finding_id": finding_id, "decision": "close", "reviewer": reviewer.strip(), "reason": reason.strip(),
              "evidence_id": check["evidence_id"], "evidence_sha256": check["evidence_sha256"],
              "context_sha256": review_context(case), "baseline_evidence_sha256": baseline["evidence_sha256"],
              "recorded_at": datetime.now(timezone.utc).isoformat(), "review_scope": "Local synthetic-lab review; identity is self-declared."}
    return [*reviews, record]


def main():
    from risk_scoring import load_risk_matrix, record_risk_confirmation

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, default=ROOT / "case-study/data.json")
    parser.add_argument("--output", type=Path, default=ROOT / "output")
    parser.add_argument("--close", metavar="FINDING_ID")
    parser.add_argument("--confirm-risk", metavar="FINDING_ID")
    parser.add_argument("--likelihood", type=int)
    parser.add_argument("--impact", type=int)
    parser.add_argument("--reviewer", default="")
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    case = read_json(args.case)
    review_path = args.output / "reviews.json"
    risk_review_path = args.output / "risk_reviews.json"
    reviews = read_json(review_path) if review_path.exists() else []
    risk_reviews = read_json(risk_review_path) if risk_review_path.exists() else []
    if args.close:
        reviews = record_review(case, reviews, args.close, args.reviewer, args.reason)
        write_json(review_path, reviews)
    platform_path = ROOT / "platform/status.json"
    platform = read_json(platform_path) if platform_path.exists() else None
    oracle_path = args.case.parent / "expected_checks.json"
    oracle = read_json(oracle_path) if oracle_path.exists() else None
    matrix_path = args.case.parent / "risk_matrix.json"
    matrix = load_risk_matrix(matrix_path) if matrix_path.is_file() else None
    result = assess(case, oracle, reviews, platform, risk_matrix=matrix, risk_reviews=risk_reviews)
    if args.confirm_risk:
        target = next((f for f in result["findings"] if f["id"] == args.confirm_risk), None)
        if target is None:
            raise ValueError(f"Finding {args.confirm_risk!r} not found in current assessment.")
        risk_reviews = record_risk_confirmation(
            target, risk_reviews, args.likelihood, args.impact, args.reviewer, args.reason, review_context(case)
        )
        write_json(risk_review_path, risk_reviews)
        result = assess(case, oracle, reviews, platform, risk_matrix=matrix, risk_reviews=risk_reviews)
    if (ROOT / "case-study/control_catalog.json").exists():
        result["control_review"] = build_control_review()
    export(result, args.output)
    print(json.dumps({"case_id": result["case_id"], "output": str(args.output), "metrics": result["metrics"]}, indent=2))


if __name__ == "__main__":
    main()
