"""
Validate the content of a swisseo STAC product: compare its v200 collection
against the old v100 collection and check the v200 assets.

Supported products (choose with --product):
  ch.swisstopo.swisseo_s2-sr   (default)
  ch.swisstopo.swisseo_vhi

The collections checked are <product>_v100 and <product>_v200.

Three independent checks (run one or more):

  Step A  --compare
          List dates present in the v100 collection but missing in v200,
          then look up each missing date in tools/step0_empty_assets.csv
          (rows of the <product>_v200 collection) and print a summary.

  Step C  --list-missing
          Plain item-level diff: list the v100 items that have no v200
          item on the same date. No CSV cross-check.

  Step B  --check-assets
          For every v200 item in the time range, verify the asset count per
          file extension and check with a HEAD request (curl) that every
          listed asset file actually exists.
          Expected assets per item:
            s2-sr : 17 .tif + 1 .png + 1 .json                       = 19
            vhi   : 2 .csv + 2 .parquet + 2 .geojson + 2 .tif (COG)
                    + 1 .png + 1 .json                               = 10

All steps also write a CSV problem report (--report, default
stac_validation_report_<s2-sr|vhi>.csv) with one row per problem:
  date (YYYY-MM-DD), step (A/B/C), issue, item_id, detail
Step A rows  = dates missing in v200 and NOT explained by step0_empty_assets.csv
Step B rows  = items with wrong asset count OR a missing asset file
Step C rows  = v100 items with no v200 item on the same date

Design goal: minimal data transfer.
  - STAC item listing is paginated with limit=100 and a datetime filter so
    only the requested months are downloaded.
  - Asset existence is checked with `curl -sI` (HTTP HEAD) -> no file body
    is transferred, only headers.

Usage (run from the repo root):
  python util/util_validate_stac_collection.py --start 2024-01 --end 2024-12 --compare
  python util/util_validate_stac_collection.py --start 2025-01 --end 2025-06 --check-assets
  python util/util_validate_stac_collection.py --start 2025-01 --end 2025-06 --list-missing
  python util/util_validate_stac_collection.py --product ch.swisstopo.swisseo_vhi --start 2025-04 --end 2025-10 --compare --check-assets
  python util/util_validate_stac_collection.py --start 2024-01 --end 2025-12 --compare --check-assets --list-missing
"""

import argparse
import calendar
import csv
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests

STAC_BASE = "https://data.geo.admin.ch/api/stac/v0.9/collections"

PRODUCT_S2SR = "ch.swisstopo.swisseo_s2-sr"
PRODUCT_VHI = "ch.swisstopo.swisseo_vhi"

# Expected number of assets per v200 item, grouped by file extension.
EXPECTED_ASSETS = {
    PRODUCT_S2SR: {".tif": 17, ".png": 1, ".json": 1},
    PRODUCT_VHI: {".csv": 2, ".parquet": 2, ".geojson": 2, ".tif": 2,
                  ".png": 1, ".json": 1},
}

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CSV_PATH = os.path.join(_REPO_ROOT, "tools", "step0_empty_assets.csv")

PAGE_LIMIT = 100
HEAD_WORKERS = 16
REQUEST_TIMEOUT = 60


# --------------------------------------------------------------------------
# STAC helpers
# --------------------------------------------------------------------------
def month_range_to_datetime(start_month, end_month):
    """Turn '2024-01' / '2024-12' into a STAC datetime interval string."""
    start = datetime.strptime(start_month, "%Y-%m")
    end = datetime.strptime(end_month, "%Y-%m")
    last_day = calendar.monthrange(end.year, end.month)[1]
    start_iso = f"{start.year:04d}-{start.month:02d}-01T00:00:00Z"
    end_iso = f"{end.year:04d}-{end.month:02d}-{last_day:02d}T23:59:59Z"
    return f"{start_iso}/{end_iso}"


