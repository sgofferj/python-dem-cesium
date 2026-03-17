# src/python_dem_cesium/main.py from https://github.com/sgofferj/python-dem-cesium
#
# Copyright Stefan Gofferje
#
# Licensed under the Gnu General Public License Version 3 or higher (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at https://www.gnu.org/licenses/gpl-3.0.en.html

"""
Pure Python terrain tiler for Cesium - Pure Geometry Edition.
Hybrid Edition: Low-res overview for Z0-8, Surgical VRT for Z9+.
"""

import os
import math
import logging
import json
import argparse
import io
import multiprocessing
import gzip
from typing import Tuple, Iterator, Optional
from functools import lru_cache
import numpy as np
from osgeo import gdal, osr  # type: ignore
from quantized_mesh_encoder import encode  # type: ignore


# Configure logging
class FlushHandler(logging.StreamHandler):  # type: ignore
    """Custom logging handler that flushes after every emit."""

    # pylint: disable=too-few-public-methods

    def emit(self, record: logging.LogRecord) -> None:
        """Emit a record and flush the stream."""
        super().emit(record)
        self.flush()


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[FlushHandler()],
)
logger = logging.getLogger(__name__)

TILE_SIZE = 65
NODATA_VALUE = -9999.0
MIN_PROC_ZOOM = 9  # Switch point between Overview and VRT
OVERVIEW_RES_METERS = 100  # Meters per pixel for the overview TIFF

# Globals for worker processes
_DS_NATIVE: Optional[gdal.Dataset] = None
_DS_OVERVIEW: Optional[gdal.Dataset] = None
_DATASET_EXTENT: Optional[Tuple[float, float, float, float]] = None
_SRC_SRS_WKT: Optional[str] = None


@lru_cache(maxsize=1)
def get_indices(h: int, w: int) -> np.ndarray:
    """Precompute and cache mesh indices for CCW winding order."""
    i = np.arange(h - 1)
    j = np.arange(w - 1)
    ii, jj = np.meshgrid(i, j, indexing="ij")
    v0 = ii * w + jj  # TL
    v1 = v0 + 1  # TR
    v2 = (ii + 1) * w + jj  # BL
    v3 = (ii + 1) * w + (jj + 1)  # BR
    tri1 = np.stack([v0, v2, v1], axis=-1)
    tri2 = np.stack([v1, v2, v3], axis=-1)
    return np.concatenate([tri1.reshape(-1, 3), tri2.reshape(-1, 3)], axis=0).astype(np.uint32)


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


def get_level_range(extent: Tuple[float, float, float, float], z: int) -> Tuple[int, int, int, int]:
    """Calculate the rectangular tile range for a given level."""
    tiles_at_zoom_x = 2 ** (z + 1)
    tiles_at_zoom_y = 2**z
    res_x = 360.0 / tiles_at_zoom_x
    res_y = 180.0 / tiles_at_zoom_y
    eps = 1e-9
    start_x = max(0, int(math.floor((extent[0] + 180.0 + eps) / res_x)))
    end_x = min(tiles_at_zoom_x - 1, int(math.floor((extent[2] + 180.0 - eps) / res_x)))
    start_y = max(0, int(math.floor((extent[1] + 90.0 + eps) / res_y)))
    end_y = min(tiles_at_zoom_y - 1, int(math.floor((extent[3] + 90.0 - eps) / res_y)))
    return start_x, end_x, start_y, end_y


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
    native_vrt_path: str,
    overview_tif_path: str,
    src_srs_wkt: str,
    cache_size: str,
    extent: Tuple[float, float, float, float],
) -> None:
    """Initialize worker process by opening data sources."""
    # pylint: disable=global-statement
    global _DS_NATIVE, _DS_OVERVIEW, _DATASET_EXTENT, _SRC_SRS_WKT
    worker_pid = multiprocessing.current_process().pid
    logger.info("Worker[%d]: Initializing GDAL", worker_pid)
    gdal.UseExceptions()
    gdal.SetConfigOption("GDAL_CACHEMAX", cache_size)
    gdal.SetConfigOption("VRT_SHARED_SOURCE", "0")
    gdal.SetConfigOption("GDAL_VRT_MAX_SUBDATASETS", "15000")

    _DS_NATIVE = gdal.Open(native_vrt_path)
    if os.path.exists(overview_tif_path):
        _DS_OVERVIEW = gdal.Open(overview_tif_path)
    _SRC_SRS_WKT = src_srs_wkt
    _DATASET_EXTENT = extent


