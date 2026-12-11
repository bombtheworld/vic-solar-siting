"""Download Vicmap Planning layers for a given LGA from Victoria's VaaS FeatureServer."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = (
    "https://services-ap1.arcgis.com/P744lA0wf4LlBZ84/ArcGIS/rest/services/"
    "Vicmap_Planning/FeatureServer"
)

LAYERS = {
    "planning_zones": 3,
    "planning_overlays": 2,
}

OUT_SR = 7844  # GDA2020 geographic
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


def fetch_json(url: str, max_retries: int = 5, timeout: int = 90) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "vic-solar-siting/0.1"})

    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if "error" in data:
                    raise RuntimeError(f"ArcGIS API error: {data['error']}")
                return data
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRYABLE_STATUS_CODES or attempt == max_retries - 1:
                raise
            wait_s = 2 ** (attempt + 1)
            print(f"  HTTP {exc.code}, retrying in {wait_s}s ({attempt + 1}/{max_retries})...")
            time.sleep(wait_s)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == max_retries - 1:
                raise
            wait_s = 2 ** (attempt + 1)
            print(f"  Network error ({exc}), retrying in {wait_s}s ({attempt + 1}/{max_retries})...")
            time.sleep(wait_s)

    raise RuntimeError("Exceeded maximum retries")


def is_valid_page(path: Path) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(payload.get("features"), list) and len(payload["features"]) > 0
    except (OSError, json.JSONDecodeError):
        return False


def fetch_layer_pages(
    layer_name: str,
    layer_id: int,
    lga_pattern: str,
    out_dir: Path,
    page_size: int = 200,
    max_retries: int = 5,
    force: bool = False,
) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    where = f"lga LIKE '{lga_pattern}'"

    count_params = urllib.parse.urlencode(
        {"where": where, "returnCountOnly": "true", "f": "json"}
    )
    total = fetch_json(
        f"{BASE_URL}/{layer_id}/query?{count_params}", max_retries=max_retries
    )["count"]
    print(f"[{layer_name}] Total features matching {where}: {total} (page_size={page_size})")

    fetched = 0
    page = 0
    while fetched < total:
        page_path = out_dir / f"{layer_name}_page_{page:03d}.esrijson"

        if not force and is_valid_page(page_path):
            cached = json.loads(page_path.read_text(encoding="utf-8"))
            count = len(cached["features"])
            fetched += count
            page += 1
            print(f"  skipped {page_path.name} (cached, {fetched}/{total})")
            continue

        params = urllib.parse.urlencode(
            {
                "where": where,
                "outFields": "*",
                "outSR": str(OUT_SR),
                "orderByFields": "OBJECTID ASC",
                "resultOffset": str(fetched),
                "resultRecordCount": str(page_size),
                "f": "json",
            }
        )
        url = f"{BASE_URL}/{layer_id}/query?{params}"
        payload = fetch_json(url, max_retries=max_retries)
        features = payload.get("features", [])
        if not features:
            break

        page_path.write_text(json.dumps(payload), encoding="utf-8")
        fetched += len(features)
        page += 1
        print(f"  saved {page_path.name} ({fetched}/{total})", flush=True)

    return fetched


def merge_pages_to_gpkg(layer_name: str, pages_dir: Path, out_gpkg: Path) -> Path:
    pages = sorted(pages_dir.glob(f"{layer_name}_page_*.esrijson"))
    if not pages:
        raise FileNotFoundError(f"No downloaded pages found for {layer_name} in {pages_dir}")

    out_gpkg.unlink(missing_ok=True)
    for idx, page_path in enumerate(pages):
        cmd = ["ogr2ogr", "-f", "GPKG"]
        if idx > 0:
            cmd.extend(["-update", "-append"])
        cmd.extend(
            [
                "-nln",
                layer_name,
                "-nlt",
                "PROMOTE_TO_MULTI",
                "-t_srs",
                f"EPSG:{OUT_SR}",
                str(out_gpkg),
                str(page_path),
            ]
        )
        subprocess.run(cmd, check=True)

    print(f"[{layer_name}] Merged {len(pages)} pages -> {out_gpkg}")
    return out_gpkg


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch Vicmap Planning layers from Victoria's VaaS REST API."
    )
    parser.add_argument(
        "--lga",
        default="%BENDIGO%",
        help="SQL LIKE pattern for the LGA column (default: %%BENDIGO%%)",
    )
    parser.add_argument(
        "--layer",
        choices=["all", *LAYERS.keys()],
        default="all",
        help="Which layer to download (default: all)",
    )
    parser.add_argument(
        "--page-size",
        type=int,
        default=200,
        help="Records per API request (default: 200)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=5,
        help="Maximum retry attempts on transient HTTP/network errors (default: 5)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download pages even if cached locally",
    )
    parser.add_argument(
        "--merge",
        action="store_true",
        help="Merge downloaded EsriJSON pages into a GDA2020 GeoPackage using ogr2ogr",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    raw_base = Path(__file__).resolve().parent.parent / "data" / "raw"
    pages_dir = raw_base / "vaas_pages"
    lga_slug = re.sub(r"[^a-z0-9]+", "_", args.lga.lower()).strip("_") or "vic"

    target_layers = LAYERS if args.layer == "all" else {args.layer: LAYERS[args.layer]}
    for name, layer_id in target_layers.items():
        fetch_layer_pages(
            layer_name=name,
            layer_id=layer_id,
            lga_pattern=args.lga,
            out_dir=pages_dir,
            page_size=args.page_size,
            max_retries=args.max_retries,
            force=args.force,
        )
        if args.merge:
            merge_pages_to_gpkg(name, pages_dir, raw_base / f"{lga_slug}_{name}.gpkg")


if __name__ == "__main__":
    main()
