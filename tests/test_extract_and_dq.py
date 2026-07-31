"""Unit tests for extract helpers and DQ checks (no live DHIS2 calls)."""

from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "task1"))
sys.path.insert(0, str(REPO_ROOT / "task3"))

from extract import (  # noqa: E402
    ResolvedIndicator,
    month_periods,
    morbidity_new_members,
    parse_analytics_rows,
    partition_dir,
    write_partition_atomic,
)
from dq_checks import (  # noqa: E402
    check_reporting_silence,
    check_temporal_completeness,
    check_unrealistic_values,
)


def test_month_periods_inclusive():
    assert month_periods("2025-01", "2025-03") == ["202501", "202502", "202503"]
    assert month_periods("2025-11", "2026-01") == ["202511", "202512", "202601"]


def test_partition_dir_layout(tmp_path: Path):
    assert partition_dir(tmp_path, "202507") == tmp_path / "2025" / "07"


def test_morbidity_new_members_filters_followups():
    members = [
        {"id": "1", "name": "Diarrhoea without severe dehydration new"},
        {"id": "2", "name": "Diarrhoea without severe dehydration follow-up"},
        {"id": "3", "name": "Malaria referrals"},
        {"id": "4", "name": "Burns new"},
    ]
    selected = morbidity_new_members(members)
    assert {m["id"] for m in selected} == {"1", "4"}


def test_parse_analytics_single_indicator():
    indicator = ResolvedIndicator(
        key="anc_1st_visit",
        label="ANC",
        data_element_ids=["fbfJHSPpUQD"],
        data_element_names={"fbfJHSPpUQD": "ANC 1st visit"},
        aggregation="single",
        notes="",
    )
    payload = {
        "metaData": {
            "items": {
                "O6uvpzGd5pu": {"name": "Bo"},
                "fbfJHSPpUQD": {"name": "ANC 1st visit"},
            }
        },
        "rows": [["fbfJHSPpUQD", "202501", "O6uvpzGd5pu", "123"]],
    }
    rows = parse_analytics_rows(payload, indicator, "2026-01-01T00:00:00Z")
    assert len(rows) == 1
    assert rows[0]["indicator_key"] == "anc_1st_visit"
    assert rows[0]["org_unit_name"] == "Bo"
    assert rows[0]["value"] == "123"


def test_parse_analytics_sum_morbidity_proxy():
    indicator = ResolvedIndicator(
        key="opd_attendance",
        label="OPD",
        data_element_ids=["A", "B"],
        data_element_names={"A": "Burns new", "B": "Anaemia new"},
        aggregation="sum_morbidity_new",
        notes="",
    )
    payload = {
        "metaData": {"items": {"OU1": {"name": "Bo"}}},
        "rows": [
            ["A", "202501", "OU1", "10"],
            ["B", "202501", "OU1", "5"],
        ],
    }
    rows = parse_analytics_rows(payload, indicator, "2026-01-01T00:00:00Z")
    assert len(rows) == 1
    assert rows[0]["data_element_id"] == "OPD_PROXY_MORBIDITY_NEW"
    assert rows[0]["value"] == "15"


def test_write_partition_atomic(tmp_path: Path):
    path = tmp_path / "2025" / "01" / "data_values.csv"
    write_partition_atomic(
        path,
        [
            {
                "period": "202501",
                "org_unit_id": "OU1",
                "org_unit_name": "Bo",
                "data_element_id": "DE1",
                "data_element_name": "ANC 1st visit",
                "indicator_key": "anc_1st_visit",
                "value": "10",
                "extracted_at": "2026-01-01T00:00:00Z",
            }
        ],
    )
    with path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert rows[0]["org_unit_name"] == "Bo"
    assert not list(tmp_path.glob("**/.tmp_*"))


def _row(indicator: str, ou: str, period: str, value: float, name: str = "Bo"):
    return {
        "period": period,
        "org_unit_id": ou,
        "org_unit_name": name,
        "data_element_id": "DE",
        "data_element_name": "DE",
        "indicator_key": indicator,
        "value": value,
    }


def test_temporal_completeness_detects_gap():
    rows = [
        _row("anc_1st_visit", "OU1", "202501", 10),
        _row("malaria_confirmed_cases", "OU1", "202501", 10),
        _row("fully_immunised_under_1", "OU1", "202501", 10),
        _row("opd_attendance", "OU1", "202501", 10),
        # 202502 missing for anc
        _row("malaria_confirmed_cases", "OU1", "202502", 10),
        _row("fully_immunised_under_1", "OU1", "202502", 10),
        _row("opd_attendance", "OU1", "202502", 10),
    ]
    result = check_temporal_completeness(rows)
    assert result.passed is False
    assert any("anc_1st_visit" in f.message for f in result.findings)


def test_unrealistic_values_iqr():
    # Varied baseline + extreme spike (IQR must be non-zero)
    baseline = [90, 95, 100, 105, 110, 115, 120, 125]
    rows = [
        _row("anc_1st_visit", "OU1", f"2025{m:02d}", float(v))
        for m, v in enumerate(baseline, start=1)
    ]
    rows.append(_row("anc_1st_visit", "OU1", "202509", 5000.0))
    result = check_unrealistic_values(rows)
    assert result.passed is False
    assert result.finding_count >= 1


def test_reporting_silence_consecutive_months():
    rows = []
    for period in ["202501", "202502", "202503", "202504"]:
        for ind in [
            "malaria_confirmed_cases",
            "anc_1st_visit",
            "fully_immunised_under_1",
            "opd_attendance",
        ]:
            rows.append(_row(ind, "OU1", period, 1.0, "Active"))
    # OU2 only present in first two months
    for period in ["202501", "202502"]:
        for ind in [
            "malaria_confirmed_cases",
            "anc_1st_visit",
            "fully_immunised_under_1",
            "opd_attendance",
        ]:
            rows.append(_row(ind, "OU2", period, 1.0, "SilentLater"))

    result = check_reporting_silence(rows)
    assert result.passed is False
    assert any("consecutive" in f.message for f in result.findings)