def worker_task(args: Tuple[int, int, int, str, bool]) -> bool:
    """Worker task wrapper."""
    z, x, y, dest_dir, skip_existing = args
    output_path = os.path.join(dest_dir, str(z), str(x), f"{y}.terrain")
    if skip_existing and os.path.exists(output_path):
        logger.info("Worker[%d]: Finished tile %d/%d/%d (Skipped)", os.getpid(), z, x, y)
        return True

    try:
        return process_tile(z, x, y, dest_dir)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error("Worker[%d] error on %d/%d/%d: %s", os.getpid(), z, x, y, e, exc_info=True)
        return False


def process_tile(z: int, x: int, y: int, dest_dir: str) -> bool:
    """Extract, clean, and encode a single terrain tile."""
    # pylint: disable=too-many-locals
    if _DS_NATIVE is None or _DATASET_EXTENT is None:
        return False

    worker_pid = os.getpid()
    logger.info("Worker[%d]: Processing tile %d/%d/%d", worker_pid, z, x, y)
    bounds = get_tile_bounds(z, x, y)

    # Check intersection
    tile_intersects = not (
        bounds[0] > _DATASET_EXTENT[2]
        or bounds[2] < _DATASET_EXTENT[0]
        or bounds[1] > _DATASET_EXTENT[3]
        or bounds[3] < _DATASET_EXTENT[1]
    )

    if not tile_intersects:
        data = np.zeros((TILE_SIZE, TILE_SIZE), dtype=np.float32)
        d_min, d_max = 0.0, 0.0
        is_padding = True
    else:
        is_padding = False
        try:
            # HYBRID LOGIC:
            # Use Overview TIFF for Z < 9 (fast, constant RAM)
            # Use Native VRT for Z >= 9 (surgical, only opens few files)
            source_ds = _DS_OVERVIEW if (z < MIN_PROC_ZOOM and _DS_OVERVIEW) else _DS_NATIVE
            source_srs = "EPSG:4326" if (z < MIN_PROC_ZOOM and _DS_OVERVIEW) else _SRC_SRS_WKT

            out_ds = gdal.Warp(
                "",
                source_ds,
                format="MEM",
                outputBounds=[bounds[0], bounds[1], bounds[2], bounds[3]],
                width=TILE_SIZE,
                height=TILE_SIZE,
                srcSRS=source_srs,
                dstSRS="EPSG:4326",
                resampleAlg=gdal.GRA_Bilinear,
                srcNodata=NODATA_VALUE,
                dstNodata=NODATA_VALUE,
            )

            if out_ds:
                data = out_ds.ReadAsArray().astype(np.float32)
                del out_ds
            else:
                data = np.full((TILE_SIZE, TILE_SIZE), NODATA_VALUE, dtype=np.float32)
        except Exception:  # pylint: disable=broad-exception-caught
            data = np.full((TILE_SIZE, TILE_SIZE), NODATA_VALUE, dtype=np.float32)

        data[~np.isfinite(data)] = NODATA_VALUE
        valid_mask = data > (NODATA_VALUE + 1.0)

        if np.any(valid_mask):
            d_min = float(np.min(data[valid_mask]))
            d_max = float(np.max(data[valid_mask]))
            data[~valid_mask] = d_min
        else:
            d_min, d_max = 0.0, 0.0
            data[:] = 0.0

    if not (math.isfinite(d_min) and math.isfinite(d_max)):
        d_min, d_max = 0.0, 0.0
        data[:] = 0.0

    positions, indices = generate_grid_mesh(bounds, data)
    buf = io.BytesIO()
    encode(buf, positions, indices, bounds=bounds)

    terrain_dir = os.path.join(dest_dir, str(z), str(x))
    os.makedirs(terrain_dir, exist_ok=True)
    output_path = os.path.join(terrain_dir, f"{y}.terrain")
    with open(output_path, "wb") as f:
        f.write(gzip.compress(buf.getvalue()))

    msg_type = "Padding" if is_padding else "Finished"
    logger.info(
        "Worker[%d]: %s tile %d/%d/%d - Range: [%.1f, %.1f]",
        worker_pid,
        msg_type,
        z,
        x,
        y,
        d_min,
        d_max,
    )
    return True


