#!/usr/bin/env python3
"""Validate synthetic vendor case JSON against the explicit intake schema."""
from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import re
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CASE = ROOT / "case-study" / "data.json"
DEFAULT_SCHEMA = ROOT / "case-study" / "evidence_schema.json"
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

REQUIRED_BY_TYPE: dict[str, tuple[str, ...]] = {
    "certificate_metadata": ("entity", "valid_from", "expiry_date", "service_scope"),
    "soc2_style_summary": ("entity", "report_period_start", "report_period_end", "system_scope"),
    "cuec_requirement_and_mock_state": ("control_id", "owner", "mfa_enabled"),
    "cuec_mock_state": ("control_id", "owner", "mfa_enabled"),
    "policy_summary": ("entity", "policy_owner", "last_approved", "service_scope", "required_policy_present"),
}

STRING_FIELDS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "certificate_metadata": ("entity",),
    "soc2_style_summary": ("entity",),
    "cuec_requirement_and_mock_state": ("control_id", "owner"),
    "cuec_mock_state": ("control_id", "owner"),
    "policy_summary": ("entity", "policy_owner"),
}

DATE_FIELDS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "certificate_metadata": ("valid_from", "expiry_date"),
    "soc2_style_summary": ("report_period_start", "report_period_end"),
    "policy_summary": ("last_approved",),
}

LIST_STRING_FIELDS = ("service_scope", "system_scope", "excluded_services")


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_strict_iso(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def validate_case_schema(case: Any, schema_path: Path = DEFAULT_SCHEMA) -> list[str]:
    """Validate case structure and per-type evidence fields with optional jsonschema."""
    if not isinstance(case, dict):
        return ["root: case payload must be a JSON object"]
    if not schema_path.is_file():
        raise FileNotFoundError(f"Schema not found: {schema_path}")
    errors: list[str] = []
    schema = json.loads(schema_path.read_text(encoding="utf-8-sig"))

    used_jsonschema = False
    try:
        import jsonschema  # type: ignore[import-not-found]
        validator = jsonschema.Draft7Validator(schema)
        for err in sorted(validator.iter_errors(case), key=lambda e: list(e.path)):
            loc = ".".join(str(p) for p in err.path) or "root"
            errors.append(f"{loc}: {err.message}")
        used_jsonschema = True
    except ImportError:
        pass

    if not used_jsonschema:
        for req in ("case_id", "assessment_date", "fictional_data_notice", "assessment_scope", "vendors", "evidence"):
            if req not in case:
                errors.append(f"root: missing required field {req!r}")
        for str_key in ("case_id", "fictional_data_notice"):
            if str_key in case and not _non_empty_str(case[str_key]):
                errors.append(f"{str_key}: must be a non-empty string")
        if "assessment_scope" in case:
            scope = case["assessment_scope"]
            if not isinstance(scope, dict):
                errors.append("assessment_scope: must be an object")
            else:
                for skey in ("business_context", "evidence_service"):
                    if not _non_empty_str(scope.get(skey)):
                        errors.append(f"assessment_scope.{skey}: must be a non-empty string")
        if "vendors" in case:
            vendors = case["vendors"]
            if not isinstance(vendors, list) or not vendors:
                errors.append("vendors: must be a non-empty list")
            else:
                for vidx, v in enumerate(vendors):
                    if not isinstance(v, dict) or not _non_empty_str(v.get("vendor_id")) or not _non_empty_str(v.get("name")):
                        errors.append(f"vendors[{vidx}]: vendor_id and name must be non-empty strings")
        if "evidence" in case and (not isinstance(case["evidence"], list) or not case["evidence"]):
            errors.append("evidence: must be a non-empty list")

    # Calendar-date and uniqueness semantic checks
    if "assessment_date" in case and not _parse_strict_iso(case["assessment_date"]):
        if not used_jsonschema or (isinstance(case["assessment_date"], str) and ISO_DATE_RE.match(case["assessment_date"])):
            errors.append("assessment_date: must be ISO YYYY-MM-DD")

    seen_ids: set[str] = set()
    evidence_list = case.get("evidence")
    if isinstance(evidence_list, list):
        for idx, item in enumerate(evidence_list):
            if not isinstance(item, dict):
                if not used_jsonschema:
                    errors.append(f"evidence[{idx}]: must be an object")
                continue
            eid = item.get("evidence_id")
            if not _non_empty_str(eid):
                if not used_jsonschema:
                    errors.append(f"evidence[{idx}]: missing non-empty evidence_id")
                continue
            if eid in seen_ids:
                errors.append(f"evidence[{idx}]: duplicate evidence_id {eid!r}")
            seen_ids.add(eid)
            ver = item.get("version")
            if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
                if not used_jsonschema:
                    errors.append(f"evidence[{eid}]: version must be integer >= 1")
            etype = item.get("evidence_type")
            if etype not in REQUIRED_BY_TYPE:
                if not used_jsonschema:
                    errors.append(f"evidence[{eid}]: unsupported evidence_type {etype!r}")
                continue
            if not used_jsonschema:
                for field in REQUIRED_BY_TYPE[etype]:
                    if field not in item or item[field] is None:
                        errors.append(f"evidence[{eid}]: missing required field {field!r} for {etype}")
                for sfield in STRING_FIELDS_BY_TYPE.get(etype, ()):
                    if sfield in item and item[sfield] is not None and not _non_empty_str(item[sfield]):
                        errors.append(f"evidence[{eid}].{sfield}: must be a non-empty string")
                for lfield in LIST_STRING_FIELDS:
                    if lfield in item:
                        val = item[lfield]
                        if not isinstance(val, list) or not all(_non_empty_str(x) for x in val):
                            errors.append(f"evidence[{eid}].{lfield}: must be a list of non-empty strings")
                if etype in ("cuec_requirement_and_mock_state", "cuec_mock_state") and "mfa_enabled" in item:
                    if not isinstance(item["mfa_enabled"], bool):
                        errors.append(f"evidence[{eid}].mfa_enabled: must be boolean")
                if etype == "policy_summary" and "required_policy_present" in item:
                    if not isinstance(item["required_policy_present"], bool):
                        errors.append(f"evidence[{eid}].required_policy_present: must be boolean")
            for dfield in DATE_FIELDS_BY_TYPE.get(etype, ()):
                if dfield in item and not _parse_strict_iso(item[dfield]):
                    if not used_jsonschema or (isinstance(item[dfield], str) and ISO_DATE_RE.match(item[dfield])):
                        errors.append(f"evidence[{eid}].{dfield}: invalid ISO date {item[dfield]!r}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", type=Path, default=DEFAULT_CASE)
    parser.add_argument("--schema", type=Path, default=DEFAULT_SCHEMA)
    args = parser.parse_args()
    case = json.loads(args.case.read_text(encoding="utf-8-sig"))
    errors = validate_case_schema(case, args.schema)
    if errors:
        for err in errors:
            print(f"[ERROR] {err}")
        return 1
    print(f"OK: {args.case.name} passed evidence schema validation ({len(case['evidence'])} records).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
