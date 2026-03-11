# src/python_dem_cesium/main.py from https://github.com/sgofferj/python-dem-cesium
#
# Copyright Stefan Gofferje
#
# Licensed under the Gnu General Public License Version 3 or higher (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at https://www.gnu.org/licenses/gpl-3.0.en.html

"""
Pure Python terrain tiler for Cesium - Final Robust Architecture.
"""

import os
import math
import logging
import json
import argparse
import io
import multiprocessing
import gzip
from typing import Tuple, Iterator, Dict, List, Optional, Any
from functools import lru_cache
import numpy as np
from osgeo import gdal, osr  # type: ignore
from quantized_mesh_encoder import encode  # type: ignore


# Configure logging
class FlushHandler(logging.StreamHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[FlushHandler()],
)
logger = logging.getLogger(__name__)

TILE_SIZE = 65

# Globals for worker processes
_DS_NATIVE: Optional[gdal.Dataset] = None
_DATASET_EXTENT: Optional[Tuple[float, float, float, float]] = None
_SRC_SRS_WKT: Optional[str] = None


@lru_cache(maxsize=1)
def get_indices(h: int, w: int) -> np.ndarray:
    """Precompute and cache mesh indices."""
    i = np.arange(h - 1)
    j = np.arange(w - 1)
    ii, jj = np.meshgrid(i, j, indexing="ij")
    v0 = ii * w + jj
    v1 = v0 + 1
    v2 = (ii + 1) * w + jj
    v3 = (ii + 1) * w + (jj + 1)
    tri1 = np.stack([v0, v2, v1], axis=-1)
    tri2 = np.stack([v1, v2, v3], axis=-1)
    return np.concatenate([tri1.reshape(-1, 3), tri2.reshape(-1, 3)], axis=0).astype(np.uint32)


