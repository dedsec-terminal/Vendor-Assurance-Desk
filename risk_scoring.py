"""Reviewer-gated 5x5 Likelihood x Impact risk scoring for synthetic vendor findings."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def load_risk_matrix(path: Path) -> dict[str, Any]:
    """Load and validate a configurable 5x5 risk matrix JSON file."""
    import json

    if not path.is_file():
        raise FileNotFoundError(f"Risk matrix rubric not found: {path}")
    matrix = json.loads(path.read_text(encoding="utf-8-sig"))
    bands = matrix.get("bands", [])
    if not bands:
        raise ValueError("Risk matrix must declare scoring bands.")
    return matrix


def classify_band(score: int, matrix: dict[str, Any]) -> str:
    """Map an integer score (1..25) to its configured risk band."""
    if isinstance(score, bool) or not isinstance(score, int) or score < 1 or score > 25:
        raise ValueError(f"Risk score must be an integer between 1 and 25, got {score!r}")
    for band in matrix["bands"]:
        if band["min"] <= score <= band["max"]:
            return str(band["name"])
    raise ValueError(f"No risk band configured for score {score}")


def _validate_dimension(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 5:
        raise ValueError(f"{name} must be an integer from 1 to 5, got {value!r}")
    return value


def score_finding(
    finding: dict[str, Any],
    baseline_result: str,
    retest_result: str,
    context_sha256: str,
    matrix: dict[str, Any],
    risk_reviews: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attach preliminary lab risk scores and reviewer-gated confirmation state to one finding."""
    defaults = matrix.get("finding_defaults", {}).get(
        finding["id"],
        {"inherent_likelihood": 3, "inherent_impact": 3, "control_effectiveness_when_retest_passes": "partial"},
    )
    inh_l = _validate_dimension(defaults["inherent_likelihood"], "inherent_likelihood")
    inh_i = _validate_dimension(defaults["inherent_impact"], "inherent_impact")
    inh_score = inh_l * inh_i
    inh_band = classify_band(inh_score, matrix)

    reduction_map = matrix.get("control_effectiveness_likelihood_reduction", {"none": 0, "partial": 1, "compensating": 1})
    eff = defaults.get("control_effectiveness_when_retest_passes", "partial") if retest_result == "pass" and baseline_result == "gap" else "none"
    reduction = int(reduction_map.get(eff, 0))
    res_l = max(1, inh_l - reduction)
    res_i = inh_i
    res_score = res_l * res_i
    res_band = classify_band(res_score, matrix)

    reviews = risk_reviews or []
    matching = [
        r for r in reviews
        if r.get("finding_id") == finding["id"]
        and r.get("context_sha256") == context_sha256
        and r.get("baseline_evidence_sha256") == finding.get("evidence_sha256")
        and r.get("evidence_sha256") == finding.get("retest_evidence_sha256")
        and r.get("decision") == "confirm_risk"
        and str(r.get("reviewer", "")).strip()
        and str(r.get("reason", "")).strip()
    ]
    if matching:
        latest = matching[-1]
        conf_l = _validate_dimension(latest["likelihood"], "confirmed likelihood")
        conf_i = _validate_dimension(latest["impact"], "confirmed impact")
        conf_score = conf_l * conf_i
        conf_band = classify_band(conf_score, matrix)
        return {
            "inherent_likelihood": inh_l,
            "inherent_impact": inh_i,
            "inherent_score": inh_score,
            "inherent_band": inh_band,
            "proposed_residual_likelihood": res_l,
            "proposed_residual_impact": res_i,
            "proposed_residual_score": res_score,
            "proposed_residual_band": res_band,
            "confirmed_likelihood": conf_l,
            "confirmed_impact": conf_i,
            "confirmed_score": conf_score,
            "confirmed_band": conf_band,
            "rating_status": "confirmed",
            "rating_basis": f"Confirmed by {latest['reviewer']}: {conf_l}x{conf_i}={conf_score} ({conf_band}); baseline inherent {inh_l}x{inh_i}={inh_score} ({inh_band}).",
            "risk_rating": f"Confirmed ({conf_band}: {conf_score}/25) by {latest['reviewer']}",
        }

    return {
        "inherent_likelihood": inh_l,
        "inherent_impact": inh_i,
        "inherent_score": inh_score,
        "inherent_band": inh_band,
        "proposed_residual_likelihood": res_l,
        "proposed_residual_impact": res_i,
        "proposed_residual_score": res_score,
        "proposed_residual_band": res_band,
        "confirmed_likelihood": None,
        "confirmed_impact": None,
        "confirmed_score": None,
        "confirmed_band": None,
        "rating_status": "proposed",
        "rating_basis": f"Lab proposal: inherent {inh_l}x{inh_i}={inh_score} ({inh_band}); retest adjustment '{eff}' -> {res_l}x{res_i}={res_score} ({res_band}).",
        "risk_rating": f"Unrated - reviewer judgment required (proposed lab score: {res_score}/25 {res_band})",
    }


def record_risk_confirmation(
    finding: dict[str, Any],
    reviews: list[dict[str, Any]],
    likelihood: int,
    impact: int,
    reviewer: str,
    reason: str,
    context_sha256: str,
) -> list[dict[str, Any]]:
    """Record a reviewer-confirmed risk rating bound to case context and evidence hash."""
    if not reviewer.strip() or len(reason.strip()) < 12:
        raise ValueError("Reviewer name and a meaningful rationale (>=12 chars) are required.")
    l_val = _validate_dimension(likelihood, "likelihood")
    i_val = _validate_dimension(impact, "impact")
    record = {
        "finding_id": finding["id"],
        "decision": "confirm_risk",
        "likelihood": l_val,
        "impact": i_val,
        "reviewer": reviewer.strip(),
        "reason": reason.strip(),
        "evidence_id": finding.get("retest_evidence_id"),
        "baseline_evidence_sha256": finding.get("evidence_sha256"),
        "evidence_sha256": finding.get("retest_evidence_sha256"),
        "context_sha256": context_sha256,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "review_scope": "Local synthetic-lab risk rating confirmation; identity is self-declared.",
    }
    return [*reviews, record]


def build_matrix_summary(findings: list[dict[str, Any]], matrix: dict[str, Any]) -> dict[str, Any]:
    """Build a 5x5 grid summary of inherent and residual/confirmed findings."""
    inherent_grid = [[0 for _ in range(5)] for _ in range(5)]
    residual_grid = [[0 for _ in range(5)] for _ in range(5)]
    for f in findings:
        il = f.get("inherent_likelihood")
        ii = f.get("inherent_impact")
        if il and ii:
            inherent_grid[5 - il][ii - 1] += 1
        rl = f.get("confirmed_likelihood") or f.get("proposed_residual_likelihood")
        ri = f.get("confirmed_impact") or f.get("proposed_residual_impact")
        if rl and ri:
            residual_grid[5 - rl][ri - 1] += 1
    return {
        "rubric_version": matrix.get("rubric_version", "1.0.0"),
        "notice": matrix.get("notice"),
        "total_findings": len(findings),
        "confirmed_ratings": sum(1 for f in findings if f.get("rating_status") == "confirmed"),
        "proposed_ratings": sum(1 for f in findings if f.get("rating_status") == "proposed"),
        "axes": {"rows": "Likelihood 5 (top) to 1 (bottom)", "cols": "Impact 1 (left) to 5 (right)"},
        "inherent_grid_counts": inherent_grid,
        "residual_grid_counts": residual_grid,
    }
