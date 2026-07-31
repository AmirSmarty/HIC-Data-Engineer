#!/usr/bin/env python3
"""
Task 3 — Automated data-quality checks over Task 1 CSV partitions.

Checks:
  1. Temporal completeness — missing district × month combinations per indicator
  2. Unrealistic values — IQR outliers within each district time series
  3. Reporting silence — districts with no values across all indicators

Usage:
    python task3/dq_checks.py
    python task3/dq_checks.py --input task1/sample_output --report task3/dq_report.json
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from statistics import median
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_INPUT = REPO_ROOT / "task1" / "sample_output"
DEFAULT_REPORT = Path(__file__).resolve().parent / "dq_report.json"

EXPECTED_INDICATORS = [
    "malaria_confirmed_cases",
    "anc_1st_visit",
    "fully_immunised_under_1",
    "opd_attendance",
]


@dataclass
class Finding:
    check: str
    severity: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class CheckResult:
    check: str
    passed: bool
    finding_count: int
    findings: list[Finding]


def load_rows(input_root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for csv_path in sorted(input_root.glob("*/*/data_values.csv")):
        with csv_path.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            for raw in reader:
                rows.append(
                    {
                        "period": raw["period"],
                        "org_unit_id": raw["org_unit_id"],
                        "org_unit_name": raw["org_unit_name"],
                        "data_element_id": raw["data_element_id"],
                        "data_element_name": raw["data_element_name"],
                        "indicator_key": raw["indicator_key"],
                        "value": float(raw["value"]),
                    }
                )
    return rows


def expected_periods(rows: list[dict[str, Any]]) -> list[str]:
    return sorted({r["period"] for r in rows})


def known_districts(rows: list[dict[str, Any]]) -> dict[str, str]:
    return {r["org_unit_id"]: r["org_unit_name"] for r in rows}


def check_temporal_completeness(rows: list[dict[str, Any]]) -> CheckResult:
    """Flag missing district-month cells for each indicator."""
    periods = expected_periods(rows)
    districts = known_districts(rows)
    present = {(r["indicator_key"], r["org_unit_id"], r["period"]) for r in rows}

    findings: list[Finding] = []
    for indicator in EXPECTED_INDICATORS:
        missing = []
        for ou_id, ou_name in districts.items():
            for period in periods:
                if (indicator, ou_id, period) not in present:
                    missing.append(
                        {"org_unit_id": ou_id, "org_unit_name": ou_name, "period": period}
                    )
        if missing:
            findings.append(
                Finding(
                    check="temporal_completeness",
                    severity="warning",
                    message=(
                        f"{indicator}: {len(missing)} missing district-period cells "
                        f"out of {len(districts) * len(periods)} expected"
                    ),
                    details={
                        "indicator_key": indicator,
                        "missing_count": len(missing),
                        "sample_missing": missing[:15],
                    },
                )
            )

    return CheckResult(
        check="temporal_completeness",
        passed=len(findings) == 0,
        finding_count=len(findings),
        findings=findings,
    )


def _iqr_bounds(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 4:
        return None
    ordered = sorted(values)
    n = len(ordered)
    q1 = median(ordered[: n // 2])
    q3 = median(ordered[(n + 1) // 2 :])
    iqr = q3 - q1
    if iqr == 0:
        return None
    return q1 - 1.5 * iqr, q3 + 1.5 * iqr


def check_unrealistic_values(rows: list[dict[str, Any]]) -> CheckResult:
    """IQR outliers within each district × indicator monthly series."""
    series: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        series[(row["indicator_key"], row["org_unit_id"])].append(row)

    findings: list[Finding] = []
    for (indicator, ou_id), points in series.items():
        values = [p["value"] for p in points]
        bounds = _iqr_bounds(values)
        if bounds is None:
            continue
        low, high = bounds
        outliers = [p for p in points if p["value"] < low or p["value"] > high]
        # Also flag clearly impossible negatives
        negatives = [p for p in points if p["value"] < 0]
        flagged = {id(p): p for p in outliers + negatives}
        if not flagged:
            continue
        sample = list(flagged.values())[:10]
        findings.append(
            Finding(
                check="unrealistic_values",
                severity="warning",
                message=(
                    f"{indicator} / {sample[0]['org_unit_name']}: "
                    f"{len(flagged)} outlier value(s) (IQR bounds {low:.1f}–{high:.1f})"
                ),
                details={
                    "indicator_key": indicator,
                    "org_unit_id": ou_id,
                    "org_unit_name": sample[0]["org_unit_name"],
                    "iqr_low": low,
                    "iqr_high": high,
                    "outliers": [
                        {"period": p["period"], "value": p["value"]} for p in sample
                    ],
                },
            )
        )

    return CheckResult(
        check="unrealistic_values",
        passed=len(findings) == 0,
        finding_count=len(findings),
        findings=findings,
    )


def check_reporting_silence(rows: list[dict[str, Any]]) -> CheckResult:
    """Districts silent across indicators — full window or consecutive months."""
    periods = expected_periods(rows)
    districts = known_districts(rows)
    reported = {r["org_unit_id"] for r in rows}

    silent = [
        {"org_unit_id": ou_id, "org_unit_name": name}
        for ou_id, name in districts.items()
        if ou_id not in reported
    ]

    # Per period: which districts reported anything
    ous_by_period: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        ous_by_period[row["period"]].add(row["org_unit_id"])

    consecutive_silent: list[dict[str, Any]] = []
    for ou_id, ou_name in districts.items():
        streak = 0
        streak_start: str | None = None
        for period in periods:
            if ou_id not in ous_by_period.get(period, set()):
                if streak == 0:
                    streak_start = period
                streak += 1
                if streak >= 2:
                    consecutive_silent.append(
                        {
                            "org_unit_id": ou_id,
                            "org_unit_name": ou_name,
                            "silent_from": streak_start,
                            "silent_through": period,
                            "consecutive_months": streak,
                        }
                    )
                    break
            else:
                streak = 0
                streak_start = None

    # Districts never present for a given indicator
    early_ous = {r["org_unit_id"] for r in rows if r["period"] in periods[:3]}
    universe = early_ous or set(districts)

    findings: list[Finding] = []
    if silent:
        findings.append(
            Finding(
                check="reporting_silence",
                severity="error",
                message=f"{len(silent)} district(s) with zero rows across all indicators",
                details={"silent_districts": silent},
            )
        )

    if consecutive_silent:
        findings.append(
            Finding(
                check="reporting_silence",
                severity="warning",
                message=(
                    f"{len(consecutive_silent)} district(s) with ≥2 consecutive months "
                    f"of total non-reporting (all indicators)"
                ),
                details={"districts": consecutive_silent},
            )
        )

    for indicator in EXPECTED_INDICATORS:
        present_ous = {r["org_unit_id"] for r in rows if r["indicator_key"] == indicator}
        never = sorted(universe - present_ous)
        if never:
            findings.append(
                Finding(
                    check="reporting_silence",
                    severity="warning",
                    message=(
                        f"{indicator}: {len(never)} district(s) never reported "
                        f"in the extraction window"
                    ),
                    details={
                        "indicator_key": indicator,
                        "org_unit_ids": never,
                        "org_unit_names": [districts.get(i, i) for i in never],
                    },
                )
            )

    return CheckResult(
        check="reporting_silence",
        passed=len(findings) == 0,
        finding_count=len(findings),
        findings=findings,
    )


def run_all_checks(rows: list[dict[str, Any]]) -> dict[str, Any]:
    results = [
        check_temporal_completeness(rows),
        check_unrealistic_values(rows),
        check_reporting_silence(rows),
    ]
    return {
        "row_count": len(rows),
        "periods": expected_periods(rows),
        "district_count": len(known_districts(rows)),
        "checks": [
            {
                "check": r.check,
                "passed": r.passed,
                "finding_count": r.finding_count,
                "findings": [asdict(f) for f in r.findings],
            }
            for r in results
        ],
        "all_passed": all(r.passed for r in results),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run DQ checks on DHIS2 extract CSVs")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="Exit non-zero if any check reports findings (pipeline gate mode)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    rows = load_rows(args.input)
    if not rows:
        print(f"No CSV rows found under {args.input}", file=sys.stderr)
        return 2

    report = run_all_checks(rows)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"Loaded {report['row_count']} rows | {report['district_count']} districts | periods {report['periods']}")
    for check in report["checks"]:
        status = "PASS" if check["passed"] else "FINDINGS"
        print(f"[{status}] {check['check']}: {check['finding_count']} finding(s)")
        for finding in check["findings"][:5]:
            print(f"  - ({finding['severity']}) {finding['message']}")
        if check["finding_count"] > 5:
            print(f"  … {check['finding_count'] - 5} more (see {args.report})")

    print(f"Report written to {args.report}")

    if args.fail_on_findings and not report["all_passed"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