def reorder_mesh(positions: np.ndarray, indices: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Reorder vertices for ATAK compliance."""
    new_indices = np.empty_like(indices)
    new_positions = np.empty_like(positions)
    mapping: Dict[int, int] = {}
    next_idx = 0
    flat_indices = indices.ravel()
    new_flat_indices = new_indices.ravel()
    for i, old_idx in enumerate(flat_indices):
        if old_idx not in mapping:
            mapping[old_idx] = next_idx
            new_positions[next_idx] = positions[old_idx]
            next_idx += 1
        new_flat_indices[i] = mapping[old_idx]
    return new_positions[:next_idx], new_indices


def get_tile_bounds(z: int, x: int, y: int) -> Tuple[float, float, float, float]:
    """Calculate geographic bounds of a TMS tile in degrees (EPSG:4326)."""
    tiles_at_zoom_x = 2 ** (z + 1)
    tiles_at_zoom_y = 2**z
    res_x = 360.0 / tiles_at_zoom_x
    res_y = 180.0 / tiles_at_zoom_y
    min_lon = -180.0 + x * res_x
    max_lon = min_lon + res_x
    min_lat = -90.0 + y * res_y
    max_lat = min_lat + res_y
    return min_lon, min_lat, max_lon, max_lat


def get_intersecting_tiles(
    extent: Tuple[float, float, float, float], z: int
) -> Iterator[Tuple[int, int]]:
    """Yield tiles that intersect the extent (min_lon, min_lat, max_lon, max_lat)."""
    tiles_at_zoom_x = 2 ** (z + 1)
    tiles_at_zoom_y = 2**z
    res_x = 360.0 / tiles_at_zoom_x
    res_y = 180.0 / tiles_at_zoom_y
    start_x = max(0, int(math.floor((extent[0] + 180.0) / res_x)))
    end_x = min(tiles_at_zoom_x - 1, int(math.floor((extent[2] + 180.0) / res_x)))
    start_y = max(0, int(math.floor((extent[1] + 90.0) / res_y)))
    end_y = min(tiles_at_zoom_y - 1, int(math.floor((extent[3] + 90.0) / res_y)))
    for tx in range(start_x, end_x + 1):
        for ty in range(start_y, end_y + 1):
            yield tx, ty


def generate_grid_mesh(
    bounds: Tuple[float, float, float, float], data: np.ndarray
) -> Tuple[np.ndarray, np.ndarray]:
    """Generate mesh vertices and indices."""
    min_lon, min_lat, max_lon, max_lat = bounds
    h, w = data.shape
    lons = np.linspace(min_lon, max_lon, w)
    lats = np.linspace(max_lat, min_lat, h)
    lon_2d, lat_2d = np.meshgrid(lons, lats)
    positions = np.empty((h * w, 3), dtype=np.float64)
    positions[:, 0] = lon_2d.ravel()
    positions[:, 1] = lat_2d.ravel()
    positions[:, 2] = data.ravel()
    indices = get_indices(h, w)
    return positions, indices


def worker_init(
    native_vrt_xml: bytes,
    src_srs_wkt: str,
    cache_size: str,
    extent: Tuple[float, float, float, float],
) -> None:
    """Initialize worker by opening the native mosaic VRT from XML."""
    global _DS_NATIVE, _DATASET_EXTENT, _SRC_SRS_WKT
    worker_pid = multiprocessing.current_process().pid
    logger.info("Worker[%d]: Initializing GDAL with cache %sMB", worker_pid, cache_size)
    gdal.UseExceptions()
    gdal.SetConfigOption("GDAL_CACHEMAX", cache_size)
    gdal.SetConfigOption("VRT_SHARED_SOURCE", "0")

    vrt_mem_path = f"/vsimem/native_mosaic_{worker_pid}.vrt"
    gdal.FileFromMemBuffer(vrt_mem_path, native_vrt_xml)
    _DS_NATIVE = gdal.Open(vrt_mem_path)
    _SRC_SRS_WKT = src_srs_wkt
    _DATASET_EXTENT = extent


def worker_task(args: Tuple[int, int, int, str, bool]) -> Tuple[bool, int, int, int]:
    """Worker task to process a single tile."""
    z, x, y, dest_dir, skip_existing = args
    worker_pid = multiprocessing.current_process().pid

    if skip_existing:
        output_path = os.path.join(dest_dir, str(z), str(x), f"{y}.terrain")
        if os.path.exists(output_path):
            logger.info(
                "Worker[%d]: Finished tile %d/%d/%d (Skipped - Existing)", worker_pid, z, x, y
            )
            return True, z, x, y

    logger.info("Worker[%d]: Processing tile %d/%d/%d", worker_pid, z, x, y)
    try:
        res = process_tile(z, x, y, dest_dir)
        if not res:
            logger.info("Worker[%d]: Finished tile %d/%d/%d (No data)", worker_pid, z, x, y)
        return res, z, x, y
    except Exception as e:
        logger.error("Worker[%d]: Tile %d/%d/%d failed: %s", worker_pid, z, x, y, e, exc_info=True)
        return False, z, x, y


def process_tile(z: int, x: int, y: int, dest_dir: str) -> bool:
    """Read DEM data and encode it as a quantized-mesh terrain terrain tile."""
    if _DS_NATIVE is None or _DATASET_EXTENT is None:
        return False

    bounds = get_tile_bounds(z, x, y)
    worker_pid = multiprocessing.current_process().pid

    # Step 1: Intersection check
    inter_min_lon = max(bounds[0], _DATASET_EXTENT[0])
    inter_min_lat = max(bounds[1], _DATASET_EXTENT[1])
    inter_max_lon = min(bounds[2], _DATASET_EXTENT[2])
    inter_max_lat = min(bounds[3], _DATASET_EXTENT[3])

    if inter_min_lon >= inter_max_lon or inter_min_lat >= inter_max_lat:
        if z == 0:
            data = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
            nodata = -9999
        else:
            return False
    else:
        try:
            # Step 2: The SRS Bridge
            # We use Warp to jump from Native (meters) to Degrees (4326)
            # Use Bilinear for the Warp step to avoid the 778GB Average accumulation buffer OOM

            if z < 8:
                # Tiered approach for low zoom levels to capture peaks
                # Warp only the intersection area to a 1024px buffer
                mid_ds = gdal.Warp(
                    "",
                    _DS_NATIVE,
                    format="MEM",
                    outputBounds=[inter_min_lon, inter_min_lat, inter_max_lon, inter_max_lat],
                    width=1024,
                    height=1024,
                    srcSRS=_SRC_SRS_WKT,
                    dstSRS="EPSG:4326",
                    resampleAlg=gdal.GRA_Bilinear,
                )
                if mid_ds:
                    # Translate to final size with Average resampler to catch peaks
                    out_ds = gdal.Translate(
                        "",
                        mid_ds,
                        format="MEM",
                        outputBounds=[bounds[0], bounds[1], bounds[2], bounds[3]],
                        width=TILE_SIZE,
                        height=TILE_SIZE,
                        resampleAlg=gdal.GRA_Average,
                    )
                    del mid_ds
                else:
                    out_ds = None
            else:
                # Direct Warp for high zoom levels
                out_ds = gdal.Warp(
                    "",
                    _DS_NATIVE,
                    format="MEM",
                    outputBounds=[bounds[0], bounds[1], bounds[2], bounds[3]],
                    width=TILE_SIZE,
                    height=TILE_SIZE,
                    srcSRS=_SRC_SRS_WKT,
                    dstSRS="EPSG:4326",
                    resampleAlg=gdal.GRA_Bilinear,
                )

            if out_ds:
                band = out_ds.GetRasterBand(1)
                data = band.ReadAsArray()
                nodata = band.GetNoDataValue()
                del band
                del out_ds
            else:
                if z == 0:
                    data = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
                    nodata = -9999
                else:
                    return False
        except Exception as e:
            logger.debug("GDAL Error: %s", e)
            if z == 0:
                data = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
                nodata = -9999
            else:
                return False

    if data is None or data.size == 0:
        return False

    if nodata is None:
        nodata = -9999
    mask = (data > nodata).astype(np.uint8)
    if np.max(mask) == 0:
        if z == 0:
            data = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
            d_min, d_max = 0.0, 0.0
        else:
            return False
    else:
        d_min, d_max = float(np.min(data[mask > 0])), float(np.max(data[mask > 0]))

    data[mask == 0] = 0
    data[~np.isfinite(data)] = 0
    positions, indices = generate_grid_mesh(bounds, data)
    positions, indices = reorder_mesh(positions, indices)

    terrain_dir = os.path.join(dest_dir, str(z), str(x))
    os.makedirs(terrain_dir, exist_ok=True)
    output_path = os.path.join(terrain_dir, f"{y}.terrain")

    buf = io.BytesIO()
    encode(buf, positions, indices, bounds=bounds)
    with open(output_path, "wb") as f:
        f.write(gzip.compress(buf.getvalue()))

    logger.info(
        "Worker[%d]: Finished tile %d/%d/%d - Range: [%.1f, %.1f]",
        worker_pid,
        z,
        x,
        y,
        d_min,
        d_max,
    )
    return True


def get_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cesium Terrain Tiler")
    parser.add_argument("--source", default=os.environ.get("SOURCE_DIR", "/source"))
    parser.add_argument("--dest", default=os.environ.get("DEST_DIR", "/dest"))
    parser.add_argument(
        "--workers",
        type=int,
        default=int(os.environ.get("WORKERS", multiprocessing.cpu_count() // 2)),
    )
    parser.add_argument("--max-zoom", type=int, default=int(os.environ.get("MAX_ZOOM", "14")))
    parser.add_argument("--cache-size", default=os.environ.get("CACHE_SIZE", "512"))
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        default=os.environ.get("SKIP_EXISTING", "false").lower() == "true",
    )
    return parser.parse_args()


def main() -> None:
    args = get_args()
    gdal.UseExceptions()

    if not os.path.exists(args.source):
        logger.error("Source directory %s does not exist", args.source)
        return

    logger.info("Scanning TIFF files and detecting SRS...")
    tiff_files = [
        os.path.join(args.source, f)
        for f in os.listdir(args.source)
        if f.lower().endswith((".tif", ".tiff"))
    ]
    if not tiff_files:
        logger.error("No TIFF files found.")
        return
    tiff_files.sort()

    first_ds = gdal.Open(tiff_files[0])
    src_srs_wkt = first_ds.GetProjection()
    src_srs = osr.SpatialReference()
    src_srs.ImportFromWkt(src_srs_wkt)
    src_srs_name = f"{src_srs.GetAttrValue('AUTHORITY', 0)}:{src_srs.GetAttrValue('AUTHORITY', 1)}"
    logger.info("Detected Source SRS: %s", src_srs_name)

    # Master Mosaic VRT in native SRS
    vrt_mem_path = "/vsimem/master_native.vrt"
    gdal.BuildVRT(vrt_mem_path, tiff_files, outputSRS=src_srs_wkt)
    master_ds = gdal.Open(vrt_mem_path)

    # Calculate WGS84 Extent via points
    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromEPSG(4326)
    dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tx = osr.CoordinateTransformation(src_srs, dst_srs)
    gt = master_ds.GetGeoTransform()
    x_min, y_max = gt[0], gt[3]
    x_max, y_min = gt[0] + master_ds.RasterXSize * gt[1], gt[3] + master_ds.RasterYSize * gt[5]
    ul = tx.TransformPoint(x_min, y_max)
    lr = tx.TransformPoint(x_max, y_min)
    extent = (ul[0], lr[1], lr[0], ul[1])
    logger.info("Dataset extent (WGS84): %s", extent)

    # XML for workers
    vsif = gdal.VSIFOpenL(vrt_mem_path, "rb")
    gdal.VSIFSeekL(vsif, 0, 2)
    vrt_size = gdal.VSIFTellL(vsif)
    gdal.VSIFSeekL(vsif, 0, 0)
    vrt_xml = gdal.VSIFReadL(1, vrt_size, vsif)
    gdal.VSIFCloseL(vsif)

    level_stats: Dict[int, List[int]] = {}
    logger.info("Starting tiling with %d workers, Global Task Generator...", args.workers)

    def all_tasks_generator() -> Iterator[Tuple[int, int, int, str, bool]]:
        for z in range(args.max_zoom + 1):
            if z == 0:
                tile_iter = iter([(0, 0), (1, 0)])
            else:
                tile_iter = get_intersecting_tiles(extent, z)
            for tx, ty in tile_iter:
                yield (z, tx, ty, args.dest, args.skip_existing)

    with multiprocessing.Pool(
        processes=args.workers,
        initializer=worker_init,
        initargs=(vrt_xml, src_srs_wkt, args.cache_size, extent),
        maxtasksperchild=50,
    ) as pool:
        processed = 0
        for res, fz, fx, fy in pool.imap_unordered(worker_task, all_tasks_generator(), chunksize=1):
            processed += 1
            if res:
                if fz not in level_stats:
                    level_stats[fz] = [fx, fx, fy, fy]
                else:
                    s = level_stats[fz]
                    s[0], s[1] = min(s[0], fx), max(s[1], fx)
                    s[2], s[3] = min(s[2], fy), max(s[3], fy)
            if processed % 1000 == 0:
                logger.info("Processed %d tasks total...", processed)

    # layer.json
    avail_list: List[List[Dict[str, int]]] = []
    for fz in range(args.max_zoom + 1):
        if fz in level_stats:
            s = level_stats[fz]
            avail_list.append(
                [{"startX": int(s[0]), "endX": int(s[1]), "startY": int(s[2]), "endY": int(s[3])}]
            )
        else:
            avail_list.append([])

    layer_info = {
        "format": "quantized-mesh-1.0",
        "scheme": "tms",
        "tiles": ["{z}/{x}/{y}.terrain"],
        "minzoom": 0,
        "maxzoom": args.max_zoom,
        "bounds": list(extent),
        "available": avail_list,
    }
    with open(os.path.join(args.dest, "layer.json"), "w", encoding="utf-8") as f:
        json.dump(layer_info, f)
    logger.info("Tiling complete!")


if __name__ == "__main__":
    main()
