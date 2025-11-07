# Forest Soil pH Scraper

## Quick Start

- CSV export for the full LV03 extent of Switzerland: `uv run scripts/scrape_ph.py --bbox-lv03 486087.5 75562.5 833112.5 295512.5 --spacing 1000 --out data/ph_switzerland.csv`
- GeoJSON ready for web maps (transformed to WGS84): `uv run scripts/scrape_ph.py --bbox-lv03 486087.5 75562.5 833112.5 295512.5 --spacing 1000 --format geojson --geojson-crs EPSG:4326 --out public/ph_switzerland.geojson`
- Limit to specific depths (for example only 0-5 cm) while exporting GeoJSON: `uv run scripts/scrape_ph.py --bbox-lv03 486087.5 75562.5 833112.5 295512.5 --spacing 1000 --format geojson --geojson-crs EPSG:4326 --depths "0-5 cm" --out public/ph_topsoil.geojson`
- Stream straight to stdout (handy when piping into a web response): `uv run scripts/scrape_ph.py --bbox-lv03 520000 150000 560000 190000 --spacing 1000 --format geojson --out - > ph_subset.geojson`

## filter data for web

```bash
jq '
  .features |= map(
    select(.properties.class_label_0_5_cm == "6.0 - 6.5"
        or .properties.class_label_0_5_cm == "> 6.5")
  )
' ph_topsoil_250m.geojson > ph_topsoil_high.geojson
```

## remove unneded keys

```bash
jq '.features[].properties |= del(.class_index_0_5_cm, .class_label_0_5_cm, .easting_lv03, .northing_lv03)' ph_topsoil_high.geojson > ph_topsoil_high_slim.geojson
```

## condense geojson

```bash
jq -c .  ph_topsoil_high_slim.geojson > ph_topsoil_high_small.geojson
```

Serve the resulting GeoJSON from any static host (for example `python -m http.server public/`) to emulate a lightweight WFS endpoint in the browser.
