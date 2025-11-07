#!/usr/bin/env python3
"""Pull forest soil pH values from the WSL SoilMaps service.

The service exposes a grouped raster layer (id 28) with pH predictions for
several depth intervals. Each child layer (ids 29-34) is classified into seven
classes; the identify endpoint returns both the class index and the predicted pH
value at a point. This script automates querying a grid of points and stores the
results as tidy rows in a CSV file.

Example usage (CSV, bounding box in LV03 / EPSG:21781 metres):

    python scripts/scrape_ph.py --bbox-lv03 520000 150000 560000 190000 \
        --spacing 500 --out data/ph_samples.csv

Example usage (GeoJSON, transform points to WGS84):

    python scripts/scrape_ph.py --bbox-wgs84 8.4 46.6 8.8 46.9 \
        --spacing 500 --format geojson --out data/ph_samples.geojson \
        --geojson-crs EPSG:4326

Example usage (bounding box provided in WGS84 but keep output in LV03):

    python scripts/scrape_ph.py --bbox-wgs84 8.4 46.6 8.8 46.9 \
        --spacing 500 --out data/ph_samples.csv

Notes
-----
* Respect the source by keeping the sampling grid reasonable (avoid requesting
    millions of points) and consider providing a delay with ``--delay-seconds``.
* GeoJSON output is streamed so it can be hosted as a static file or served via
    any web server to mimic a lightweight WFS endpoint.
* Use ``--out -`` to stream results to stdout (handy for piping into other
    tooling or HTTP responses).
* The ArcGIS map service responds with "NoData" outside the forest mask.
* Class indices follow the order published in the legend (0 = "< 4.0", ...).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import requests

try:
    from pyproj import Transformer
except ImportError:  # pragma: no cover - optional dependency
    Transformer = None  # type: ignore

BASE_URL = "https://gese.wsl.ch/arcgis/rest/services/soilmaps/SoilMaps_EN/MapServer"
PH_GROUP_ID = 28
PH_LAYER_DEPTHS: Dict[int, str] = {
    29: "0-5 cm",
    30: "5-15 cm",
    31: "15-30 cm",
    32: "30-60 cm",
    33: "60-100 cm",
    34: "100-200 cm",
}
# Class index -> (label, lower bound, upper bound)
# Bounds are inclusive of the lower threshold and exclusive of the upper one,
# except for the final "> 6.5" class.
PH_CLASSES: Dict[int, Tuple[str, Optional[float], Optional[float]]] = {
    0: ("< 4.0", None, 4.0),
    1: ("4.0 - 4.5", 4.0, 4.5),
    2: ("4.5 - 5.0", 4.5, 5.0),
    3: ("5.0 - 5.5", 5.0, 5.5),
    4: ("5.5 - 6.0", 5.5, 6.0),
    5: ("6.0 - 6.5", 6.0, 6.5),
    6: ("> 6.5", 6.5, None),
}

IDENTIFY_URL = f"{BASE_URL}/identify"
# The identify operation needs a map extent and image display size. Using the
# full data extent with a static display size works well for point queries.
SERVICE_EXTENT = (486087.5, 75562.5, 833112.5, 295512.5)
IMAGE_DISPLAY = "1600,1031,96"


@dataclass
class IdentifyResult:
    layer_id: int
    depth_label: str
    class_index: int
    class_label: str
    ph_value: float


def classify_from_value(ph_value: float) -> int:
    """Fallback classification when no class index is returned."""
    for idx, (_, lower, upper) in PH_CLASSES.items():
        lower_ok = lower is None or ph_value >= lower
        upper_ok = upper is None or ph_value < upper
        if lower_ok and upper_ok:
            return idx
    # Values outside the published range are unexpected but handle gracefully.
    return max(PH_CLASSES.keys()) if ph_value >= 6.5 else min(PH_CLASSES.keys())


def request_identify(
    easting: float,
    northing: float,
    session: requests.Session,
    layer_ids: Optional[Sequence[int]] = None,
) -> List[IdentifyResult]:
    """Call the identify endpoint for the pH group at a single point."""
    extent = SERVICE_EXTENT
    if layer_ids:
        layers_param = f"all:{','.join(str(i) for i in layer_ids)}"
    else:
        layers_param = f"all:{PH_GROUP_ID}"
    params = {
        "f": "json",
        "geometry": f"{easting},{northing}",
        "geometryType": "esriGeometryPoint",
        "sr": 21781,
        "layers": layers_param,
        "tolerance": 2,
        "mapExtent": f"{extent[0]},{extent[1]},{extent[2]},{extent[3]}",
        "imageDisplay": IMAGE_DISPLAY,
        "returnGeometry": "false",
    }
    response = session.get(IDENTIFY_URL, params=params, timeout=30)
    response.raise_for_status()
    payload = response.json()

    results: List[IdentifyResult] = []
    for item in payload.get("results", []):
        layer_id = item.get("layerId")
        attributes = item.get("attributes") or {}
        raw_value = attributes.get("Classify.Pixel Value")
        if not raw_value or raw_value == "NoData":
            continue
        try:
            ph_value = float(raw_value)
        except (TypeError, ValueError):
            continue

        class_raw = attributes.get("Classify.Class value")
        try:
            class_index = int(class_raw)
        except (TypeError, ValueError):
            class_index = classify_from_value(ph_value)
        class_label, _, _ = PH_CLASSES.get(class_index, ("Unknown", None, None))

        depth_label = PH_LAYER_DEPTHS.get(layer_id)
        if depth_label is None:
            # Ignore other layers returned by the identify operation.
            continue

        results.append(IdentifyResult(layer_id, depth_label, class_index, class_label, ph_value))
    if layer_ids:
        allowed = set(layer_ids)
        results = [item for item in results if item.layer_id in allowed]
    return results


def generate_lv03_grid(extent: Sequence[float], spacing: float) -> Iterator[Tuple[float, float]]:
    """Yield (easting, northing) pairs for a regular grid."""
    xmin, ymin, xmax, ymax = extent
    x = xmin
    while x <= xmax + 1e-6:
        y = ymin
        while y <= ymax + 1e-6:
            yield x, y
            y += spacing
        x += spacing


def depth_slug(depth_label: str) -> str:
    slug = depth_label.lower().replace("cm", "cm")
    slug = re.sub(r"[^0-9a-z]+", "_", slug).strip("_")
    return slug or "depth"


def make_geojson_transformer(target_crs: str) -> Optional[Any]:
    normalized = target_crs.strip().upper()
    if normalized in {"EPSG:21781", "EPSG:CH1903", "EPSG:CH1903_LV03"}:
        return None
    if Transformer is None:
        raise RuntimeError(
            "pyproj is required for GeoJSON output when reprojecting. Install it with 'pip install pyproj'."
        )
    return Transformer.from_crs("EPSG:21781", normalized, always_xy=True)


def build_geojson_feature(
    easting: float,
    northing: float,
    results: Sequence[IdentifyResult],
    transformer: Optional[Any],
) -> Dict[str, object]:
    if transformer is None:
        x, y = easting, northing
    else:
        x, y = transformer.transform(easting, northing)

    properties: Dict[str, object] = {
        "easting_lv03": round(easting, 2),
        "northing_lv03": round(northing, 2),
    }

    for result in results:
        slug = depth_slug(result.depth_label)
        properties[f"ph_{slug}"] = round(result.ph_value, 3)
        properties[f"class_index_{slug}"] = result.class_index
        properties[f"class_label_{slug}"] = result.class_label

    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [x, y]},
        "properties": properties,
    }


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sample soil pH values from the WSL map service")
    bbox_group = parser.add_mutually_exclusive_group(required=True)
    bbox_group.add_argument(
        "--bbox-lv03",
        nargs=4,
        type=float,
        metavar=("XMIN", "YMIN", "XMAX", "YMAX"),
        help="Bounding box in metres (EPSG:21781 / CH1903).",
    )
    bbox_group.add_argument(
        "--bbox-wgs84",
        nargs=4,
        type=float,
        metavar=("LON_MIN", "LAT_MIN", "LON_MAX", "LAT_MAX"),
        help="Bounding box in WGS84 degrees (EPSG:4326). Requires pyproj.",
    )
    parser.add_argument(
        "--spacing",
        type=float,
        default=1000.0,
        help="Grid spacing in metres in the target CRS (default: 1000).",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=0.0,
        help="Optional delay between requests to throttle traffic (default: 0).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("ph_samples.csv"),
        help="Output file path (default: ph_samples.csv).",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Append to the output file if it already exists.",
    )
    parser.add_argument(
        "--format",
        choices=["csv", "geojson"],
        default="csv",
        help="Output format (csv or geojson, default: csv).",
    )
    parser.add_argument(
        "--geojson-crs",
        default="EPSG:4326",
        help="CRS for GeoJSON coordinates (default: EPSG:4326).",
    )
    parser.add_argument(
        "--depths",
        choices=sorted(PH_LAYER_DEPTHS.values()),
        nargs="+",
        help="Restrict output to specific depth intervals (default: all).",
    )
    return parser.parse_args(argv)


def lonlat_bbox_to_lv03(extent: Sequence[float]) -> Sequence[float]:
    if Transformer is None:
        raise RuntimeError("pyproj is required for WGS84 transformations. Install it with 'pip install pyproj'.")
    transformer = Transformer.from_crs("EPSG:4326", "EPSG:21781", always_xy=True)
    lon_min, lat_min, lon_max, lat_max = extent
    corners = [
        transformer.transform(lon_min, lat_min),
        transformer.transform(lon_min, lat_max),
        transformer.transform(lon_max, lat_min),
        transformer.transform(lon_max, lat_max),
    ]
    xs, ys = zip(*corners)
    return (min(xs), min(ys), max(xs), max(ys))


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.spacing <= 0:
        print("Spacing must be positive.", file=sys.stderr)
        return 2

    if args.bbox_lv03:
        extent_lv03 = tuple(args.bbox_lv03)
    else:
        extent_lv03 = tuple(lonlat_bbox_to_lv03(args.bbox_wgs84))

    xmin, ymin, xmax, ymax = extent_lv03
    if xmin >= xmax or ymin >= ymax:
        print("Bounding box must have xmin < xmax and ymin < ymax.", file=sys.stderr)
        return 2

    selected_layer_ids: Optional[List[int]] = None
    if args.depths:
        requested = {label: None for label in args.depths}
        mapped: List[int] = [
            layer_id for layer_id, label in PH_LAYER_DEPTHS.items() if label in requested
        ]
        if not mapped:
            print("No matching depth intervals were found.", file=sys.stderr)
            return 2
        selected_layer_ids = mapped

    session = requests.Session()

    raw_out = args.out
    output_to_stdout = str(raw_out) == "-"
    if output_to_stdout and args.resume:
        print("Resume mode is not supported when writing to stdout.", file=sys.stderr)
        return 2

    out_path: Optional[Path] = None if output_to_stdout else raw_out
    if args.format == "geojson" and out_path == Path("ph_samples.csv"):
        out_path = Path("ph_samples.geojson")

    if args.format == "geojson" and args.resume:
        print("Resume mode is not supported for GeoJSON output.", file=sys.stderr)
        return 2

    transformer = None
    if args.format == "geojson":
        try:
            transformer = make_geojson_transformer(args.geojson_crs)
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 2

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    if output_to_stdout:
        mode = "w"
    elif args.format == "geojson":
        mode = "w"
    else:
        mode = "a" if args.resume and out_path and out_path.exists() else "w"

    fieldnames = [
        "layer_id",
        "depth_interval",
        "easting_lv03",
        "northing_lv03",
        "pH",
        "class_index",
        "class_label",
    ]

    total_points = 0
    written_records = 0
    newline_arg = "" if args.format == "csv" else None

    destination_label = "stdout" if output_to_stdout else str(out_path)
    collection_name = (out_path.stem if out_path else "ph_samples")

    context_manager = (
        nullcontext(sys.stdout)
        if output_to_stdout
        else out_path.open(mode, newline=newline_arg, encoding="utf-8")  # type: ignore[union-attr]
    )

    with context_manager as fh:
        writer: Optional[csv.DictWriter] = None
        feature_written = False
        bbox_min_x: Optional[float] = None
        bbox_min_y: Optional[float] = None
        bbox_max_x: Optional[float] = None
        bbox_max_y: Optional[float] = None

        if args.format == "csv":
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            if mode == "w":
                writer.writeheader()
        else:
            normalized = args.geojson_crs.strip().upper()
            fh.write(
                "{"
                + f'"type":"FeatureCollection",'
                + f'"name":{json.dumps(collection_name)},'
                + f'"crs":{{"type":"name","properties":{{"name":{json.dumps(normalized)}}}}},'
                + '"features":[\n'
            )

        for easting, northing in generate_lv03_grid((xmin, ymin, xmax, ymax), args.spacing):
            total_points += 1
            try:
                identify_results = request_identify(easting, northing, session, selected_layer_ids)
            except requests.HTTPError as exc:  # network or server issues
                print(f"HTTP error at {easting:.2f}, {northing:.2f}: {exc}", file=sys.stderr)
                continue
            except requests.RequestException as exc:
                print(f"Request failed at {easting:.2f}, {northing:.2f}: {exc}", file=sys.stderr)
                continue

            if not identify_results:
                continue  # outside data coverage or masked

            identify_results.sort(key=lambda item: item.layer_id)

            if args.format == "csv" and writer is not None:
                for result in identify_results:
                    writer.writerow(
                        {
                            "layer_id": result.layer_id,
                            "depth_interval": result.depth_label,
                            "easting_lv03": f"{easting:.2f}",
                            "northing_lv03": f"{northing:.2f}",
                            "pH": f"{result.ph_value:.3f}",
                            "class_index": result.class_index,
                            "class_label": result.class_label,
                        }
                    )
                    written_records += 1
            else:
                feature = build_geojson_feature(easting, northing, identify_results, transformer)
                if feature_written:
                    fh.write(",\n")
                fh.write(json.dumps(feature, ensure_ascii=False))
                feature_written = True
                written_records += 1

                coords = feature["geometry"]["coordinates"]
                x_coord, y_coord = coords[0], coords[1]
                if bbox_min_x is None:
                    bbox_min_x = bbox_max_x = float(x_coord)
                    bbox_min_y = bbox_max_y = float(y_coord)
                else:
                    bbox_min_x = min(bbox_min_x, float(x_coord))
                    bbox_min_y = min(bbox_min_y, float(y_coord))
                    bbox_max_x = max(bbox_max_x, float(x_coord))
                    bbox_max_y = max(bbox_max_y, float(y_coord))

            if args.delay_seconds > 0:
                time.sleep(args.delay_seconds)

        if args.format == "geojson":
            fh.write("\n]")
            if bbox_min_x is not None:
                bbox_values = [bbox_min_x, bbox_min_y, bbox_max_x, bbox_max_y]
                fh.write(f",\n\"bbox\":{json.dumps(bbox_values)}")
            fh.write("\n}")

    descriptor = "features" if args.format == "geojson" else "records"
    summary_stream = sys.stderr if output_to_stdout else sys.stdout
    print(
        f"Completed {total_points} grid points, collected {written_records} {descriptor} -> {destination_label}",
        file=summary_stream,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
