"""
Reprocess VHI (only VHI, not S2-SR) for the dates listed in a validation report.

Input is the CSV written by util_validate_stac_collection.py with
--product ch.swisstopo.swisseo_vhi, e.g. stac_validation_report_vhi.csv.
All distinct values of its 'date' column are reprocessed.

Why a separate script and not satromo_processor.py --force-vhi?
  satromo_processor.py runs step0 first. For a target date whose S2-SR is
  marked 'Tile upload incomplete', step0 first tries to generate the S2-SR
  again (download tiles). This script skips step0 and calls
  step1_processor_vhi.process_product_vhi() directly, exactly like
  satromo_processor.py does after step0. The VHI processor itself searches
  all S2-SR items in its time window, so it does not need S2-SR on the
  target date.

By default a date is skipped if the VHI v200 item already exists in STAC.
Use --force to reprocess it anyway.

Usage (run from the repo root):
  python util/util_reprocess_vhi_from_report.py stac_validation_report_vhi.csv --config prod_config.py --dry-run
  python util/util_reprocess_vhi_from_report.py stac_validation_report_vhi.csv --config prod_config.py
  python util/util_reprocess_vhi_from_report.py stac_validation_report_vhi.csv --config prod_config.py --force
"""

import argparse
import csv
import os
import sys
from datetime import datetime

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_dates_from_report(report_path):
    """Return the sorted list of distinct dates (YYYY-MM-DD) in the report."""
    dates = set()
    with open(report_path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            date_str = (row.get("date") or "").strip()
            if not date_str:
                continue
            # Check the format, so a wrong file stops here and not in the middle of processing
            datetime.strptime(date_str, "%Y-%m-%d")
            dates.add(date_str)
    return sorted(dates)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("report", help="CSV report from util_validate_stac_collection.py (VHI)")
    parser.add_argument("--config", required=True,
                        help="configuration file, e.g. prod_config.py or dev_config.py")
    parser.add_argument("--force", action="store_true",
                        help="reprocess also dates where the VHI v200 item already exists")
    parser.add_argument("--dry-run", action="store_true",
                        help="only list the dates and whether VHI exists, do not process")
    args = parser.parse_args()

    report_path = os.path.abspath(args.report)
    dates = read_dates_from_report(report_path)
    print(f"Report : {report_path}")
    print(f"Dates  : {len(dates)}")
    if not dates:
        print("Nothing to do.")
        return 0

    # The configuration module reads the config file name from sys.argv[1].
    # It must be set BEFORE the first 'import configuration' (also indirect imports).
    sys.argv = [sys.argv[0], args.config]

    # The VHI processor uses relative paths (assets/, local_assets/) and writes
    # its output files to the current directory: run from the repo root.
    os.chdir(_REPO_ROOT)
    sys.path.insert(0, _REPO_ROOT)

    import configuration as config
    from main_functions import main_utils
    from step1_processors import step1_processor_vhi

    main_utils.determine_run_type()

    # Same values as satromo_processor.py uses for PRODUCT_VHI
    s2_sr_collection = config.PRODUCT_VHI['step0_collection']   # passed as 'collection_ready'
    vhi_collection = config.PRODUCT_VHI['step1_collection']
    api_path = getattr(config, 'STAC_FSDI_API')
    stac_catalog_url, vhi_collection_id = main_utils.extract_collection_id_from_url(vhi_collection, api_path)

    print(f"Config : {args.config}")
    print(f"VHI    : {vhi_collection_id}")
    print(f"Force  : {args.force}   Dry run: {args.dry_run}\n")

    done = []
    skipped = []
    failed = []

    for number, date_str in enumerate(dates, start=1):
        print("=" * 70)
        print(f"[{number}/{len(dates)}] {date_str}")
        print("=" * 70)

        date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
        existing_items = main_utils.get_stac_items_for_date(stac_catalog_url, vhi_collection_id, date_obj)

        if existing_items and not args.force:
            print(f"VHI already exists for {date_str}: skipping (use --force to reprocess).")
            skipped.append(date_str)
            continue

        if args.dry_run:
            state = "exists, would reprocess (--force)" if existing_items else "missing, would process"
            print(f"Dry run: VHI {state}.")
            continue

        try:
            result = step1_processor_vhi.process_product_vhi(date_str, s2_sr_collection)
            print(f"Result: {result}")
            done.append(date_str)
        except Exception as error:
            # Go on with the next date, list the failures at the end
            print(f"FAILED {date_str}: {error}")
            failed.append((date_str, str(error)))

    print("\n" + "=" * 70)
    print("SUMMARY")
    print("=" * 70)
    print(f"  dates in report : {len(dates)}")
    print(f"  processed       : {len(done)}")
    print(f"  skipped (exist) : {len(skipped)}")
    print(f"  failed          : {len(failed)}")
    for date_str, error in failed:
        print(f"    - {date_str}: {error}")
    print("\nNote: 'processed' also includes dates where the VHI processor wrote")
    print("'LST missing' or 'No S2-SR scene in time window' instead of a VHI.")
    print("Run util_validate_stac_collection.py again to check the result.")

    if failed:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
