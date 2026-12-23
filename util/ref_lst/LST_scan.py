import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import fsspec
import h5py
import numpy as np
import pandas as pd
import xarray as xr

##############################
# INTRODUCTION
# This script scans all MeteoSwiss LST input files (SDL and SOL) used by the VHI for implausible days at 11:00 UTC,
# e.g. 2016-10-16 to 2016-10-23 with a mean LST of about 50 °C instead of 11 °C.
#
# Only the 11:00 values are read over the network (the files are not compressed), no file is downloaded.
# For every day: mean and max LST at 11:00 over the LST grid (same formula as the VHI), the median of the month,
# the DOY reference p95, the file URLs and the file metadata (product version, creation date).
#
# A day is flagged as "implausible" if
# - its mean LST is more than max_above_month_median °C above the median of the daily means of its month, or
# - its mean LST is more than max_above_reference_p95 °C above the mean DOY reference p95, or
# - its max LST is more than max_above_month_max_median °C above the median of the daily max of its month
#   (defects that cover only part of the grid).
# Days with a max between check_above_month_max_median and max_above_month_max_median are flagged as "check".
# A day without values at 11:00 is flagged as "no data".
#
# Output in util/ref_lst/output/lst_scan/ (git-ignored):
# - LST_scan_all_days.csv: every day
# - LST_scan_flagged_days.csv: only the flagged days, with the SDL and SOL file links
#
# Usage (from the repository root):
#   python util/ref_lst/LST_scan.py

##############################
# SETTINGS
first_month = date(1991, 1, 1)
last_day = date.today() - timedelta(days=2)  # MeteoSwiss publishes day D on D+1
lst_hour = 11  # UTC, as in the VHI
emissivity = 0.98
boltzmann = 5.670374419e-8
max_above_month_median = 15  # °C, daily mean LST compared with the median of the daily means of the month
max_above_reference_p95 = 10  # °C, daily mean LST compared with the mean DOY reference p95
max_above_month_max_median = 20  # °C, daily max LST compared with the median of the daily max of the month
check_above_month_max_median = 15  # °C, between this and the value above: flagged as "check" (look at it)
parallel_downloads = 8
reference_name = "_MSG_ch02_2004-2020_7days_11am"  # DOY reference file name ending, as in step1_processor_vhi.py

REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # util/ref_lst/ -> repository
sys.path.insert(0, REPO_DIR)
import configuration as config  # noqa: E402

output_dir = os.path.join(REPO_DIR, "util", "ref_lst", "output", "lst_scan")
http = fsspec.filesystem("http")


##############################
# FUNCTIONS

def get_file_urls():
    """Return a list of (sdl_url, sol_url): monthly files until 2026-03, daily files from 2026-04."""
    base = config.PRODUCT_VHI["LST_current_data"]
    urls = []
    month = first_month
    while month <= last_day:
        y, m = month.year, month.month
        if y < 2004:
            folder, prefix, channel = "MFG1991-2005/", "mfg", "ch05h"
        elif y < 2024:
            folder, prefix, channel = "MSG2004-2023/", "msg", "ch02"
        elif y < 2026 or (y == 2026 and m < 4):
            folder, prefix, channel = "MSG2024-2026/", "msg", "ch02"
        else:
            break
        urls.append((f"{base}/{folder}{prefix}.SDL.H_{channel}.lonlat_{y}{m:02d}01000000.nc",
                     f"{base}/{folder}{prefix}.SOL.H_{channel}.lonlat_{y}{m:02d}01000000.nc"))
        month = date(y + (m == 12), m % 12 + 1, 1)
    day = date(2026, 4, 1)
    while day <= last_day:
        stamp = day.strftime("%Y%m%d")
        urls.append((f"{base}/msg.SDL.H_ch02.lonlat_{stamp}000000.nc", f"{base}/msg.SOL.H_ch02.lonlat_{stamp}000000.nc"))
        day += timedelta(days=1)
    return urls


def read_11am_values(url, variable):
    """Read only the 11:00 UTC fields of a file. Returns ({date: 2-D array}, file attributes) or (None, error text)."""
    try:
        with http.open(url, block_size=256 * 1024) as f:
            h = h5py.File(f, "r")
            seconds = h["time"][:]
            fill_value = h[variable].attrs.get("_FillValue", [None])[0]
            fields = {}
            for index, second in enumerate(seconds):
                moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=float(second))
                if moment.hour == lst_hour and moment.minute == 0:
                    field = h[variable][index].astype(np.float64)
                    if fill_value is not None:
                        field[field >= fill_value * 0.99] = np.nan
                    fields[moment.date()] = field
            attributes = {}
            for key in ["product_version", "date_created"]:
                value = h.attrs.get(key, "")
                attributes[key] = value.decode() if isinstance(value, bytes) else str(value)
            return fields, attributes
    except Exception as error:
        return None, str(error)[:200]


