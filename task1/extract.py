#!/usr/bin/env python3
"""
Task 1 — Extract aggregated DHIS2 analytics for HIC assignment indicators.

Authenticates against the DHIS2 REST API, resolves data elements from
config/indicators.yaml (with documented fallbacks), pulls monthly district-level
values, and writes CSV partitions under sample_output/YYYY/MM/.

Usage:
    python task1/extract.py --start 2025-01 --end 2025-12
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin

import requests
import yaml
from dotenv import load_dotenv

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = REPO_ROOT / "config" / "indicators.yaml"
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "sample_output"

CSV_COLUMNS = [
    "period",
    "org_unit_id",
    "org_unit_name",
    "data_element_id",
    "data_element_name",
    "indicator_key",
    "value",
    "extracted_at",
]

LOG = logging.getLogger("dhis2.extract")


# ---------------------------------------------------------------------------
# DHIS2 HTTP client
# ---------------------------------------------------------------------------


class DHIS2Client:
    """Thin, resilient wrapper around the DHIS2 Web API."""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: float = 60.0,
        max_retries: int = 5,
        backoff_seconds: float = 1.5,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.session = requests.Session()
        self.session.auth = (username, password)
        self.session.headers.update({"Accept": "application/json"})

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = urljoin(self.base_url, path.lstrip("/"))
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            try:
                response = self.session.get(url, params=params, timeout=self.timeout)
                if response.status_code in {429, 500, 502, 503, 504}:
                    raise requests.HTTPError(
                        f"Retryable status {response.status_code}",
                        response=response,
                    )
                response.raise_for_status()
                return response.json()
            except (requests.RequestException, ValueError) as exc:
                last_error = exc
                if attempt == self.max_retries:
                    break
                sleep_for = self.backoff_seconds * (2 ** (attempt - 1))
                LOG.warning(
                    "Request failed (%s). Retry %s/%s in %.1fs — %s",
                    type(exc).__name__,
                    attempt,
                    self.max_retries,
                    sleep_for,
                    url,
                )
                time.sleep(sleep_for)

        raise RuntimeError(f"DHIS2 request failed after {self.max_retries} attempts: {url}") from last_error

    def search_data_elements(self, term: str, page_size: int = 50) -> list[dict[str, str]]:
        payload = self.get_json(
            "/api/dataElements",
            params={
                "filter": f"name:ilike:{term}",
                "fields": "id,name",
                "pageSize": page_size,
                "paging": "true",
            },
        )
        return payload.get("dataElements", [])

    def get_data_element(self, data_element_id: str) -> dict[str, str]:
        return self.get_json(
            f"/api/dataElements/{data_element_id}",
            params={"fields": "id,name"},
        )

    def get_data_element_group_members(self, group_name: str) -> list[dict[str, str]]:
        payload = self.get_json(
            "/api/dataElementGroups",
            params={
                "filter": f"name:eq:{group_name}",
                "fields": "id,name,dataElements[id,name]",
                "paging": "false",
            },
        )
        groups = payload.get("dataElementGroups", [])
        if not groups:
            raise ValueError(f"Data element group not found: {group_name}")
        return groups[0].get("dataElements", [])

    def analytics(
        self,
        data_element_ids: Iterable[str],
        period: str,
        org_unit_level: int,
    ) -> dict[str, Any]:
        dx = ";".join(data_element_ids)
        return self.get_json(
            "/api/analytics",
            params={
                "dimension": [
                    f"dx:{dx}",
                    f"pe:{period}",
                    f"ou:LEVEL-{org_unit_level}",
                ],
                "displayProperty": "NAME",
                "skipMeta": "false",
                "includeMetadataDetails": "true",
            },
        )


# ---------------------------------------------------------------------------
# Indicator resolution
# ---------------------------------------------------------------------------


@dataclass
class ResolvedIndicator:
    key: str
    label: str
    data_element_ids: list[str]
    data_element_names: dict[str, str]
    aggregation: str
    notes: str


def load_config(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def morbidity_new_members(members: list[dict[str, str]]) -> list[dict[str, str]]:
    """Keep Morbidity DEs that represent new cases (exclude follow-up / referral)."""
    selected: list[dict[str, str]] = []
    for member in members:
        name = member.get("name", "")
        low = name.lower()
        if any(token in low for token in ("follow", "f-up", "referral")):
            continue
        if low.rstrip().endswith("new"):
            selected.append(member)
    return selected


def resolve_indicators(client: DHIS2Client, config: dict[str, Any]) -> list[ResolvedIndicator]:
    resolved: list[ResolvedIndicator] = []

    for item in config["indicators"]:
        key = item["key"]
        aggregation = item.get("aggregation", "single")
        notes = (item.get("notes") or "").strip()
        names: dict[str, str] = {}
        ids: list[str] = []

        if aggregation == "sum_morbidity_new":
            group_name = item.get("morbidity_group_name", "Morbidity")
            members = morbidity_new_members(client.get_data_element_group_members(group_name))
            ids = [m["id"] for m in members]
            names = {m["id"]: m["name"] for m in members}
            LOG.info(
                "Resolved %s via morbidity proxy: %s data elements from group '%s'",
                key,
                len(ids),
                group_name,
            )
        else:
            preferred = list(item.get("preferred_ids") or [])
            if preferred:
                # Log discovery hits for transparency (Annex A search terms)
                for term in item.get("search_terms") or []:
                    hits = client.search_data_elements(term)
                    LOG.info("Search '%s' for %s returned %s hit(s)", term, key, len(hits))
                for de_id in preferred:
                    meta = client.get_data_element(de_id)
                    names[de_id] = meta.get("name", de_id)
                ids = preferred
            else:
                # Dynamic discovery only
                for term in item.get("search_terms") or []:
                    for match in client.search_data_elements(term):
                        if match["id"] not in names:
                            names[match["id"]] = match["name"]
                            ids.append(match["id"])

            LOG.info(
                "Resolved %s -> %s (%s)",
                key,
                ids,
                [names.get(i, i) for i in ids],
            )
            if notes:
                LOG.info("Mapping note [%s]: %s", key, notes)

        if not ids:
            raise RuntimeError(f"No data elements resolved for indicator '{key}'")

        resolved.append(
            ResolvedIndicator(
                key=key,
                label=item.get("label", key),
                data_element_ids=ids,
                data_element_names=names,
                aggregation=aggregation,
                notes=notes,
            )
        )

    return resolved


# ---------------------------------------------------------------------------
# Period helpers & CSV writers
# ---------------------------------------------------------------------------


def month_periods(start: str, end: str) -> list[str]:
    """Return DHIS2 monthly periods YYYYMM from inclusive YYYY-MM bounds."""
    start_year, start_month = map(int, start.split("-"))
    end_year, end_month = map(int, end.split("-"))

    periods: list[str] = []
    year, month = start_year, start_month
    while (year, month) <= (end_year, end_month):
        periods.append(f"{year}{month:02d}")
        month += 1
        if month > 12:
            month = 1
            year += 1
    return periods


def partition_dir(output_root: Path, period: str) -> Path:
    year, month = period[:4], period[4:6]
    return output_root / year / month


def write_partition_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        dir=path.parent,
        delete=False,
        prefix=".tmp_",
        suffix=".csv",
    ) as tmp:
        writer = csv.DictWriter(tmp, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
        tmp_name = tmp.name
    os.replace(tmp_name, path)


def parse_analytics_rows(
    payload: dict[str, Any],
    indicator: ResolvedIndicator,
    extracted_at: str,
) -> list[dict[str, Any]]:
    meta = payload.get("metaData", {}).get("items", {})
    rows_out: list[dict[str, Any]] = []

    if indicator.aggregation == "sum_morbidity_new":
        # Aggregate component DEs into one OPD proxy value per ou/period
        totals: dict[tuple[str, str], float] = {}
        ou_names: dict[str, str] = {}
        for row in payload.get("rows", []):
            # analytics columns: dx, pe, ou, value
            dx_id, period, ou_id, value = row[0], row[1], row[2], float(row[3])
            key = (period, ou_id)
            totals[key] = totals.get(key, 0.0) + value
            ou_names[ou_id] = meta.get(ou_id, {}).get("name", ou_id)

        composite_id = "OPD_PROXY_MORBIDITY_NEW"
        composite_name = "OPD Attendance proxy (sum of Morbidity 'new' cases)"
        for (period, ou_id), value in sorted(totals.items()):
            rows_out.append(
                {
                    "period": period,
                    "org_unit_id": ou_id,
                    "org_unit_name": ou_names.get(ou_id, ou_id),
                    "data_element_id": composite_id,
                    "data_element_name": composite_name,
                    "indicator_key": indicator.key,
                    "value": f"{value:.4f}".rstrip("0").rstrip("."),
                    "extracted_at": extracted_at,
                }
            )
        return rows_out

    for row in payload.get("rows", []):
        dx_id, period, ou_id, value = row[0], row[1], row[2], row[3]
        rows_out.append(
            {
                "period": period,
                "org_unit_id": ou_id,
                "org_unit_name": meta.get(ou_id, {}).get("name", ou_id),
                "data_element_id": dx_id,
                "data_element_name": indicator.data_element_names.get(
                    dx_id, meta.get(dx_id, {}).get("name", dx_id)
                ),
                "indicator_key": indicator.key,
                "value": value,
                "extracted_at": extracted_at,
            }
        )
    return rows_out


# ---------------------------------------------------------------------------
# Extraction orchestration
# ---------------------------------------------------------------------------


def extract_period(
    client: DHIS2Client,
    indicators: list[ResolvedIndicator],
    period: str,
    org_unit_level: int,
    extracted_at: str,
) -> list[dict[str, Any]]:
    all_rows: list[dict[str, Any]] = []
    for indicator in indicators:
        LOG.info("Fetching %s for period %s (%s DEs)", indicator.key, period, len(indicator.data_element_ids))
        # Analytics URL length: batch large ID lists
        batch_size = 40
        if indicator.aggregation == "sum_morbidity_new" and len(indicator.data_element_ids) > batch_size:
            # Fetch in batches then merge via parse (sum path)
            merged_rows: list[list[str]] = []
            meta_items: dict[str, Any] = {}
            for i in range(0, len(indicator.data_element_ids), batch_size):
                batch = indicator.data_element_ids[i : i + batch_size]
                payload = client.analytics(batch, period, org_unit_level)
                meta_items.update(payload.get("metaData", {}).get("items", {}))
                merged_rows.extend(payload.get("rows", []))
            payload = {"metaData": {"items": meta_items}, "rows": merged_rows}
        else:
            payload = client.analytics(indicator.data_element_ids, period, org_unit_level)

        rows = parse_analytics_rows(payload, indicator, extracted_at)
        LOG.info("  -> %s rows for %s / %s", len(rows), indicator.key, period)
        all_rows.extend(rows)
    return all_rows


def run_extract(
    start: str,
    end: str,
    config_path: Path,
    output_root: Path,
) -> None:
    load_dotenv(REPO_ROOT / ".env")
    load_dotenv()  # also allow process env / cwd .env

    base_url = os.getenv("DHIS2_BASE_URL", "https://play.im.dhis2.org/dev")
    username = os.getenv("DHIS2_USERNAME", "admin")
    password = os.getenv("DHIS2_PASSWORD", "district")

    config = load_config(config_path)
    org_unit_level = int(config.get("dhis2", {}).get("org_unit_level", 2))
    periods = month_periods(start, end)
    extracted_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    client = DHIS2Client(base_url, username, password)
    LOG.info("Connected target: %s (org unit level %s)", base_url, org_unit_level)

    # Smoke check
    info = client.get_json("/api/system/info")
    LOG.info(
        "DHIS2 system: %s | version %s",
        info.get("systemName"),
        info.get("version"),
    )

    indicators = resolve_indicators(client, config)
    total_rows = 0

    for period in periods:
        rows = extract_period(client, indicators, period, org_unit_level, extracted_at)
        # Stable sort for reproducible diffs
        rows.sort(key=lambda r: (r["indicator_key"], r["org_unit_id"], r["data_element_id"]))
        out_path = partition_dir(output_root, period) / "data_values.csv"
        write_partition_atomic(out_path, rows)
        LOG.info("Wrote %s (%s rows)", out_path.relative_to(REPO_ROOT), len(rows))
        total_rows += len(rows)

    LOG.info("Extraction complete: %s periods, %s total rows -> %s", len(periods), total_rows, output_root)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extract DHIS2 analytics to partitioned CSV")
    parser.add_argument("--start", default=None, help="Start month YYYY-MM (default from config)")
    parser.add_argument("--end", default=None, help="End month YYYY-MM (default from config)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="Path to indicators.yaml")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output root directory")
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s — %(message)s",
    )

    config = load_config(args.config)
    start = args.start or config.get("dhis2", {}).get("default_start", "2025-01")
    end = args.end or config.get("dhis2", {}).get("default_end", "2025-12")

    try:
        run_extract(start=start, end=end, config_path=args.config, output_root=args.output)
    except Exception:
        LOG.exception("Extraction failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