def fetch_items(collection, datetime_interval):
    """
    Download all items of a collection within the datetime interval.

    Returns a list of dicts: {"id", "date", "assets"} where
      - date is the acquisition date as 'YYYY-MM-DD'
      - assets is a dict {asset_key: href}
    """
    url = f"{STAC_BASE}/{collection}/items"
    params = {"limit": PAGE_LIMIT, "datetime": datetime_interval}
    session = requests.Session()
    session.headers.update({"Accept-Encoding": "gzip"})

    items = []
    while url:
        resp = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()

        for feature in data.get("features", []):
            date_str = feature.get("properties", {}).get("datetime", "")
            date_only = date_str[:10] if date_str else ""
            assets = {
                key: asset.get("href", "")
                for key, asset in feature.get("assets", {}).items()
            }
            items.append(
                {"id": feature.get("id", ""), "date": date_only, "assets": assets}
            )

        # follow pagination
        url = None
        params = None  # the "next" href already carries the cursor
        for link in data.get("links", []):
            if link.get("rel") == "next":
                url = link.get("href")
                break

    return items


# --------------------------------------------------------------------------
# Step A: compare v100 vs v200
# --------------------------------------------------------------------------
def load_csv_remarks(collection):
    """Return {date: remark} from step0_empty_assets.csv for one collection."""
    remarks = {}
    if not os.path.exists(CSV_PATH):
        print(f"WARNING: {CSV_PATH} not found")
        return remarks
    with open(CSV_PATH, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if (row.get("collection") or "").strip() == collection:
                remarks[row.get("date", "").strip()] = (row.get("remark") or "").strip()
    return remarks


def run_list_missing(collection_v100, collection_v200, datetime_interval):
    """Plain item-level diff: which v100 items have no v200 item on the same date."""
    print("=" * 70)
    print(f"STEP C - plain list: items in {collection_v100}")
    print(f"         but NOT in {collection_v200} (by date)")
    print("=" * 70)

    v100 = fetch_items(collection_v100, datetime_interval)
    v200 = fetch_items(collection_v200, datetime_interval)
    dates_v200 = {it["date"] for it in v200 if it["date"]}

    missing_items = sorted(
        (it for it in v100 if it["date"] and it["date"] not in dates_v200),
        key=lambda it: it["date"],
    )

    print(f"v100 items: {len(v100)}   v200 items: {len(v200)}")
    print(f"v100 items with no v200 counterpart: {len(missing_items)}\n")
    print(f"{'date':<12} v100 item id")
    print("-" * 70)
    for it in missing_items:
        print(f"{it['date']:<12} {it['id']}")
    print()

    return [
        {"date": it["date"], "step": "C", "issue": "in v100 but not in v200",
         "item_id": it["id"], "detail": ""}
        for it in missing_items
    ]


def run_compare(collection_v100, collection_v200, datetime_interval):
    print("=" * 70)
    print(f"STEP A - items in {collection_v100}")
    print(f"         but NOT in {collection_v200}")
    print("=" * 70)

    v100 = fetch_items(collection_v100, datetime_interval)
    v200 = fetch_items(collection_v200, datetime_interval)

    dates_v100 = sorted({it["date"] for it in v100 if it["date"]})
    dates_v200 = {it["date"] for it in v200 if it["date"]}

    print(f"v100 items in range: {len(v100)}  ({len(dates_v100)} distinct dates)")
    print(f"v200 items in range: {len(v200)}  ({len(dates_v200)} distinct dates)")

    missing = [d for d in dates_v100 if d not in dates_v200]
    remarks = load_csv_remarks(collection_v200)
    print(f"Rows for {collection_v200} in step0_empty_assets.csv: {len(remarks)}")

    print(f"\nMissing dates: {len(missing)}\n")
    explained, unexplained = 0, []
    print(f"{'date':<12} {'in CSV?':<9} remark")
    print("-" * 70)
    for d in missing:
        if d in remarks:
            explained += 1
            print(f"{d:<12} {'yes':<9} {remarks[d]}")
        else:
            unexplained.append(d)
            print(f"{d:<12} {'NO':<9} <-- not tracked in step0_empty_assets.csv")

    print("\n" + "-" * 70)
    print("SUMMARY (Step A)")
    print("-" * 70)
    print(f"  total dates missing in v200 : {len(missing)}")
    print(f"  explained by CSV            : {explained}")
    print(f"  NOT explained by CSV        : {len(unexplained)}")
    if unexplained:
        print("\n  Dates needing attention (missing AND not in CSV):")
        for d in unexplained:
            print(f"    - {d}")
    else:
        print("\n  All missing dates are accounted for in step0_empty_assets.csv.")
    print()

    report_rows = [
        {"date": d, "step": "A", "issue": "missing in v200, not in step0_empty_assets.csv",
         "item_id": "", "detail": "present in v100"}
        for d in unexplained
    ]
    return report_rows


# --------------------------------------------------------------------------
# Step B: asset integrity of v200
# --------------------------------------------------------------------------
def head_exists(url):
    """Return (url, http_status_int_or_0). Uses curl HEAD -> no body transfer."""
    try:
        out = subprocess.run(
            ["curl", "-sI", "-o", "/dev/null", "-w", "%{http_code}",
             "--max-time", "30", url],
            capture_output=True, text=True, timeout=40,
        )
        code = out.stdout.strip()
        return url, int(code) if code.isdigit() else 0
    except Exception:
        return url, 0


def count_assets_by_extension(asset_keys, expected):
    """
    Count asset keys per file extension.

    Returns a dict like {".tif": 17, ".png": 1, ".json": 1, "other": 0}.
    Extensions not listed in `expected` are counted as "other".
    """
    counts = {ext: 0 for ext in expected}
    counts["other"] = 0
    for key in asset_keys:
        ext = os.path.splitext(key)[1].lower()
        if ext in counts:
            counts[ext] += 1
        else:
            counts["other"] += 1
    return counts


def format_counts(counts):
    """Turn {".tif": 17, "other": 0} into 'tif=17 other=0'."""
    return " ".join(f"{ext.lstrip('.')}={n}" for ext, n in counts.items())


def run_check_assets(collection_v200, expected, datetime_interval):
    expected_total = sum(expected.values())
    expected_text = " + ".join(f"{n} {ext}" for ext, n in expected.items())

    print("=" * 70)
    print(f"STEP B - asset integrity of {collection_v200}")
    print("=" * 70)

    items = fetch_items(collection_v200, datetime_interval)
    print(f"v200 items in range: {len(items)}")
    print(f"Expected per item: {expected_text} = {expected_total} assets\n")

    count_problems = []   # items with wrong asset count
    all_asset_urls = []   # (item_id, asset_key, url) for existence check
    id_to_date = {it["id"]: it["date"] for it in items}

    for it in items:
        counts = count_assets_by_extension(it["assets"].keys(), expected)
        is_ok = counts["other"] == 0 and all(
            counts[ext] == n for ext, n in expected.items()
        )
        if not is_ok:
            count_problems.append({
                "id": it["id"], "date": it["date"],
                "total": len(it["assets"]), "counts": counts,
            })
        for key, url in it["assets"].items():
            all_asset_urls.append((it["id"], key, url))

    # ---- existence check (parallel HEAD) ----
    print(f"Checking existence of {len(all_asset_urls)} asset files with HTTP HEAD ...")
    missing_files = []
    url_to_meta = {url: (iid, key) for iid, key, url in all_asset_urls}
    with ThreadPoolExecutor(max_workers=HEAD_WORKERS) as pool:
        futures = [pool.submit(head_exists, url) for _, _, url in all_asset_urls]
        done = 0
        for fut in as_completed(futures):
            url, status = fut.result()
            done += 1
            if done % 200 == 0:
                print(f"  ... {done}/{len(all_asset_urls)}")
            if status != 200:
                iid, key = url_to_meta[url]
                missing_files.append((iid, key, url, status))

    # items that have at least one missing asset
    items_with_missing = sorted({m[0] for m in missing_files})

    # ---- report ----
    print("\n" + "-" * 70)
    print("SUMMARY (Step B)")
    print("-" * 70)
    print(f"  items checked                     : {len(items)}")
    print(f"  items with wrong asset COUNT      : {len(count_problems)}")
    print(f"  asset files listed                : {len(all_asset_urls)}")
    print(f"  asset files MISSING (HEAD != 200) : {len(missing_files)}")
    print(f"  items with >=1 missing asset file : {len(items_with_missing)}")

    if count_problems:
        print("\n  Items with wrong asset count:")
        for cp in count_problems:
            print(f"    - {cp['id']} ({cp['date']}): {cp['total']} assets "
                  f"[{format_counts(cp['counts'])}]")

    if missing_files:
        print("\n  Assets listed but NOT existing:")
        for iid, key, url, status in sorted(missing_files):
            print(f"    - [{status}] {iid}  {key}")
            print(f"            {url}")

    if items_with_missing:
        print("\n  Items missing one or more asset files:")
        for iid in items_with_missing:
            n = sum(1 for m in missing_files if m[0] == iid)
            print(f"    - {iid}  ({n} missing)")

    if not count_problems and not missing_files:
        print("\n  All items complete, all asset files exist.")
    print()

    report_rows = []
    for cp in count_problems:
        report_rows.append({
            "date": id_to_date.get(cp["id"], ""), "step": "B",
            "issue": "wrong asset count", "item_id": cp["id"],
            "detail": f"total={cp['total']} {format_counts(cp['counts'])}",
        })
    for iid, key, url, status in sorted(missing_files):
        report_rows.append({
            "date": id_to_date.get(iid, ""), "step": "B",
            "issue": "missing asset", "item_id": iid,
            "detail": f"[{status}] {key}",
        })
    return report_rows


# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--product", default=PRODUCT_S2SR,
                        choices=[PRODUCT_S2SR, PRODUCT_VHI],
                        help=f"product to check (default: {PRODUCT_S2SR}); "
                             "compares <product>_v100 against <product>_v200")
    parser.add_argument("--start", required=True, help="start month, format YYYY-MM")
    parser.add_argument("--end", required=True, help="end month, format YYYY-MM")
    parser.add_argument("--compare", action="store_true",
                        help="Step A: list v100 dates missing in v200, cross-check CSV")
    parser.add_argument("--check-assets", action="store_true",
                        help="Step B: verify v200 asset counts and file existence")
    parser.add_argument("--list-missing", action="store_true",
                        help="Step C: plain list of items in v100 but not in v200 (no CSV cross-check)")
    parser.add_argument("--report", default=None,
                        help="path of the CSV problem report to write "
                             "(default: stac_validation_report_<s2-sr|vhi>.csv)")
    args = parser.parse_args()

    if not (args.compare or args.check_assets or args.list_missing):
        parser.error("choose at least one of --compare / --check-assets / --list-missing")

    try:
        interval = month_range_to_datetime(args.start, args.end)
    except ValueError:
        parser.error("--start and --end must be YYYY-MM")

    collection_v100 = f"{args.product}_v100"
    collection_v200 = f"{args.product}_v200"
    expected = EXPECTED_ASSETS[args.product]

    report_path = args.report
    if report_path is None:
        short_name = args.product.replace("ch.swisstopo.swisseo_", "")
        report_path = f"stac_validation_report_{short_name}.csv"

    print(f"Product   : {args.product}")
    print(f"Old       : {collection_v100}")
    print(f"New       : {collection_v200}")
    print(f"Time range: {interval}\n")

    report_rows = []
    if args.list_missing:
        report_rows += run_list_missing(collection_v100, collection_v200, interval)
    if args.compare:
        report_rows += run_compare(collection_v100, collection_v200, interval)
    if args.check_assets:
        report_rows += run_check_assets(collection_v200, expected, interval)

    report_rows.sort(key=lambda r: (r["date"], r["step"], r["item_id"]))
    with open(report_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["date", "step", "issue", "item_id", "detail"])
        writer.writeheader()
        writer.writerows(report_rows)

    print("=" * 70)
    print(f"CSV problem report written: {report_path}  ({len(report_rows)} rows)")
    print("=" * 70)


if __name__ == "__main__":
    sys.exit(main())
