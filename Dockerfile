# Use official GDAL image which is pre-configured
FROM ghcr.io/osgeo/gdal:ubuntu-small-3.11.4

# Install build dependencies
RUN apt-get update && apt-get install -y \
    python3-pip \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Set up Python environment
WORKDIR /app

# We install dependencies via pip directly to avoid compilation issues inside poetry
# and to leverage the pre-installed gdal python bindings in the image.
RUN pip3 install --no-cache-dir \
    "numpy<2" \
    quantized-mesh-encoder \
    --break-system-packages

# Copy source code
COPY src/ /app/src/

# Environment variables
ENV PYTHONUNBUFFERED=1
ENV SOURCE_DIR=/source
ENV DEST_DIR=/dest
ENV PYTHONPATH=/app/src

CMD ["python3", "-m", "python_dem_cesium.main"]
