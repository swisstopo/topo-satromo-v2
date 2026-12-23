import os
import sys
import calendar

import matplotlib
matplotlib.use("Agg")  # write PNG files only, no window
import matplotlib.pyplot as plt
import numpy as np
import rasterio
import requests
import xarray as xr
from rasterio.transform import from_origin

##############################
# INTRODUCTION
# This script shows the MeteoSwiss land surface temperature (LST) of one month at 11:00 UTC, the hour used by the VHI,
# to find implausible LST input (e.g. October 2016: about 50 °C instead of 11 °C for 8 days).
#
# For every day of the month:
# - mean and max LST at 11:00 over the LST grid (Switzerland and surroundings), from SDL and SOL with the same formula
#   as the VHI (step1_processors/step1_processor_vhi.py)
# - mean of the DOY reference p05 and p95 (LST_reference_data of PRODUCT_VHI), for comparison
# - "CHECK" in the table if the mean LST is above the mean reference p95
#
# Output in util/ref_lst/output/lst_inspect/YYYY-MM/ (git-ignored):
# - LST_11am_YYYY-MM.png: curve of the daily mean and max LST with the reference p05-p95 band
# - LST_11am_YYYY-MM.csv: the same values as a table
# - with --geotiff: one GeoTIFF per day (LST at 11:00 in °C, EPSG:4326) to open in QGIS
#
# Usage (from the repository root):
#   python util/ref_lst/LST_inspect.py 2016-10
#   python util/ref_lst/LST_inspect.py 2016-10 --geotiff
# The monthly SDL and SOL files are downloaded once to local_assets/LST_SOURCE (same folder as LST_reference.py).

##############################
# COMMAND LINE
# The arguments are read before the configuration is imported, because the configuration reads sys.argv itself
if len(sys.argv) < 2:
    print("Usage: python util/ref_lst/LST_inspect.py YYYY-MM [--geotiff]")
    sys.exit(1)
month_str = sys.argv[1]
write_geotiff = "--geotiff" in sys.argv
year = int(month_str[:4])
month = int(month_str[5:7])
sys.argv = sys.argv[:1]  # load the default configuration (dev_config.py)

REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # util/ref_lst/ -> repository
sys.path.insert(0, REPO_DIR)
import configuration as config  # noqa: E402

##############################
# SETTINGS
lst_hour = 11  # UTC, as in the VHI
emissivity = 0.98
boltzmann = 5.670374419e-8
local_source_dir = os.path.join(REPO_DIR, "local_assets", "LST_SOURCE")
output_dir = os.path.join(REPO_DIR, "util", "ref_lst", "output", "lst_inspect", f"{year}-{month:02d}")
reference_name = "_MSG_ch02_2004-2020_7days_11am"  # DOY reference file name ending, as in step1_processor_vhi.py

# Plot colours
red = "#b2182b"
grey = "#bdbdbd"


##############################
# FUNCTIONS

def get_source_files(year, month):
    """Return (sdl_url, sol_url) of the monthly files, with the same folders as the VHI scripts."""
    base = config.PRODUCT_VHI["LST_current_data"]
    if year < 2004:
        folder, prefix, channel = "MFG1991-2005", "mfg", "ch05h"
    elif year < 2024:
        folder, prefix, channel = "MSG2004-2023", "msg", "ch02"
    elif year < 2026 or (year == 2026 and month < 4):
        folder, prefix, channel = "MSG2024-2026", "msg", "ch02"
    else:
        print("From 2026-04 MeteoSwiss publishes daily files; this script only reads the monthly files.")
        sys.exit(1)
    sdl_url = f"{base}/{folder}/{prefix}.SDL.H_{channel}.lonlat_{year}{month:02d}01000000.nc"
    sol_url = f"{base}/{folder}/{prefix}.SOL.H_{channel}.lonlat_{year}{month:02d}01000000.nc"
    return sdl_url, sol_url


def download_file(url):
    """Download a file to local_assets/LST_SOURCE, unless it is already there. Returns the local path."""
    local_path = os.path.join(local_source_dir, url.split("/")[-1])
    if os.path.exists(local_path):
        return local_path
    print(f"Downloading {url}")
    temp_path = local_path + ".part"
    with requests.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with open(temp_path, "wb") as f:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
    os.replace(temp_path, local_path)  # only a complete file gets the final name
    return local_path


def read_reference_mean(doy):
    """Return (mean p05, mean p95) of the DOY reference over its grid, in °C."""
    path = f"{config.PRODUCT_VHI['LST_reference_data']}LST_statistics_DOY{doy:03d}{reference_name}.nc"
    with xr.open_dataset(path, engine="h5netcdf", storage_options={"anon": True}) as ds:
        return float(ds["LST_11am_p05"].mean()), float(ds["LST_11am_p95"].mean())


