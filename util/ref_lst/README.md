# ref_lst

Land surface temperature (LST) reference statistics for the VHI.

`LST_reference.py` calculates LST from the MeteoSwiss all-sky longwave radiation (SDL and SOL,
data.geo.admin.ch), with the same calculation as the daily VHI, and aggregates it to reference
statistics (2004-2020, 11am UTC):

- DOY reference (+/- 3 days window), used by the daily VHI (`LST_reference_data` in the configuration)
- monthly reference, used by the historic VHI (`LST_reference_ch02` / `LST_reference_ch05` in `PRODUCT_VHI_HIST`)

Run from the repository root:

    python util/ref_lst/LST_reference.py

The DOYs and months to process are set at the top of the script.

## Inspect the LST input

`LST_inspect.py` shows the LST of one month at 11:00 UTC (the hour used by the VHI). It is used to find
implausible input, such as 2016-10-16 to 2016-10-23, where the MeteoSwiss data gives about 50 °C instead of 11 °C.

    python util/ref_lst/LST_inspect.py 2016-10              curve and table
    python util/ref_lst/LST_inspect.py 2016-10 --geotiff    plus one GeoTIFF per day (°C, EPSG:4326) for QGIS

Output in `util/ref_lst/output/lst_inspect/YYYY-MM/` (git-ignored):

- `LST_11am_YYYY-MM.png`: daily mean and max LST against the DOY reference p05-p95
- `LST_11am_YYYY-MM.csv`: the same values; `CHECK` marks days with a mean above the reference p95

The monthly SDL and SOL files (MFG before 2004, MSG from 2004) are downloaded once to `local_assets/LST_SOURCE`.

## Scan all days

`LST_scan.py` reads only the 11:00 UTC fields of all SDL and SOL files (1991 until two days ago) over HTTP and
lists every day with implausible, borderline ("check") or missing LST, with the links to its SDL and SOL files.

    python util/ref_lst/LST_scan.py

Output in `util/ref_lst/output/lst_scan/` (git-ignored): `LST_scan_all_days.csv` and `LST_scan_flagged_days.csv`.

## Known problems of the LST input and how the VHI handles them

Answer of MeteoSwiss (2026-12) to the scan results:

- **Too hot LST** (e.g. 2006-12-12..21, 2016-10-16..23, 2018-05-08..14): appears under cloudy conditions and will be
  corrected in their next version (2027/2028). Until then, LST above **340 K** is to be treated as invalid.
  This removes 2006-12-13..18 completely, but only 0-0.5 % of the pixels in 2016-10 and 2018-05.
- **Missing hours** (whole field is fill value): satellite failures and planned EUMETSAT maintenance, which usually
  starts around 09:00 UTC, hence the gaps at 10-11 UTC. Confirmed as instrument failures after 2014.

In the VHI (`step1_processors/step1_processor_vhi.py` and `util/vhi_historic_landsat_monthly`):

- pixels above 340 K are set invalid (`lst_max_valid_kelvin`)
- daily VHI: pixels without a valid 11:00 LST are filled with the newest valid value of the previous days
  of the 7-day window, as for the NDVI (`LST_INDEX_LIST` lists the days used)
- historic monthly VHI: invalid pixels and days are left out of the monthly mean
- the LST reference (2004-2020) was not recalculated
- the daily VHI items of 2016-10-16..23 and 2018-05-08..14 (too hot LST, but below 340 K) were deleted on prod on
  2026-12-31 and marked 'LST missing' in `tools/step0_empty_assets.csv`; the VHI percentiles interpolate over them.
  Reprocess them once MeteoSwiss delivers the corrected LST.

Open point: the LST input for 1991-2003 (MFG). When it is sorted out, its scripts go into this folder too,
so that all LST reference data is produced from here.
