import os
os.environ["GDAL_DISABLE_READDIR_ON_OPEN"] = "EMPTY_DIR" # to avoid unnecessary directory listing on S3 (needs to be before rasterio import)
import re
import json
import socket
import requests
import xarray as xr
from pystac_client import Client
import numpy as np
import configuration as config
from datetime import datetime, timedelta
import rasterio
from rasterio.windows import from_bounds
from rasterio.enums import Resampling
from rasterio.warp import reproject, Resampling, transform_bounds
from affine import Affine
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from main_functions import main_utils, main_publish_stac_fsdi, main_extract_warnregions, main_thumbnails
from step0_processors.step0_utils import write_asset_as_empty

##############################
# INTRODUCTION
# This script provides a tool to process vegetation health index (VHI) data over Switzerland
# It uses reference data for NDVI and LST from SATROMO assets and calculates the current NDVI
# from swissEO S2-SR products as well as LST from radiance data.

##############################
# CONTENT
# The switches enable / disable the execution of individual steps in this script

# This script includes the following steps:
# 1. Calculating the NDVI and LST data for a specific date
# 2. Calculating the VCI from a specific date and the NDVI reference
# 3. Calculating the TCI from a specific date and the LST reference
# 4. Combining the VCI and TCI to generate the VHI
# 5. Masking for forest or all vegetation
# 6. Generating and updating metadata files
# 7. Exporting the resulting VHI