def write_lst_geotiff(lst_celsius, lats, lons, filename):
    """Write a 2-D LST array (lat, lon) as GeoTIFF in EPSG:4326, north at the top."""
    if lats[0] < lats[-1]:  # rows from south to north: flip, so the first row is the northernmost
        lst_celsius = np.flipud(lst_celsius)
        lats = lats[::-1]
    lat_res = abs(lats[1] - lats[0])
    lon_res = abs(lons[1] - lons[0])
    transform = from_origin(lons[0] - lon_res / 2, lats[0] + lat_res / 2, lon_res, lat_res)
    with rasterio.open(filename, "w", driver="GTiff", height=lst_celsius.shape[0], width=lst_celsius.shape[1],
                       count=1, dtype="float32", crs="EPSG:4326", transform=transform, nodata=np.nan) as dst:
        dst.write(lst_celsius.astype(np.float32), 1)


##############################
# MAIN
if __name__ == "__main__":
    os.makedirs(local_source_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    # 1. Download the SDL and SOL files of the month
    sdl_url, sol_url = get_source_files(year, month)
    sdl_path = download_file(sdl_url)
    sol_path = download_file(sol_url)

    # 2. LST at 11:00 UTC for every day of the month (same formula as the VHI), in °C
    ds_sdl = xr.open_dataset(sdl_path, engine="h5netcdf")
    ds_sol = xr.open_dataset(sol_path, engine="h5netcdf")
    sdl_11 = ds_sdl["SDL"].where(ds_sdl["time"].dt.hour == lst_hour, drop=True)
    sol_11 = ds_sol["SOL"].where(ds_sol["time"].dt.hour == lst_hour, drop=True)
    lst_11 = ((sol_11 - (1 - emissivity) * sdl_11) / boltzmann / emissivity) ** 0.25 - 273.15
    lats = lst_11["lat"].values
    lons = lst_11["lon"].values

    # 3. Daily values, the reference and the table
    days = []
    lst_mean = []
    lst_max = []
    ref_p05 = []
    ref_p95 = []
    number_of_days = calendar.monthrange(year, month)[1]
    print(f"LST at {lst_hour}:00 UTC, {year}-{month:02d} (mean over the LST grid, °C):")
    print("date        mean    max   ref p05  ref p95")
    table_lines = ["date;lst_mean;lst_max;ref_p05_mean;ref_p95_mean;check"]
    for day in range(1, number_of_days + 1):
        times = lst_11["time"].values
        day_index = [i for i, t in enumerate(times) if str(t)[:10] == f"{year}-{month:02d}-{day:02d}"]
        if day_index:
            day_lst = lst_11.isel(time=day_index[0]).values
            mean_value = float(np.nanmean(day_lst)) if not np.all(np.isnan(day_lst)) else np.nan
            max_value = float(np.nanmax(day_lst)) if not np.all(np.isnan(day_lst)) else np.nan
        else:
            day_lst = None
            mean_value = np.nan
            max_value = np.nan

        doy = (np.datetime64(f"{year}-{month:02d}-{day:02d}") - np.datetime64(f"{year}-01-01")).astype(int) + 1
        p05, p95 = read_reference_mean(int(doy))

        check = ""
        if np.isnan(mean_value):
            check = "no data"
        elif mean_value > p95:
            check = "CHECK"
        print(f"{year}-{month:02d}-{day:02d}  {mean_value:6.1f} {max_value:6.1f}   {p05:6.1f}   {p95:6.1f}  {check}")
        table_lines.append(f"{year}-{month:02d}-{day:02d};{mean_value:.2f};{max_value:.2f};{p05:.2f};{p95:.2f};{check}")

        days.append(day)
        lst_mean.append(mean_value)
        lst_max.append(max_value)
        ref_p05.append(p05)
        ref_p95.append(p95)

        # 4. Optional: one GeoTIFF per day
        if write_geotiff and day_lst is not None:
            write_lst_geotiff(day_lst, lats, lons,
                              os.path.join(output_dir, f"LST_11am_{year}-{month:02d}-{day:02d}.tif"))

    table_filename = os.path.join(output_dir, f"LST_11am_{year}-{month:02d}.csv")
    with open(table_filename, "w") as f:
        f.write("\n".join(table_lines) + "\n")
    print(f"Written: {table_filename}")
    if write_geotiff:
        print(f"GeoTIFFs written to {output_dir}")

    # 5. Plot: reference band, mean and max LST
    fig, ax = plt.subplots(figsize=(12, 5))
    ax.fill_between(days, ref_p05, ref_p95, color=grey, alpha=0.6, linewidth=0, label="Reference p05 - p95 (mean of the grid)")
    ax.plot(days, lst_mean, color=red, linewidth=2, marker="o", markersize=4, label="LST mean")
    ax.plot(days, lst_max, color=red, linewidth=1, linestyle="--", label="LST max")
    ax.set_xlim(0.5, number_of_days + 0.5)
    ax.set_xticks(days)
    ax.set_xlabel("Day of month")
    ax.set_ylabel(f"LST at {lst_hour}:00 UTC [°C]")
    ax.set_title(f"MeteoSwiss LST {year}-{month:02d} at {lst_hour}:00 UTC (mean over the LST grid)")
    ax.grid(axis="y", color="#e0e0e0")
    ax.legend(loc="upper right", fontsize=8)
    fig.tight_layout()
    plot_filename = os.path.join(output_dir, f"LST_11am_{year}-{month:02d}.png")
    fig.savefig(plot_filename, dpi=120)
    plt.close(fig)
    print(f"Written: {plot_filename}")
