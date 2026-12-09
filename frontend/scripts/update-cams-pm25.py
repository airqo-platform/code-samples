"""Fetch one CAMS global PM2.5 analysis and publish a Web Mercator overlay.

Run from frontend with: python scripts/update-cams-pm25.py
Requires the already available Python packages numpy, rasterio, and Pillow.
"""

import json
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.features import rasterize
from rasterio.transform import from_bounds
from rasterio.warp import reproject, transform_geom

# Some hosts expose an incompatible system PROJ_LIB (for example PostGIS).
_bundled_proj = Path(rasterio.__file__).parent / "proj_data"
if (_bundled_proj / "proj.db").exists():
    os.environ["PROJ_LIB"] = str(_bundled_proj)
    os.environ["PROJ_DATA"] = str(_bundled_proj)

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "cams"
LAND_GEOMETRY = ROOT / "scripts" / "assets" / "land-110m.geojson"
DATASET = "cams-global-atmospheric-composition-forecasts"
WEB_MERCATOR_LIMIT = 20037508.342789244


def settings():
    values = {}
    env_file = ROOT / ".env.local"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                name, value = line.split("=", 1)
                values[name.strip()] = value.strip().strip('"')
    base = os.environ.get("ADS_API_URL") or values.get("ADS_API_URL")
    key = os.environ.get("ADS_API_KEY") or values.get("ADS_API_KEY")
    if not base or not key:
        raise RuntimeError("ADS_API_URL and ADS_API_KEY must be configured server-side")
    return base.rstrip("/"), key


def api_json(url, key, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=body,
        headers={"PRIVATE-TOKEN": key, "Content-Type": "application/json"},
        method="POST" if body is not None else "GET",
    )
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as error:
        if error.code not in {307, 308}:
            raise
        redirected = error.headers.get("Location", "")
        if urlparse(redirected).hostname != urlparse(url).hostname or not redirected.startswith("https://"):
            raise RuntimeError("ADS redirected to an unexpected host") from error
        request.full_url = redirected
        response = urllib.request.urlopen(request, timeout=60)
    with response:
        return json.load(response)


def latest_slot():
    # Allow CAMS enough time to publish the analysis before submitting a job.
    ready = datetime.now(timezone.utc) - timedelta(hours=18)
    hour = (ready.hour // 6) * 6
    return ready.replace(hour=hour, minute=0, second=0, microsecond=0)


def retrieve_grib(base, key, slot, target):
    request = {
        "inputs": {
            "date": slot.strftime("%Y-%m-%d"),
            "time": slot.strftime("%H:00"),
            "leadtime_hour": "0",
            "type": "analysis",
            "variable": "particulate_matter_2.5um",
            "format": "grib",
        }
    }
    job = api_json(f"{base}/retrieve/v1/processes/{DATASET}/execute/", key, request)
    job_id = job.get("jobID")
    if not job_id:
        raise RuntimeError("ADS did not return a job ID")

    deadline = time.monotonic() + 45 * 60
    while time.monotonic() < deadline:
        job = api_json(f"{base}/retrieve/v1/jobs/{job_id}", key)
        status = job.get("status")
        if status == "successful":
            break
        if status in {"failed", "dismissed"}:
            raise RuntimeError(f"ADS job ended with status {status}")
        time.sleep(30)
    else:
        raise TimeoutError("ADS job did not complete within 45 minutes")

    result = api_json(f"{base}/retrieve/v1/jobs/{job_id}/results", key)
    download_url = result.get("asset", {}).get("value", {}).get("href")
    if not download_url or not download_url.startswith("https://"):
        raise RuntimeError("ADS did not provide an HTTPS download")
    with urllib.request.urlopen(download_url, timeout=120) as response, target.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            output.write(chunk)


def render_overlay(source, target):
    size = 2048
    mercator_transform = from_bounds(-WEB_MERCATOR_LIMIT, -WEB_MERCATOR_LIMIT, WEB_MERCATOR_LIMIT, WEB_MERCATOR_LIMIT, size, size)
    concentration = np.full((size, size), np.nan, dtype=np.float32)
    with rasterio.open(source) as dataset:
        if dataset.count < 1 or dataset.crs is None:
            raise RuntimeError("ADS file is missing a georeferenced PM2.5 field")
        reproject(
            source=rasterio.band(dataset, 1),
            destination=concentration,
            src_transform=dataset.transform,
            src_crs=dataset.crs,
            src_nodata=dataset.nodata,
            dst_transform=mercator_transform,
            dst_crs="EPSG:3857",
            dst_nodata=np.nan,
            resampling=Resampling.bilinear,
        )

    # CAMS surface mass concentration is kg/m³; map legend uses µg/m³.
    concentration *= 1_000_000_000
    valid = np.isfinite(concentration) & (concentration >= 0)
    if valid.sum() < size * size * 0.05:
        raise RuntimeError("ADS PM2.5 field has insufficient valid global coverage")
    land = json.loads(LAND_GEOMETRY.read_text(encoding="utf-8"))
    land_mask = rasterize(
        ((transform_geom("EPSG:4326", "EPSG:3857", geometry), 1) for geometry in land["geometries"]),
        out_shape=(size, size),
        transform=mercator_transform,
        fill=0,
        dtype="uint8",
    )
    valid &= land_mask.astype(bool)
    # Match the PM2.5 AQI categories and colors used for stationary sites.
    thresholds = [12, 35.4, 55.4, 150.4, 250.4]
    colors = np.array([
        [168, 224, 95], [253, 214, 75], [255, 155, 87],
        [254, 106, 105], [169, 122, 188], [168, 115, 131],
    ], dtype=np.uint8)
    rgba = np.zeros((size, size, 4), dtype=np.uint8)
    rgba[:, :, :3] = colors[np.searchsorted(thresholds, concentration, side="left")]
    rgba[:, :, 3] = np.where(valid, 205, 0).astype(np.uint8)
    Image.fromarray(rgba, "RGBA").save(target)


def main():
    base, key = settings()
    slot = latest_slot()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        grib = Path(directory) / "pm25.grib"
        png = Path(directory) / "pm25.png"
        retrieve_grib(base, key, slot, grib)
        render_overlay(grib, png)
        staged = OUTPUT / "latest.tmp.png"
        shutil.copyfile(png, staged)
        staged.replace(OUTPUT / "latest.png")
    metadata = {
        "validTime": slot.isoformat().replace("+00:00", "Z"),
        "unit": "µg/m³",
        "source": "CAMS global atmospheric composition analysis",
    }
    (OUTPUT / "latest.json").write_text(json.dumps(metadata), encoding="utf-8")
    print(f"Published CAMS PM2.5 analysis for {metadata['validTime']}")


if __name__ == "__main__":
    main()