def task_generator(
    max_zoom: int, extent: Tuple[float, float, float, float], dest_dir: str, skip_existing: bool
) -> Iterator[Tuple[int, int, int, str, bool]]:
    """Yield tasks to avoid loading everything into memory."""
    for z in range(max_zoom + 1):
        if z == 0:
            sx, ex, sy, ey = 0, 1, 0, 0
        else:
            sx, ex, sy, ey = get_level_range(extent, z)

        logger.info(
            "Level %d: Planned %d tiles (X:%d-%d, Y:%d-%d)",
            z,
            (ex - sx + 1) * (ey - sy + 1),
            sx,
            ex,
            sy,
            ey,
        )
        for tx in range(sx, ex + 1):
            for ty in range(sy, ey + 1):
                yield (z, tx, ty, dest_dir, skip_existing)


def main() -> None:
    """Main entry point for the terrain tiler."""
    # pylint: disable=too-many-locals, too-many-statements
    parser = argparse.ArgumentParser(description="Cesium Terrain Tiler")
    parser.add_argument("--source", default=os.environ.get("SOURCE_DIR", "/source"))
    parser.add_argument("--dest", default=os.environ.get("DEST_DIR", "/dest"))
    parser.add_argument("--workers", type=int, default=int(os.environ.get("WORKERS", "4")))
    parser.add_argument("--max-zoom", type=int, default=int(os.environ.get("MAX_ZOOM", "14")))
    parser.add_argument("--cache-size", default=os.environ.get("CACHE_SIZE", "512"))
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        default=os.environ.get("SKIP_EXISTING", "false").lower() == "true",
    )
    args = parser.parse_args()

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

    # 1. Build Native VRT
    native_vrt_path = os.path.join(args.dest, "native.vrt")
    logger.info("Building Native VRT: %s", native_vrt_path)
    gdal.BuildVRT(native_vrt_path, tiff_files, srcNodata=NODATA_VALUE, VRTNodata=NODATA_VALUE)

    # 2. Build Low-Res Overview TIFF for Z0-8 (Mountain-friendly)
    overview_tif_path = os.path.join(args.dest, "overview_lowres.tif")
    if not os.path.exists(overview_tif_path):
        logger.info("Building 100m Overview TIFF (for Z0-8 features)...")
        # Approx 100m in degrees (1 deg ~ 111km)
        overview_res_deg = OVERVIEW_RES_METERS / 111320.0
        logger.info("Overview resolution: %.6f degrees", overview_res_deg)

        # Use Average resampling to ensure high-res peaks aren't lost
        gdal.Warp(
            overview_tif_path,
            native_vrt_path,
            format="GTiff",
            xRes=overview_res_deg,
            yRes=overview_res_deg,
            dstSRS="EPSG:4326",
            srcSRS=src_srs_wkt,
            resampleAlg=gdal.GRA_Average,
            srcNodata=NODATA_VALUE,
            dstNodata=NODATA_VALUE,
            creationOptions=["COMPRESS=LZW", "TILED=YES", "BIGTIFF=IF_NEEDED"],
        )

    # 3. Calculate Extent in WGS84
    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromEPSG(4326)
    dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    tx = osr.CoordinateTransformation(src_srs, dst_srs)

    master_ds = gdal.Open(native_vrt_path)
    gt = master_ds.GetGeoTransform()
    x_min, y_max = gt[0], gt[3]
    x_max, y_min = gt[0] + master_ds.RasterXSize * gt[1], gt[3] + master_ds.RasterYSize * gt[5]
    ul = tx.TransformPoint(x_min, y_max)
    lr = tx.TransformPoint(x_max, y_min)
    extent = (ul[0], lr[1], lr[0], ul[1])
    logger.info("Dataset extent (WGS84): %s", extent)

    # 4. Multiprocessing Pool
    with multiprocessing.Pool(
        processes=args.workers,
        initializer=worker_init,
        initargs=(native_vrt_path, overview_tif_path, src_srs_wkt, args.cache_size, extent),
        maxtasksperchild=50,
    ) as pool:
        processed = 0
        for _ in pool.imap_unordered(
            worker_task,
            task_generator(args.max_zoom, extent, args.dest, args.skip_existing),
            chunksize=1,
        ):
            processed += 1
            if processed % 1000 == 0:
                logger.info("Processed %d tasks...", processed)

    # Finalize layer.json
    avail_list = []
    for z in range(args.max_zoom + 1):
        sx, ex, sy, ey = (0, 1, 0, 0) if z == 0 else get_level_range(extent, z)
        avail_list.append(
            [{"startX": int(sx), "endX": int(ex), "startY": int(sy), "endY": int(ey)}]
        )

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