##############################
# PROCESSING FUNCTION
def process_product_vhi(
    day_to_process: str, 
    collection: str, 
    roi: tuple[float, float, float, float] | None = None
    ) -> str:
    """
    Process Vegetation Health Index for a given day.
    
    Args:
        day_to_process: Date string (e.g., 'YYYY-MM-DD')
        collection: Name of the data collection to process
        roi: Optional bounding box as (min_x, min_y, max_x, max_y) in EPSG:2056.
            If None, processes all available data.
    """
    product_name = config.PRODUCT_VHI['product_name']
    print("********* processing {} *********".format(product_name))

    ##############################
    # SWITCHES
    # Enable/disable execution of individual steps

    workWithPercentiles = True
    # options: True, False - defines if the p05 and p95 percentiles of the reference data sets are used,
    # otherwise the min and max will be used (False)
  
    ##############################
    # CONFIGURATION / PARAMETERS
    vhi_version = "v200"

    # Paths
    stac_swisstopo, s2_sr_collection_id = config.PRODUCT_VHI['step0_collection'].split('#/collections/')
    stac_swisstopo_version = 'api/stac/v0.9/'
    lst_aggregation = '11am' # options: 'mean', 'max', '11am'
    lst_ref_file = f'_MSG_ch02_2004-2020_7days_{lst_aggregation}' # MSG (2004-2020) / MFG (1991-2003)
    warnregions = 'assets/warnregionen_vhi_2056.shp'

    # Constants
    s2_nodata = 0 # NoData value in swissEO S2-SR products
    s2_scale_factor = 0.0001 # Scale factor for reflectance values in swissEO S2-SR products
    s2_offset = -0.1 # Offset for reflectance values in swissEO S2-SR products
    ref_ndvi_nodata = 255 # NoData value in reference NDVI statistics
    ref_ndvi_scale_factor = 0.01 # Scale factor for reference NDVI statistics
    ref_ndvi_offset = -100 # Offset for reference NDVI statistics
    alpha = 0.5 # Weighting factor for VHI calculation (0.5 means equal weight for VCI and TCI)
    threshold_ndsi = 0 # values equal or above indicate snow
    threshold_illumination = 70 # values equal or above indicate insufficient illumination angles [°degrees]
    lst_max_valid_kelvin = 340 # LST above this is invalid (recommendation of MeteoSwiss, 2026-12: the all-sky LST
                               # has too hot values under clouds, to be corrected in their next version)

    # Environments
    os.environ['AWS_NO_SIGN_REQUEST'] = 'YES' # to access public S3 buckets without credentials

    # ROI (if not provided)
    bbox_ch = (2480400, 1059000, 2839000, 1302500) # bounding box for Switzerland with a ~5km buffer

    ##############################
    # TIME
    current_date_str = day_to_process
    current_date = datetime.strptime(current_date_str, '%Y-%m-%d')

    doy = current_date.timetuple().tm_yday
    doy_str = f'{doy:03d}' # zero-padded three-digit day of year

    year = current_date_str[:4]
    month = current_date_str[5:7]
    day = current_date_str[8:10]

    # Create timestamp for export filename (YYYY-MM-DDt235959)
    timestamp = f'{current_date_str}t235959'

    # Time window
    d = int(config.PRODUCT_VHI['temporal_coverage'])-1
    start_date = current_date - timedelta(days=d)
    end_date = current_date + timedelta(days=1) # add one day to include the current date in the window

    ############################################################
    # INPUT DATA: TEMPERATURE (paths)
    # Function to get the file paths for surface downwelling longwave radiation (SDL) and
    # surface outgoing longwave radiation (SOL) data of a date ('YYYY-MM-DD')
    def get_lst_paths(date_str):
        lst_date = datetime.strptime(date_str, '%Y-%m-%d')
        lst_base = config.PRODUCT_VHI['LST_current_data']
        y, m, dd = date_str[:4], date_str[5:7], date_str[8:10]
        if lst_date < datetime(2024, 1, 1):
            sdl = f"{lst_base}/MSG2004-2023/msg.SDL.H_ch02.lonlat_{y}{m}01000000.nc"
            sol = f"{lst_base}/MSG2004-2023/msg.SOL.H_ch02.lonlat_{y}{m}01000000.nc"
        elif lst_date < datetime(2026, 4, 1):
            sdl = f"{lst_base}/MSG2024-2026/msg.SDL.H_ch02.lonlat_{y}{m}01000000.nc"
            sol = f"{lst_base}/MSG2024-2026/msg.SOL.H_ch02.lonlat_{y}{m}01000000.nc"
        else:
            sdl = f"{lst_base}/msg.SDL.H_ch02.lonlat_{y}{m}{dd}000000.nc"
            sol = f"{lst_base}/msg.SOL.H_ch02.lonlat_{y}{m}{dd}000000.nc"
        return sdl, sol

    # Function to check that both LST files of a date exist
    def lst_files_exist(sdl, sol):
        for lst_path in [sdl, sol]:
            response = requests.head(lst_path, timeout=30, allow_redirects=True)
            if response.status_code != 200:
                return False
        return True

    sdl_path, sol_path = get_lst_paths(current_date_str)

    # Check that both LST files of the current day exist. MeteoSwiss publishes the file for day D
    # on D+1 (~05:15 UTC), so a missing file usually means "not yet". In this case there is
    # no fallback to older days, so that the date is processed again once the file is there.
    lst_missing = []
    for lst_path in [sdl_path, sol_path]:
        response = requests.head(lst_path, timeout=30, allow_redirects=True)
        if response.status_code != 200:
            lst_missing.append(lst_path)

    if lst_missing:
        print(f"LST data missing for {current_date_str}: {lst_missing}")
        # Only write once per date, to avoid duplicate rows when the date is run again
        if not main_utils.is_date_in_empty_asset_list(product_name, current_date_str):
            write_asset_as_empty(product_name, current_date_str, 'LST missing')
        return f"VHI: LST data missing for {current_date_str}, written to empty asset list."
    del lst_missing

    ##############################
    # VEGETATION MASKS
    if current_date < datetime(2024, 7, 12):
        forest_mask_name = f"forest_mask_2056_habitatv1-0_2022_CLCplus_2021.tif"
        vegetation_mask_name = f"vegetation_mask_2056_habitatv1-0_2022_CLCplus_2021.tif"
    elif current_date >= datetime(2024, 7, 12) and current_date < datetime(2025, 12, 11):
        forest_mask_name = f"forest_mask_2056_habitatv1-1_2024_CLCplus_2023.tif"
        vegetation_mask_name = f"vegetation_mask_2056_habitatv1-1_2024_CLCplus_2023.tif"
    else:
        forest_mask_name = f"forest_mask_2056_habitatv1-2_2025_CLCplus_2023.tif"
        vegetation_mask_name = f"vegetation_mask_2056_habitatv1-2_2025_CLCplus_2023.tif"

    ############################################################
    # INPUT DATA: REFLECTANCE, NDVI CALCULATION AND MASKS
    client = Client.open(stac_swisstopo + stac_swisstopo_version) # connect to STAC API
    client.add_conforms_to('COLLECTIONS') # due to the implementation of the swisstopo STAC API, we need to add conformance classes
    client.add_conforms_to('ITEM_SEARCH')
    s2_sr_collection = client.get_collection(s2_sr_collection_id)

    # Generate all date strings in the time window
    date_strings = [
        (start_date + timedelta(days=i)).strftime('%Y-%m-%d')
        for i in range((end_date - start_date).days)
    ]

    def get_window_and_transform(src, roi):
        """
        Return (window, transform) for a given rasterio source and ROI.
        If roi is None, returns (None, src.transform) covering the full raster.
        If roi does not overlap the source, returns (None, None) as a signal to skip.
        """
        if roi is None:
            return None, src.transform
        
        window = from_bounds(*roi, src.transform)
        if window.width <= 0 or window.height <= 0:
            return None, None  # no overlap — caller should return NaN array
        
        return window, src.window_transform(window)

    # Function to check if two rasters have the same grid (origin, pixel size, rotation, and shape)
    def _same_grid(src_transform, src_shape, dst_transform, dst_shape, atol=1e-6):
        """True if origin, pixel size (and rotation terms) and shape are identical."""
        return (
            tuple(src_shape) == tuple(dst_shape)
            and np.allclose(tuple(src_transform)[:6], tuple(dst_transform)[:6], rtol=0, atol=atol)
    )

    # Function to load a band and apply offset and scale factors, also preserving nodata values
    def load_and_scale_band(filepath, roi, target_transform, target_shape,
                            nodata=s2_nodata, scale=s2_scale_factor, offset=s2_offset):
        """
        Load a raster band and apply scaling and offset, preserving nodata values.
        Reprojection to target grid to guarantee matching output shape and nodata handling.
        
        Parameters:
        -----------
        filepath : str
            Path to the raster file
        roi : tuple
            Bounding box (minx, miny, maxx, maxy) for windowed reading
        target_transform : affine.Affine
            Target transform for resampling to 10m grid
        target_shape : tuple
            Target shape (height, width) for resampling to 10m grid
        nodata : int or float, optional
            NoData value (default: 0)
        scale : float, optional
            Scale factor (default: 0.0001)
        offset : float, optional
            Offset value (default: -0.1)
        
        Returns:
        --------
        numpy.ndarray
            Scaled band with nodata preserved as np.nan
        """
        with rasterio.open(filepath) as src:
            window, src_transform = get_window_and_transform(src, roi)
            if src_transform is None:  # no overlap
                return np.full(target_shape, fill_value=np.nan, dtype=np.float32)
            data = src.read(1, window=window, out_dtype=np.float32, boundless=True, fill_value=nodata)
            src_crs = src.crs 
        
        if _same_grid(src_transform, data.shape, target_transform, target_shape):
            # Fast path: grids identical, no reprojection needed
            scaled = data
            nodata_mask = scaled == nodata        # mask before scaling
        else:
            scaled = np.full(target_shape, np.nan, dtype=np.float32)
            reproject(
                source=data, destination=scaled,
                src_transform=src_transform, src_crs=src_crs,
                dst_transform=target_transform, dst_crs=src_crs,
                resampling=Resampling.nearest,
                src_nodata=nodata, dst_nodata=np.nan,
            )
            nodata_mask = np.isnan(scaled)        # reproject already wrote NaN
            del data

        # Apply scaling in-place on the full array — no temporary copy
        scaled *= scale
        scaled += offset
        
        # Restore nodata pixels to NaN
        scaled[nodata_mask] = np.nan
        
        return scaled

    # Function to load a 20m band, resample to 10m grid and apply offset and scale factors
    def load_scale_and_resample_20m_to_10m(filepath, roi, target_transform, target_shape,
                                    nodata=s2_nodata, scale=s2_scale_factor, offset=s2_offset):
        """
        Load a raster band and apply scaling and offset, preserving nodata values.
        Resample 20m band to 10m grid.
        
        Parameters:
        -----------
        filepath : str
            Path to the raster file
        roi : tuple
            Bounding box (minx, miny, maxx, maxy) for windowed reading
        target_transform : affine.Affine
            Target transform for resampling to 10m grid
        target_shape : tuple
            Target shape (height, width) for resampling to 10m grid
        nodata : int or float, optional
            NoData value (default: 0)
        scale : float, optional
            Scale factor (default: 0.0001)
        offset : float, optional
            Offset value (default: -0.1)
        
        Returns:
        --------
        numpy.ndarray
            Scaled band with nodata preserved as np.nan
        """
        with rasterio.open(filepath) as src:
            window, src_transform = get_window_and_transform(src, roi)
            if src_transform is None:
                return np.full(target_shape, fill_value=np.nan, dtype=np.float32)
            data_20m = src.read(1, window=window, out_dtype=np.float32, boundless=True, fill_value=nodata)
            src_crs = src.crs  
        
        # Resample to 10m grid (start with nan filled array to guarantee matching output shape and nodata handling)
        data_10m = np.full(target_shape, fill_value=np.nan, dtype=np.float32)
        reproject(
            source=data_20m,
            destination=data_10m,
            src_transform=src_transform,
            src_crs=src_crs,
            dst_transform=target_transform,
            dst_crs=src_crs,
            resampling=Resampling.nearest,
            src_nodata=nodata,
            dst_nodata=np.nan
        )
        del data_20m  # free memory of the original 20m data array as soon as possible

        # Apply scaling and offset
        nodata_mask = data_10m == nodata # Create nodata mask before modifying data
        # Apply scaling in-place on the full array — no temporary copy
        data_10m *= scale
        data_10m += offset
        
        # Restore nodata pixels to NaN
        data_10m[nodata_mask] = np.nan

        return data_10m

    # Function to load a categorical mask (e.g., cloud mask, terrain mask) and resample to 10m grid
    def load_categorical_mask(filepath, roi, target_transform, target_shape):
        with rasterio.open(filepath) as src:
            window, src_transform = get_window_and_transform(src, roi)
            if src_transform is None:
                return np.zeros(target_shape, dtype=np.uint8)
            data = src.read(1, window=window, boundless=True, fill_value=0)
            src_crs = src.crs

        if _same_grid(src_transform, data.shape, target_transform, target_shape):
            return data.astype(np.uint8, copy=False)

        out = np.zeros(target_shape, dtype=np.float32)
        reproject(source=data.astype(np.float32), destination=out,
                src_transform=src_transform, src_crs=src_crs,
                dst_transform=target_transform, dst_crs=src_crs,
                resampling=Resampling.nearest, src_nodata=0, dst_nodata=0)
        return out.astype(np.uint8)
    
    # Function to apply masks (clouds, snow, terrain shadow) to a specific band
    def apply_masks(band, cloudmask, snowmask, illumination_mask, th_illumination=threshold_illumination):
        """
        Apply masks to a specific band.
        
        Parameters:
        -----------
        band : numpy.ndarray
            Input band to be masked 
        cloudmask : numpy.ndarray
            Cloud mask (0=Clear, 1=Thick Cloud, 2=Thin Cloud, 3=Cloud Shadow)
        snowmask : numpy.ndarray
            Snow mask (0=Clear, 1=Snow)
        illumination_mask : numpy.ndarray
            Illumination angles (in degrees) for insufficient illumination and terrain shadow detection
        th_illumination : float
            Threshold for illumination detection
        
        Returns:
        --------
        numpy.ndarray
            Masked band with nodata preserved as np.nan
        """
        # Apply cloud mask
        if cloudmask is not None:
            np.putmask(band, cloudmask != 0, np.nan)

        # Apply snow mask
        if snowmask is not None:
            np.putmask(band, snowmask != 0, np.nan)
            
        # Apply terrain shadow mask
        if illumination_mask is not None:
            np.putmask(band, illumination_mask >= th_illumination, np.nan)
        
        return band


    if roi is None:
        roi = bbox_ch

    # Transform ROI to WGS84 to match STAC bbox
    roi_wgs84 = transform_bounds('EPSG:2056', 'EPSG:4326', *roi)
    
    # Retrieve all S2-SR items in the collection and filter them by the date window
    item_search = client.search(
        collections=[s2_sr_collection_id],
        bbox=roi_wgs84,
        datetime=f"{start_date:%Y-%m-%d}/{current_date:%Y-%m-%d}",
    )

    # ID filter kept as a safety net, newest first
    s2_sr_items_sorted = sorted(
        (item for item in item_search.items() if any(d in item.id for d in date_strings)),
        key=lambda item: item.id,
        reverse=True,
    )

    if len(s2_sr_items_sorted) == 0:
        print(f"No S2-SR items found for the time window {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')} and the specified ROI.")
        # Backup check: normally step0 (step0_functions.step0_main) already writes the VHI row when the
        # whole time window has no S2-SR data, and this function is then not called at all.
        # This only does something when step0 found data, but the search here finds none,
        # e.g. when a test ROI is set that the available S2-SR items do not cover.
        # Write the VHI product name (not the S2-SR input collection) into the empty asset list,
        # so the S2-SR rows used by check_s2_sr.py / rerun.py are not affected.
        # Only write once per date, to avoid duplicate rows when the date is run again.
        if not main_utils.is_date_in_empty_asset_list(product_name, current_date_str):
            write_asset_as_empty(product_name, current_date_str, 'No S2-SR scene in time window')
        return f"VHI: no S2-SR scene available for {current_date_str}, written to empty asset list."
    else:
        print(f"Found {len(s2_sr_items_sorted)} items in time window {start_date.strftime('%Y-%m-%d')} to {end_date.strftime('%Y-%m-%d')} and the specified ROI.")
        print(f'Starting the VHI calculation for {current_date_str}')

    # NDVI calculation and combining them to always take the newest value per pixel
    ndvi_combined = None
    NDVI_index_list = []

    for item in s2_sr_items_sorted:
    # Get file paths for required bands
        item_path = stac_swisstopo + s2_sr_collection_id + '/' + item.id + '/swisseo_s2-sr_v200_mosaic_' + item.id
        red_path = item_path + '_b04_10m.tif'
        nir_path = item_path + '_b08_10m.tif'
        #fix by dave start
        # Removed "if roi is None: roi = bbox_ch" -- redundant now that the
        # fallback happens once before the STAC search above, and it can no
        # longer be None by this point.
        #fix by dave end

        with rasterio.open(red_path) as src:
            window_10m = from_bounds(*roi, src.transform)
            target_transform = src.window_transform(window_10m)
            target_shape = (int(window_10m.height), int(window_10m.width))
            target_crs = src.crs

        with ThreadPoolExecutor(max_workers=4) as ex: # If memory gets tight, drop to max_workers=3
            # --- submit all reads at once
            f_red   = ex.submit(load_and_scale_band, red_path, roi, target_transform, target_shape)
            f_nir   = ex.submit(load_and_scale_band, nir_path, roi, target_transform, target_shape)
            f_cloud = ex.submit(load_categorical_mask, item_path + '_cloudmask_10m.tif', roi, target_transform, target_shape)
            f_illum = ex.submit(load_categorical_mask, item_path + '_terrainmask_10m.tif', roi, target_transform, target_shape)
            f_green = ex.submit(load_and_scale_band, item_path + '_b03_10m.tif', roi, target_transform, target_shape)
            f_swir  = ex.submit(load_scale_and_resample_20m_to_10m, item_path + '_b11_20m.tif', roi, target_transform, target_shape)
            f_scl   = ex.submit(load_scale_and_resample_20m_to_10m, item_path + '_scl_20m.tif', roi, target_transform, target_shape,
                                nodata=0, scale=1, offset=0)

            # CALCULATE NDVI --> ndvi = (nir - red) / (nir + red)
            red, nir = f_red.result(), f_nir.result()
            ndvi_den = nir + red
            np.subtract(nir, red, out=nir)
            del red
            ndvi_den[ndvi_den == 0] = np.nan
            np.divide(nir, ndvi_den, out=nir)
            ndvi = nir
            del ndvi_den, nir

            # ---- SNOW mask based on NDSI and SCL (20m, resampled to 10m)
            green, swir, scl = f_green.result(), f_swir.result(), f_scl.result()
            # NDSI --> ndsi = (green - swir) / (green + swir)
            den = green + swir # denominator
            np.subtract(green, swir, out=green)
            del swir
            den[den == 0] = np.nan # avoid division by zero
            np.divide(green, den, out=green)
            del den
            # Create snow mask based on NDSI threshold
            snow_mask = (green > threshold_ndsi).astype(np.uint8)
            del green

            # SCL band for additional snow masking based on SCL classification values:
            # 0: No data, 1: Saturated or defective, 2: Dark area pixels, 3: Cloud shadows,
            # 4: Vegetation, 5: Bare soils, 6: Water, 7: Clouds low probability / unclassified,
            # 8: Clouds medium probability, 9: Clouds high probability, 10: Thin cirrus,
            # 11: Snow or ice
            snow_mask[scl == 11] = 1 # 1 indicates snow
            del scl

            # --- categorical masks
            cloud_mask = f_cloud.result()
            illumination_mask = f_illum.result()

        # Apply masks to NDVI
        apply_masks(ndvi, cloud_mask, snow_mask, illumination_mask)
        del cloud_mask, snow_mask, illumination_mask

        # Combine: fill gaps in combined NDVI with values from this (older) item
        if ndvi_combined is None:
            ndvi_combined = ndvi
        else:
            # Only fill pixels that are still NaN in the combined array
            np.copyto(ndvi_combined, ndvi, where=np.isnan(ndvi_combined))
        del ndvi

        # Track this item as used
        NDVI_index_list.append(item.id)

        # Stop early if no NaN pixels remain
        if not np.any(np.isnan(ndvi_combined)):
            print(f'All pixels filled after {item.id}, stopping early')
            break

    NDVI_index_list_str = ','.join(NDVI_index_list)
    NDVI_scene_count = len(NDVI_index_list)
    print(f'Calculated and combined masked NDVI from {NDVI_scene_count} items, newest value takes priority') 

    ##############################
    # INPUT DATA: REFERENCE NDVI
    # Load or compute long-term NDVI statistics for climate reference period (1991-2020)
    s3_path_ndvi_ref = f"{config.PRODUCT_VHI['NDVI_reference_data']}NDVI_Stats_DOY{doy_str}.tif"

    # Function to resample 30m reference NDVI to match current NDVI resolution
    def load_scale_and_resample_ndvi_reference(filepath, roi, target_transform, target_shape, band_num,
                                        nodata=ref_ndvi_nodata, scale=ref_ndvi_scale_factor, offset=ref_ndvi_offset):
        """
        Load a raster band and resample to target grid.

        Parameters:
        -----------
        filepath : str
            Path to the raster file
        roi : tuple
            Bounding box (minx, miny, maxx, maxy) for windowed reading
        target_transform : affine.Affine
            Target transform for resampling
        target_shape : tuple
            Target shape (height, width) for resampling
        band_num : int
            Band number to read from the raster file
        
        Returns:
        --------
        numpy.ndarray
            Resampled band
        """

        with rasterio.open(filepath) as src:
            window = from_bounds(*roi, src.transform)
            data = src.read(band_num, window=window, out_dtype=np.float32, boundless=True, fill_value=nodata)
            src_transform = src.window_transform(window)
            src_crs = src.crs
        
        resampled = np.empty(target_shape, dtype=np.float32)
        reproject(
            source=data,
            destination=resampled,
            src_transform=src_transform,
            src_crs=src_crs,
            dst_transform=target_transform,
            dst_crs=src_crs,
            resampling=Resampling.nearest
        )
        del data  # free memory of the original data array as soon as possible
        
        # Apply scaling and offset
        nodata_mask = resampled == nodata # Create nodata mask before modifying data
        # Apply scaling in-place on the full array — no temporary copy
        resampled += offset
        resampled *= scale

        # Restore nodata pixels to NaN
        resampled[nodata_mask] = np.nan

        return resampled
    print('Loaded reference NDVI statistics for current day of year')

    # Read relevant bands based on the chosen method
    if workWithPercentiles is True:
        ndvi_ref_min = load_scale_and_resample_ndvi_reference(s3_path_ndvi_ref, roi, target_transform, target_shape, band_num=6)  # 5th percentile
        ndvi_ref_max = load_scale_and_resample_ndvi_reference(s3_path_ndvi_ref, roi, target_transform, target_shape, band_num=7)  # 95th percentile
        # Define confidence interval method
        CI_method = '5th_and_95th_percentile'
        print('- Using percentiles for VCI calculation')
    else:
        ndvi_ref_min = load_scale_and_resample_ndvi_reference(s3_path_ndvi_ref, roi, target_transform, target_shape, band_num=1)  # minimum
        ndvi_ref_max = load_scale_and_resample_ndvi_reference(s3_path_ndvi_ref, roi, target_transform, target_shape, band_num=2)  # maximum
        CI_method = 'min_and_max'
        print('- Using min and max for VCI calculation')

    ##############################
    # CALCULATE VCI
    # VCI = 100 * (NDVI - NDVI_min) / (NDVI_max - NDVI_min)
    vci_den = ndvi_ref_max - ndvi_ref_min # denominator
    vci_den[vci_den == 0] = np.nan # avoid division by zero
    vci = ndvi_combined - ndvi_ref_min  # numerator, reuse ndvi name or new var
    vci /= vci_den # divide in-place
    del ndvi_combined, ndvi_ref_min, ndvi_ref_max, vci_den
    vci *= 100  # scale in-place
    print('Calculated VCI')

    ##############################
    # CALCULATE LST
    # Function to calculate LST from radiance
    def calc_LST_for_date(ds_sol, ds_sdl, date, aggregation='hour', hour=None):
        """
        Calculate LST for a specific date with flexible aggregation options.
        
        Args:
            ds_sol: xarray Dataset with SOL data (already loaded)
            ds_sdl: xarray Dataset with SDL data (already loaded)
            date: date string in format 'YYYY-MM-DD'
            aggregation: 'max', 'mean', or 'hour' (default: 'hour')
            hour: Specific hour (0-23) when aggregation='hour' (e.g., 11 for 11am)
        
        Returns:
            xarray Dataset with calculated LST
        """
        # Convert date string to datetime
        target_date = datetime.strptime(date, '%Y-%m-%d')

        # Define time range for the full day
        start_time = target_date
        end_time = target_date + timedelta(days=1) - timedelta(seconds=1)

        # Filter data for the specific date
        sol_filtered = ds_sol.sel(time=slice(start_time, end_time))
        sdl_filtered = ds_sdl.sel(time=slice(start_time, end_time))

        # Check if we have data for the target date
        if len(sol_filtered.time) == 0 or len(sdl_filtered.time) == 0:
            print(f"No data found for {target_date.strftime('%Y-%m-%d')}")
            return None
        
        # Merge datasets
        ds = xr.merge([sol_filtered, sdl_filtered], compat='override')

        # Calculate LST
        Boltzmann = 5.670374419e-8
        Emissivity = 0.98
        ds['LST'] = ((ds['SOL']-(1-Emissivity)*ds['SDL'])/Boltzmann/(Emissivity))**(1/4)

        # Apply aggregation
        if aggregation == 'mean':
            lst_aggregated = ds['LST'].mean(dim='time')
            var_name = 'LST_mean'
        elif aggregation == 'max':
            lst_aggregated = ds['LST'].max(dim='time')
            var_name = 'LST_max'
        elif aggregation == 'hour':
            if hour is None:
                raise ValueError("hour must be specified when aggregation='hour'")
            if not 0 <= hour <= 23:
                raise ValueError("hour must be between 0 and 23")
            
            # Filter for specific hour
            target_hour = target_date.replace(hour=hour, minute=0, second=0)
            ds_hour = ds.sel(time=target_hour, method='nearest')
            lst_aggregated = ds_hour['LST']
            var_name = f'LST_hour{hour:02d}'
        else:
            raise ValueError("aggregation must be 'max', 'mean', or 'hour'")
            

        # Create output dataset
        ds_output = xr.Dataset(
            data_vars={
                var_name: (('lat', 'lon'), lst_aggregated.values)
            },
            coords={
                'time': [target_date],
                'lat': ds.lat,
                'lon': ds.lon
            }
        )
        
        return ds_output

    
    # LST of the current day at 11:00 UTC. Pixels without a valid value (missing satellite image,
    # or above lst_max_valid_kelvin) are filled with the newest valid value of the previous days
    # in the time window, as for the NDVI. All MSG files have the same lat/lon grid, so the days
    # are combined on this grid and resampled once.
    lst_combined = None
    lst_lat = None
    lst_lon = None
    LST_dates_used = []

    for lst_date_str in reversed(date_strings):  # newest first, starting with the current day
        if lst_date_str == current_date_str:
            day_sdl_path, day_sol_path = sdl_path, sol_path  # already checked above
        else:
            day_sdl_path, day_sol_path = get_lst_paths(lst_date_str)
            if not lst_files_exist(day_sdl_path, day_sol_path):
                print(f"LST files missing for {lst_date_str}, day skipped")
                continue

        with xr.open_dataset(day_sdl_path, engine='h5netcdf') as ds_sdl, \
             xr.open_dataset(day_sol_path, engine='h5netcdf') as ds_sol:
            ds_day = calc_LST_for_date(ds_sol, ds_sdl, lst_date_str, aggregation='hour', hour=11)
            if ds_day is None:
                continue
            lst_day = ds_day['LST_hour11'].values.astype(np.float32)
            day_lat = ds_day.lat.values
            day_lon = ds_day.lon.values

        # Values above the threshold are invalid
        too_hot = lst_day > lst_max_valid_kelvin
        lst_day[too_hot] = np.nan
        valid_count = int(np.sum(np.isfinite(lst_day)))
        print(f"LST {lst_date_str} 11:00 UTC: {valid_count} of {lst_day.size} pixels valid, "
              f"{int(np.sum(too_hot))} pixels above {lst_max_valid_kelvin} K set invalid")
        if valid_count == 0:
            continue

        if lst_combined is None:
            lst_combined = lst_day
            lst_lat = day_lat
            lst_lon = day_lon
            LST_dates_used.append(lst_date_str)
        else:
            if lst_day.shape != lst_combined.shape:
                print(f"LST grid of {lst_date_str} differs from {LST_dates_used[0]}, day skipped")
                continue
            # Only fill pixels that are still NaN in the combined array
            pixels_to_fill = np.isnan(lst_combined) & np.isfinite(lst_day)
            if not np.any(pixels_to_fill):
                continue
            np.copyto(lst_combined, lst_day, where=pixels_to_fill)
            LST_dates_used.append(lst_date_str)
            print(f"- {int(np.sum(pixels_to_fill))} pixels filled with the LST of {lst_date_str}")

        # Stop early if no NaN pixels remain
        if not np.any(np.isnan(lst_combined)):
            break

    if lst_combined is None:
        print(f"LST file found, but no valid 11:00 UTC values in the time window of {current_date_str}")
        if not main_utils.is_date_in_empty_asset_list(product_name, current_date_str):
            write_asset_as_empty(product_name, current_date_str, 'LST missing')
        return f"VHI: LST data missing for {current_date_str}, written to empty asset list."

    if np.any(np.isnan(lst_combined)):
        print(f"- {int(np.sum(np.isnan(lst_combined)))} LST pixels still without a value after the time window")

    LST_index_list = ','.join(f'MSG_METEOSWISS_ALLSKY_mosaic_{d}T11000000_bands-1721m' for d in LST_dates_used)
    LST_scene_count = len(LST_dates_used)
    print(f'Combined LST from {LST_scene_count} day(s), newest value takes priority: {", ".join(LST_dates_used)}')

    ds_11am = xr.Dataset(
        data_vars={'LST_hour11': (('lat', 'lon'), lst_combined)},
        coords={'lat': lst_lat, 'lon': lst_lon}
    )
    del lst_combined

    # Function to resample LST data from lat/lon grid to match Sentinel-2 10m grid in EPSG:2056
    def resample_lst_to_s2_grid(ds_lst, var_name, target_transform, target_shape, target_crs='EPSG:2056'):
        """
        Resample LST data from lat/lon grid to match Sentinel-2 10m grid in EPSG:2056.
        
        Parameters:
        -----------
        ds_lst : xarray.Dataset
            LST dataset with lat/lon coordinates
        var_name : str
            Name of the LST variable to resample (e.g., 'LST_mean', 'LST_max', 'LST_hour11')
        target_transform : affine.Affine
            Target transform from Sentinel-2 10m grid
        target_shape : tuple
            Target shape (height, width) from Sentinel-2 10m grid
        target_crs : str
            Target CRS (default: 'EPSG:2056')
        
        Returns:
        --------
        numpy.ndarray
            Resampled LST array on 10m grid
        """
        # Extract LST data
        lst_data = ds_lst[var_name].values
        
        # Get lat/lon coordinates
        lats = ds_lst.lat.values
        lons = ds_lst.lon.values
        
        # Determine if coordinates are ascending or descending
        lat_ascending = lats[1] > lats[0] if len(lats) > 1 else False
        lon_ascending = lons[1] > lons[0] if len(lons) > 1 else False
        
        # Calculate pixel resolution (always positive)
        lat_res = abs(lats[1] - lats[0]) if len(lats) > 1 else abs(lats[-1] - lats[-2])
        lon_res = abs(lons[1] - lons[0]) if len(lons) > 1 else abs(lons[-1] - lons[-2])
        
        # Get the top-left corner coordinates
        # For latitude: if descending (typical), use first value; if ascending, use last value
        # For longitude: if ascending (typical), use first value; if descending, use last value
        top_lat = lats[0] if not lat_ascending else lats[-1]
        left_lon = lons[0] if lon_ascending else lons[-1]
        
        # Create affine transform for source (LST in lat/lon)
        # The transform should point to the top-left corner and use negative lat_res
        src_transform = Affine.translation(left_lon - lon_res/2, top_lat + lat_res/2) * Affine.scale(lon_res, -lat_res)
        
        # Flip data if needed to match standard rasterio orientation (top-to-bottom, left-to-right)
        if not lat_ascending:
            # Data is already top-to-bottom, just ensure it's correct
            lst_data_oriented = lst_data
        else:
            # Flip vertically to go from bottom-to-top to top-to-bottom
            lst_data_oriented = np.flipud(lst_data)
        
        if not lon_ascending:
            # Flip horizontally to go from right-to-left to left-to-right
            lst_data_oriented = np.fliplr(lst_data_oriented)
        
        # Prepare output array
        lst_resampled = np.empty(target_shape, dtype=np.float32)
        
        # Reproject from EPSG:4326 (lat/lon) to EPSG:2056 (Swiss grid)
        reproject(
            source=lst_data_oriented.astype(np.float32),
            destination=lst_resampled,
            src_transform=src_transform,
            src_crs='EPSG:4326',
            dst_transform=target_transform,
            dst_crs=target_crs,
            resampling=Resampling.nearest,
            src_nodata=np.nan,
            dst_nodata=np.nan
        )
        
        return lst_resampled

    # Use it after calculating LST
    lst_11am_10m = resample_lst_to_s2_grid(ds_11am, 'LST_hour11', target_transform, target_shape)

    # Extract the data arrays and convert from Kelvin to Celsius
    lst_11am = lst_11am_10m - 273.15
    print(f'Calculated LST (using the aggregation method "{lst_aggregation}")')

    ##############################
    # INPUT DATA: REFERENCE LST
    # Load or compute long-term LST statistics for climate reference period (1991-2020)
    s3_path_lst_ref = f"{config.PRODUCT_VHI['LST_reference_data']}LST_statistics_DOY{doy_str}{lst_ref_file}.nc"
    with xr.open_dataset(s3_path_lst_ref, engine='h5netcdf', storage_options={'anon': True}) as ds_lst_ref:
        print('Loaded reference LST statistics for current day of year')

        # Read relevant bands based on the chosen method
        if workWithPercentiles is True:
            lst_ref_10m_min = resample_lst_to_s2_grid(ds_lst_ref, f'LST_{lst_aggregation}_p05', target_transform, target_shape)  # 5th percentile
            lst_ref_10m_max = resample_lst_to_s2_grid(ds_lst_ref, f'LST_{lst_aggregation}_p95', target_transform, target_shape)  # 95th percentile
            print('- Using percentiles for TCI calculation')
        else:
            lst_ref_10m_min = resample_lst_to_s2_grid(ds_lst_ref, f'LST_{lst_aggregation}_min', target_transform, target_shape)  # minimum
            lst_ref_10m_max = resample_lst_to_s2_grid(ds_lst_ref, f'LST_{lst_aggregation}_max', target_transform, target_shape)  # maximum
            print('- Using min and max for TCI calculation')

    ##############################
    # CALCULATE TCI
    # TCI = 100 * (LST_max - LST) / (LST_max - LST_min)
    tci_den = lst_ref_10m_max - lst_ref_10m_min
    tci_den[tci_den == 0] = np.nan
    tci = lst_ref_10m_max - lst_11am
    tci /= tci_den
    del lst_11am, lst_ref_10m_min, lst_ref_10m_max, tci_den
    tci *= 100
    print('Calculated TCI')

    ############################################################
    # CALCULATE VHI
    # VHI = a*VCI + (1-a)*TCI
    vhi = vci * alpha
    vhi += tci * (1 - alpha)
    del vci, tci
    print(f'Calculated VHI for {current_date_str}')

    # Forcing data range (to [0 100]), ...
    vhi = np.clip(vhi, 0, 100)
    # ... adding missing data value for when one of the datasets is unavailable, ...
    vhi = np.where(np.isnan(vhi), config.PRODUCT_VHI['missing_data'], vhi)
    # ... and converting the data type (to UINT8).
    vhi = vhi.astype(np.uint8)
    # Converting from NumPy array to xarray DataArray for easier handling and exporting
    height, width = target_shape
    xs = np.array([target_transform.c + (col + 0.5) * target_transform.a for col in range(width)])
    ys = np.array([target_transform.f + (row + 0.5) * target_transform.e for row in range(height)])
    vhi = xr.DataArray(vhi, dims=('y', 'x'), coords={'y': ys, 'x': xs})
    vhi = vhi.rio.write_crs(target_crs)

    ##############################
    # SET METADATA
    # Getting swisstopo Processor Version
    processor_version = main_utils.get_github_info()
    
    vhi.attrs.update({
        'doy': doy,
        'alpha': alpha,
        'temporal_coverage': config.PRODUCT_VHI['temporal_coverage'],
        'missing_data': config.PRODUCT_VHI['missing_data'],
        'no_data':config.PRODUCT_VHI['no_data'],
        'SWISSTOPO_PROCESSOR': processor_version['GithubLink'],
        'SWISSTOPO_RELEASE_VERSION': processor_version['ReleaseVersion'],
        'collection': collection,
        'VHI_version': vhi_version,
        'system:time_start': start_date,
        'system:time_end': (end_date - timedelta(seconds=1)), 
        'NDVI_reference_data': config.PRODUCT_VHI['NDVI_reference_data'],
        'NDVI_index_list': NDVI_index_list_str,
        'NDVI_scene_count': NDVI_scene_count,
        'LST_reference_data': config.PRODUCT_VHI['LST_reference_data'],
        'LST_index_list': LST_index_list,
        'LST_scene_count': LST_scene_count,
        'VCI_and_TCI_calculated_with': CI_method,
        'pixel_size_meter': config.PRODUCT_VHI['spatial_scale_export'],
        'mask_forest': forest_mask_name,
        'mask_vegetation': vegetation_mask_name
    })

    ##############################
    # APPLY VEGETATION MASK
    # Function to resolve the path to a mask file, checking local assets first and falling back to S3 if not found
    def resolve_mask_path(mask_name):
        """
        Return the local_assets path to a mask file if it exists there,
        otherwise fall back to the S3 path (same filename, different location).
        """
        local_path = os.path.join("local_assets", mask_name)
        if os.path.isfile(local_path):
            print(f"Using local mask: {local_path}")
            return local_path

        s3_path = f"{config.PRODUCT_VHI['vegetation_masks']}{mask_name}"
        print(f"Local mask not found, falling back to S3: {s3_path}")
        return s3_path

    # Function to load a vegetation mask that is already on the swissEO S2-SR EPSG:2056 10 m grid
    def load_mask_on_target_grid(mask_path, roi, target_transform, target_shape):
        """Read a vegetation mask that is already on the swissEO S2-SR EPSG:2056 10 m grid (no resampling)."""
        with rasterio.open(mask_path) as src:
            # Sanity checks: grid must be identical to the target grid
            if src.crs != rasterio.crs.CRS.from_epsg(2056):
                raise ValueError(f"{mask_path}: unexpected CRS {src.crs}")
            if (abs(src.transform.a) != abs(target_transform.a)
                    or abs(src.transform.e) != abs(target_transform.e)):
                raise ValueError(f"{mask_path}: pixel size {src.res} != target {(target_transform.a, -target_transform.e)}")

            window = from_bounds(*roi, src.transform)
            win_transform = src.window_transform(window)

            # Origin must fall on the same pixel edges as the target grid
            if (abs(win_transform.c - target_transform.c) > 1e-6
                    or abs(win_transform.f - target_transform.f) > 1e-6):
                raise ValueError(f"{mask_path}: grid offset vs. target "
                                f"({win_transform.c - target_transform.c}, {win_transform.f - target_transform.f})")

            mask = src.read(1, window=window, boundless=True, fill_value=0,
                            out_shape=target_shape)   # no resampling if sizes agree

        return mask.astype(np.uint8, copy=False)
    
    # Generate the paths for the forest and vegetation masks, checking local assets first
    path_forest_mask = resolve_mask_path(forest_mask_name)
    path_vegetation_mask = resolve_mask_path(vegetation_mask_name)

    # Load the masks and check if they're on the target grid
    forest_mask = load_mask_on_target_grid(path_forest_mask, roi, target_transform, target_shape)
    vegetation_mask = load_mask_on_target_grid(path_vegetation_mask, roi, target_transform, target_shape)

    # Apply vegetation mask to VHI
    vhi_forest = vhi.where(forest_mask != 0, other=config.PRODUCT_VHI['no_data'])
    vhi_vegetation = vhi.where(vegetation_mask != 0, other=config.PRODUCT_VHI['no_data'])

    # Saving locally as COGTIFF
    filename_forest = product_name.replace('ch.swisstopo.','') + \
            '_mosaic_' + timestamp + '_forest-10m'
    vhi_forest.rio.write_nodata(config.PRODUCT_VHI['no_data'], inplace=True) # ensure nodata value is set in the output file
    vhi_forest.rio.to_raster(
        raster_path=f'{filename_forest}.tif',
        driver='COG',
        COMPRESS='DEFLATE',
        BIGTIFF='YES',
        NUM_THREADS='ALL_CPUS',
        ADD_ALPHA='NO',
        OVERVIEW_RESAMPLING='NEAREST', # to ensure overview pixels to be actual values from the original raster and not interpolated values
    )

    filename_vegetation = product_name.replace('ch.swisstopo.','') + \
            '_mosaic_' + timestamp + '_vegetation-10m'
    vhi_vegetation.rio.write_nodata(config.PRODUCT_VHI['no_data'], inplace=True) # ensure nodata value is set in the output file
    vhi_vegetation.rio.to_raster(
        raster_path=f'{filename_vegetation}.tif',
        driver='COG',
        COMPRESS='DEFLATE',
        BIGTIFF='YES',
        NUM_THREADS='ALL_CPUS',
        ADD_ALPHA='NO',
        OVERVIEW_RESAMPLING='NEAREST',
    )

    ##############################
    # WARNREGIONS
    warnformats = ['.csv', '.geojson', '.parquet']
    dateISO8601 = f'{current_date_str}T23:59:59Z'

    # Create warnregions for forest areas
    warnregionfilename_forest = f'{product_name.replace("ch.swisstopo.", "")}_{timestamp}_forest-warnregions'
    main_extract_warnregions.export(
        f'{filename_forest}.tif',
        warnregions,
        warnregionfilename_forest,
        dateISO8601,
        config.PRODUCT_VHI['missing_data'],
        config.PRODUCT_VHI['no_data'],
        config.PRODUCT_VHI['scaling_factor'],
        'vhi'
    )
    print(f'Created warnregions for forest areas')

    # Create warnregions for vegetation areas
    warnregionfilename_vegetation = f'{product_name.replace("ch.swisstopo.", "")}_{timestamp}_vegetation-warnregions'
    main_extract_warnregions.export(
        f'{filename_vegetation}.tif',
        warnregions,
        warnregionfilename_vegetation,
        dateISO8601,
        config.PRODUCT_VHI['missing_data'],
        config.PRODUCT_VHI['no_data'],
        config.PRODUCT_VHI['scaling_factor'],
        'vhi'
    )
    print(f'Created warnregions for vegetation areas')


    ##############################
    # METADATA FILE AND THUMBNAIL
    # Create thumbnail
    filename_thumbnail = main_thumbnails.create_thumbnail(f'{filename_vegetation}.tif', config.PRODUCT_VHI['product_name'])
    
    # Create metadata file
    def create_vhi_metadata_json(
        vhi,
        filename_forest,
        filename_vegetation,
        warnregionfilename_forest,
        warnregionfilename_vegetation,
        warnformats,
        timestamp,
        current_date_str,
        processor_version,
        config,
    ):
        """
        Build and write a JSON metadata file for VHI v200, mirroring the v100 structure.
        Returns the filename of the written file.
        """
        attrs = vhi.attrs
        item_label = timestamp.upper()
        processing_date_utc = f"{current_date_str}T235959Z"
        hostname = socket.gethostname()

        def raster_band_info(tif_filename):
            try:
                with rasterio.open(f"{tif_filename}.tif") as src:
                    return [{
                        "id": "vhi",
                        "data_type": {"type": "PixelType", "precision": "int", "min": 0, "max": 255},
                        "dimensions": [src.width, src.height],
                        "crs": str(src.crs),
                        "crs_transform": [
                            src.transform.a, src.transform.b, src.transform.c,
                            src.transform.d, src.transform.e, src.transform.f,
                        ],
                    }]
            except Exception:
                return []

        def raster_entry(asset_filename, geocat_id, mask_name):
            return {
                "BANDS": raster_band_info(asset_filename),
                "PROPERTIES": {
                    "PRODUCT": config.PRODUCT_VHI['product_name'],
                    "ITEM": item_label,
                    "ASSET": asset_filename,
                    "DATEITEMGENERATION": current_date_str,
                    "PROCESSORHASHLINK": processor_version['GithubLink'],
                    "PROCESSORRELEASEVERSION": processor_version['ReleaseVersion'],
                    "GEOCATID": geocat_id,
                    "PROCESSING_DATE_UTC": processing_date_utc,
                    "PROCESSING_HOSTNAME": hostname,
                    "VHI_VERSION": vhi_version,
                    "DOY": attrs.get('doy'),
                    "ALPHA": attrs.get('alpha'),
                    "TEMPORAL_COVERAGE": attrs.get('temporal_coverage'),
                    "NDVI_REFERENCE_DATA": attrs.get('NDVI_reference_data'),
                    "NDVI_INDEX_LIST": attrs.get('NDVI_index_list'),
                    "NDVI_SCENE_COUNT": attrs.get('NDVI_scene_count'),
                    "LST_REFERENCE_DATA": attrs.get('LST_reference_data'),
                    "LST_INDEX_LIST": attrs.get('LST_index_list'),
                    "LST_SCENE_COUNT": attrs.get('LST_scene_count'),
                    "VCI_AND_TCI_CALCULATED_WITH": attrs.get('VCI_and_TCI_calculated_with'),
                    "NO_DATA": attrs.get('no_data'),
                    "MISSING_DATA": attrs.get('missing_data'),
                    "PIXEL_SIZE_METER": attrs.get('pixel_size_meter'),
                    "SYSTEM_TIME_START": str(attrs.get('system:time_start')),
                    "SYSTEM_TIME_END": str(attrs.get('system:time_end')),
                    "VEGETATION_MASK": mask_name,
                },
            } 

        def warnregion_entry(warnregion_filename, source_tif, fmt, mask_name):
            return {
                "PRODUCT": config.PRODUCT_VHI['product_name'],
                "ITEM": item_label,
                "ASSET": f"{warnregion_filename}{fmt}",
                "SOURCE": f"{source_tif}.tif",
                "VHI_VERSION": vhi_version,
                "FORMAT": fmt,
                "REGION_NR": "Warn region ID",
                "vhi_mean": "VHI mean of the region",
                "availability_percentage": "percentage of available pixels with information within region",
                "VEGETATION_MASK": mask_name,
            }

        metadata = {}

        metadata["FOREST-10M"] = raster_entry(filename_forest, config.PRODUCT_VHI['geocat_id_forest'], attrs.get('mask_forest'))
        for fmt in warnformats:
            key = f"FOREST-WARNREGIONS{fmt.replace('.', '-').upper()}"
            metadata[key] = warnregion_entry(warnregionfilename_forest, filename_forest, fmt, attrs.get('mask_forest'))

        metadata["VEGETATION-10M"] = raster_entry(filename_vegetation, config.PRODUCT_VHI['geocat_id_vegetation'], attrs.get('mask_vegetation'))
        for fmt in warnformats:
            key = f"VEGETATION-WARNREGIONS{fmt.replace('.', '-').upper()}"
            metadata[key] = warnregion_entry(warnregionfilename_vegetation, filename_vegetation, fmt, attrs.get('mask_vegetation'))

        filename_metadata = (
            f"{config.PRODUCT_VHI['product_name'].replace('ch.swisstopo.', '')}"
            f"_mosaic_{timestamp}_metadata.json"
        )
        with open(filename_metadata, "w") as f:
            json.dump(metadata, f, indent=2, default=str)

        print(f"Created metadata JSON: {filename_metadata}")
        return filename_metadata
    
    filename_metadata = create_vhi_metadata_json(
        vhi=vhi,
        filename_forest=filename_forest,
        filename_vegetation=filename_vegetation,
        warnregionfilename_forest=warnregionfilename_forest,
        warnregionfilename_vegetation=warnregionfilename_vegetation,
        warnformats=warnformats,
        timestamp=timestamp,
        current_date_str=current_date_str,
        processor_version=processor_version,
        config=config,
    )

    ##############################
    # EXPORT VHI

    # Create forest file list for export
    file_list_forest = []

    # Add forest-masked VHI to file list
    file_list_forest.append({
        'timestamp': timestamp,
        'band': 'FOREST-10M',
        'resolution': '10m',
        'filename': f'{filename_forest}.tif',
    })

    # Add warnregions for forest areas to file list
    for fmt in warnformats:
        file_list_forest.append({
            'timestamp': timestamp,
            'band': f'FOREST-WARNREGIONS{fmt.replace(".", "-").upper()}',
            'resolution': None,
            'filename': warnregionfilename_forest + fmt,
        })

    # Create vegetationfile list for export
    file_list_vegetation = []

    # Add vegetation-masked VHI to file list
    file_list_vegetation.append({
        'timestamp': timestamp,
        'band': 'VEGETATION-10M',
        'resolution': '10m',
        'filename': f'{filename_vegetation}.tif',
    })
    
    # Add warnregions for vegetation areas to file list
    for fmt in warnformats:
        file_list_vegetation.append({
            'timestamp': timestamp,
            'band': f'VEGETATION-WARNREGIONS{fmt.replace(".", "-").upper()}',
            'resolution': None,
            'filename': warnregionfilename_vegetation + fmt
        })

    # Check if current, if yes then run upload below twice a day
    is_current = main_utils.extract_and_compare_datetime_from_url(f"{config.STAC_FSDI_SCHEME}://{config.STAC_FSDI_HOSTNAME}{config.STAC_FSDI_API}collections/{collection.split('/')[-1]}/items/{collection.split('/')[-1].replace('swisstopo.', '').replace('ch.', '')}",timestamp)

    # Export VHI and warnregions for forest areas
    for file_info in file_list_forest:
        band = file_info['band']
        filename = file_info['filename']

        # STAC Upload
        main_publish_stac_fsdi.publish_to_stac(filename, timestamp, config.PRODUCT_VHI['product_name'], 
                                               config.PRODUCT_VHI['geocat_id_forest'], None, asset_title=band)
        if is_current == True:
            print("Newest dataset detected: updating CURRENT")
            filename_current = re.sub(r'\d{4}-\d{2}-\d{2}t\d{6}', 'current', filename)
            # Rename the file
            os.rename(filename, filename_current)
            main_publish_stac_fsdi.publish_to_stac(filename_current, timestamp, config.PRODUCT_VHI['product_name'],
                                                   config.PRODUCT_VHI['geocat_id_forest'], asset_title=band, current=True)
            os.rename(filename_current, filename)

    # Export VHI and warnregions for vegetation areas
    for file_info in file_list_vegetation:
        band = file_info['band']
        filename = file_info['filename']

        # STAC Upload
        main_publish_stac_fsdi.publish_to_stac(filename, timestamp, config.PRODUCT_VHI['product_name'], 
                                               config.PRODUCT_VHI['geocat_id_vegetation'], None, asset_title=band)
        if is_current == True:
            print("Newest dataset detected: updating CURRENT")
            filename_current = re.sub(r'\d{4}-\d{2}-\d{2}t\d{6}', 'current', filename)
            # Rename the file
            os.rename(filename, filename_current)
            main_publish_stac_fsdi.publish_to_stac(filename_current, timestamp, config.PRODUCT_VHI['product_name'],
                                                   config.PRODUCT_VHI['geocat_id_vegetation'], asset_title=band, current=True)
            os.rename(filename_current, filename)

    # Upload metadata file
    filename_metadata = f"{config.PRODUCT_VHI['product_name'].replace('ch.swisstopo.', '')}_mosaic_{timestamp}_metadata.json"
    main_publish_stac_fsdi.publish_to_stac(filename_metadata, timestamp, config.PRODUCT_VHI['product_name'],
                                           config.PRODUCT_VHI['geocat_id_vegetation'], None, asset_title="Metadata")
    if is_current == True:
        print("Newest dataset detected: updating CURRENT")
        filename_metadata_current = re.sub(r'\d{4}-\d{2}-\d{2}t\d{6}', 'current', filename_metadata)
        # Rename the file
        os.rename(filename_metadata, filename_metadata_current)
        main_publish_stac_fsdi.publish_to_stac(filename_metadata_current, timestamp, config.PRODUCT_VHI['product_name'],
                                               config.PRODUCT_VHI['geocat_id_vegetation'], asset_title="Metadata", current=True)
        os.rename(filename_metadata_current, filename_metadata)

    # Upload Thumbnail
    main_publish_stac_fsdi.publish_to_stac(filename_thumbnail, timestamp, config.PRODUCT_VHI['product_name'], 
                                           config.PRODUCT_VHI['geocat_id_vegetation'], None, asset_title="Thumbnail")
    if is_current == True:
        print("Newest dataset detected: updating CURRENT")
        filename_thumbnail_current = re.sub(r'\d{4}-\d{2}-\d{2}t\d{6}', 'current', filename_thumbnail)
        # Rename the file
        os.rename(filename_thumbnail, filename_thumbnail_current)
        main_publish_stac_fsdi.publish_to_stac(filename_thumbnail_current, timestamp, config.PRODUCT_VHI['product_name'],
                                               config.PRODUCT_VHI['geocat_id_vegetation'], asset_title="Thumbnail", current=True)
        os.rename(filename_thumbnail_current, filename_thumbnail)

    # Clean up all local files created during this run
    files_to_cleanup = (
        [filename_thumbnail]
        + [f'{filename_forest}.tif']
        + [f'{filename_vegetation}.tif']
        + [warnregionfilename_forest + fmt for fmt in warnformats]
        + [warnregionfilename_vegetation + fmt for fmt in warnformats]
        + [filename_metadata]
    )

    for filepath in files_to_cleanup:
        if Path(filepath).exists():
            print(f"Cleaning up: {filepath}")
            Path(filepath).unlink()
        else:
            print(f"Cleanup skipped (not found): {filepath}")

    print(f'********* finished processing {product_name} for {timestamp} *********')


    ##############################
    # PLOTS
    # Define VHI color bins and colors
    # import matplotlib.pyplot as plt
    # from matplotlib.colors import ListedColormap, BoundaryNorm
    # vhi_bins = [0, 10, 20, 30, 40, 50, 60, 100, 110, 111]  # boundaries for each class
    # vhi_colors = [
    #     '#b56a29',  # [0,9]
    #     '#ce8540',  # (10,19]
    #     '#f5cd85',  # (20,29]
    #     '#fff5ba',  # (30,39]
    #     '#cbffca',  # (40,49]
    #     '#52bd9f',  # (50,59]
    #     '#0470b0',  # (60,100]
    #     '#b3b6b7',  # [110] (missing data)
    #     '#ffffff'   # placeholder for values > 110
    # ]
    # # Create custom colormap for VHI
    # vhi_cmap = ListedColormap(vhi_colors)
    # vhi_norm = BoundaryNorm(vhi_bins, vhi_cmap.N)

    # # -----
    # # Simple plot of VHI
    # plt.figure(figsize=(10, 8))
    # plt.imshow(vhi_vegetation, cmap=vhi_cmap, norm=vhi_norm, interpolation='nearest') #, vmin=0, vmax=100
    # plt.colorbar()
    # plt.show()
