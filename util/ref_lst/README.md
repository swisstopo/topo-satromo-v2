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

Open point: the LST input for 1991-2003 (MFG). When it is sorted out, its scripts go into this folder too,
so that all LST reference data is produced from here.
