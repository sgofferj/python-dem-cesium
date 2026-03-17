# python-dem-cesium

Pure Python terrain tiler for Cesium - Optimized for Low Memory and Large Datasets.

This tool processes Digital Elevation Model (DEM) data (GeoTIFF) into Cesium's `quantized-mesh-1.0` format. It is designed to handle large datasets efficiently by using parallel processing and optimized vector operations while keeping memory usage under control.

## Features

- **Hybrid VRT Strategy:** Uses a generated 100m resolution Overview TIFF for low zooms (Z0-8) and a surgical VRT for high zooms (Z9+) to balance memory usage and detail.
- **Memory-Efficient Parallelism:** Utilizes `multiprocessing.Pool` with `maxtasksperchild` to periodically restart workers and clear GDAL caches, preventing memory leaks on large datasets.
- **Optimized VRT Handling:** Uses a pre-warped (EPSG:4326) VRT model to minimize re-projection overhead in worker processes.
- **Level 0 Reliability:** Guarantees generation of root tiles `(0,0)` and `(1,0)` at Zoom 0 with a flat sea-level fallback (or overview data), ensuring Cesium always has a valid entry point.
- **Vectorized Mesh Generation:** Optimized vertex and index calculation using NumPy and `quantized-mesh-encoder`.
- **Intelligent Resource Scaling:** Automatically detects system RAM and CPU count to set stable default worker and cache limits.
...
### Usage (Docker)
When running via Docker, ensure the destination directory is writable. You can use `-u $(id -u):$(id -g)` to map permissions correctly:

```bash
docker run -it --rm \
  -u $(id -u):$(id -g) \
  -v /path/to/dem:/source \
  -v /path/to/output:/dest \
  python-dem-cesium:test
```

## Installation

This project uses [Poetry](https://python-poetry.org/) for dependency management.

```bash
cd python-dem-cesium
poetry install
```

## Usage

```bash
poetry run python -m python_dem_cesium.main [OPTIONS]
```

### Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `--source` | `/source` | Directory containing source GeoTIFF files (`.tif`, `.tiff`). Can also be set via `SOURCE_DIR`. |
| `--dest` | `/dest` | Directory where output will be saved. Can also be set via `DEST_DIR`. |
| `--workers` | auto | Number of parallel processes. Can also be set via `WORKERS`. |
| `--max-zoom` | `14` | The maximum zoom level to generate. Can also be set via `MAX_ZOOM`. |
| `--cache-size`| auto | `GDAL_CACHEMAX` in MB per worker. Can also be set via `CACHE_SIZE`. |

## Environment Variables

- `SOURCE_DIR`: Alternative to `--source`.
- `DEST_DIR`: Alternative to `--dest`.
- `WORKERS`: Alternative to `--workers`.
- `MAX_ZOOM`: Alternative to `--max-zoom`.
- `CACHE_SIZE`: Alternative to `--cache-size`.

## Output Structure

The tool generates a TMS-style directory structure:
- `layer.json`: Metadata for Cesium terrain provider.
- `{z}/{x}/{y}.terrain`: Quantized mesh tiles (gzipped).