def scan_file_pair(urls):
    """Return a list of dicts, one per day of the file pair."""
    sdl_url, sol_url = urls
    sdl_fields, sdl_info = read_11am_values(sdl_url, "SDL")
    sol_fields, sol_info = read_11am_values(sol_url, "SOL")
    if sdl_fields is None or sol_fields is None:
        print(f"ERROR reading {sol_url}: {sdl_info if sdl_fields is None else sol_info}")
        return [{"date": None, "sdl_url": sdl_url, "sol_url": sol_url, "error": "file not readable"}]
    rows = []
    for day in sorted(set(sdl_fields) | set(sol_fields)):
        row = {"date": day, "sdl_url": sdl_url, "sol_url": sol_url,
               "product_version": sol_info["product_version"], "date_created": sol_info["date_created"]}
        if day in sdl_fields and day in sol_fields:
            lst = ((sol_fields[day] - (1 - emissivity) * sdl_fields[day]) / boltzmann / emissivity) ** 0.25 - 273.15
            if np.all(np.isnan(lst)):
                row["lst_mean"] = np.nan
                row["lst_max"] = np.nan
            else:
                row["lst_mean"] = float(np.nanmean(lst))
                row["lst_max"] = float(np.nanmax(lst))
        rows.append(row)
    return rows


def read_reference_p95():
    """Return {doy: mean p95 of the DOY reference} for DOY 1-366."""
    p95 = {}
    for doy in range(1, 367):
        path = f"{config.PRODUCT_VHI['LST_reference_data']}LST_statistics_DOY{doy:03d}{reference_name}.nc"
        with xr.open_dataset(path, engine="h5netcdf", storage_options={"anon": True}) as ds:
            p95[doy] = float(ds["LST_11am_p95"].mean())
    return p95


##############################
# MAIN
if __name__ == "__main__":
    os.makedirs(output_dir, exist_ok=True)

    # 1. Read the 11:00 values of all files (several files in parallel)
    file_urls = get_file_urls()
    print(f"Scanning {len(file_urls)} SDL/SOL file pairs ({first_month} to {last_day}) ...")
    all_rows = []
    with ThreadPoolExecutor(parallel_downloads) as pool:
        for number, rows in enumerate(pool.map(scan_file_pair, file_urls), start=1):
            all_rows.extend(rows)
            if number % 24 == 0:
                print(f"  {number} of {len(file_urls)} file pairs")
    table = pd.DataFrame(all_rows)

    # 2. Reference p95 per DOY
    print("Reading the DOY reference p95 ...")
    reference_p95 = read_reference_p95()

    # 3. Compare every day with its month and the reference
    days = table[table["date"].notna()].copy()
    days["date"] = pd.to_datetime(days["date"])
    days["month"] = days["date"].dt.strftime("%Y-%m")
    days["month_median"] = days.groupby("month")["lst_mean"].transform("median")
    days["above_month_median"] = days["lst_mean"] - days["month_median"]
    days["reference_p95"] = [reference_p95[d] for d in days["date"].dt.dayofyear]
    days["above_reference_p95"] = days["lst_mean"] - days["reference_p95"]
    # The max catches defects that cover only part of the grid (e.g. 2004-06-16 to 06-19: max 79 °C, mean 28-35 °C)
    days["month_max_median"] = days.groupby("month")["lst_max"].transform("median")
    days["max_above_month_max_median"] = days["lst_max"] - days["month_max_median"]
    flags = []
    for _, row in days.iterrows():
        if np.isnan(row["lst_mean"]):
            flags.append("no data")
        elif (row["above_month_median"] > max_above_month_median
              or row["above_reference_p95"] > max_above_reference_p95
              or row["max_above_month_max_median"] > max_above_month_max_median):
            flags.append("implausible")
        elif row["max_above_month_max_median"] > check_above_month_max_median:
            flags.append("check")
        else:
            flags.append("")
    days["flag"] = flags

    columns = ["date", "lst_mean", "lst_max", "month_median", "above_month_median", "reference_p95",
               "above_reference_p95", "month_max_median", "max_above_month_max_median", "flag",
               "product_version", "date_created", "sdl_url", "sol_url"]
    days = days[columns].round(2)
    days["date"] = days["date"].dt.strftime("%Y-%m-%d")
    days.to_csv(os.path.join(output_dir, "LST_scan_all_days.csv"), index=False)
    flagged = days[days["flag"] != ""]
    flagged.to_csv(os.path.join(output_dir, "LST_scan_flagged_days.csv"), index=False)

    # 4. Summary
    unreadable = table[table["date"].isna()]
    print(f"Days scanned: {len(days)}, implausible: {(days['flag'] == 'implausible').sum()}, "
          f"check: {(days['flag'] == 'check').sum()}, no data: {(days['flag'] == 'no data').sum()}, "
          f"unreadable files: {len(unreadable)}")
    for _, row in unreadable.iterrows():
        print(f"  not readable: {row['sol_url']}")
    print("Implausible and check days:")
    for _, row in flagged[flagged["flag"].isin(["implausible", "check"])].iterrows():
        print(f"  {row['date']}  {row['flag']:11s}  mean {row['lst_mean']:6.1f} (month median {row['month_median']:5.1f})"
              f"  max {row['lst_max']:5.1f} (month median {row['month_max_median']:5.1f})  ref p95 {row['reference_p95']:5.1f}")
    print(f"Written to {output_dir}")
