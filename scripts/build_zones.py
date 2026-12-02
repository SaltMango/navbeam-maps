#!/usr/bin/env python3
"""Build offline India zone bundles and their release metadata."""

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from urllib.request import Request, urlopen
from zipfile import ZIP_STORED, ZipFile


ROOT = Path(__file__).resolve().parents[1]
MAPSFORGE = (
    "https://ftp-stud.hs-esslingen.de/pub/Mirrors/download.mapsforge.org",
    "https://download.mapsforge.org",
)
BROUTER = "https://brouter.de/brouter/segments4"
ASSET_LIMIT = 2 * 1024**3
CHUNK_SIZE = 1024**2
ATTEMPTS = 3
MAP_MAGIC = b"mapsforge binary OSM"
POI_MAGIC = b"mapsforge binary POI"
SQLITE_MAGIC = b"SQLite format 3\0"
POI_TABLES = {"metadata", "poi_categories", "poi_category_map", "poi_data"}


def utc_now():
    return datetime.now(timezone.utc)


def validate_file(path):
    if path.stat().st_size == 0:
        raise ValueError("empty download")
    if path.suffix == ".rd5":
        return

    with path.open("rb") as source:
        header = source.read(len(MAP_MAGIC))
    if path.suffix == ".map" and header == MAP_MAGIC:
        return
    if path.suffix == ".poi":
        if header == POI_MAGIC:
            return
        # Mapsforge's POI writer produces SQLite databases with a POI-specific schema.
        if header.startswith(SQLITE_MAGIC):
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
                tables = {name for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )}
            if POI_TABLES <= tables:
                return
    raise ValueError(f"invalid {path.suffix} header or schema")


def download(urls, destination):
    for url in urls:
        request = Request(url, headers={"User-Agent": "NavBeam-Maps/1.0"})
        for attempt in range(1, ATTEMPTS + 1):
            print(f"  Downloading {url} ({attempt}/{ATTEMPTS})", flush=True)
            try:
                with urlopen(request, timeout=60) as response:
                    if response.status != 200:
                        raise ValueError(f"unexpected HTTP status {response.status}")
                    if response.headers.get_content_type() == "text/html":
                        raise ValueError("received HTML instead of a data file")
                    length = response.headers.get("Content-Length")
                    with destination.open("wb") as target:
                        shutil.copyfileobj(response, target, length=CHUNK_SIZE)
                if length is not None and destination.stat().st_size != int(length):
                    raise ValueError(f"download size does not match Content-Length ({length})")
                validate_file(destination)
            except (OSError, HTTPException, ValueError, sqlite3.Error) as error:
                destination.unlink(missing_ok=True)
                print(f"  Download failed: {error}", file=sys.stderr, flush=True)
                if attempt < ATTEMPTS:
                    sleep(2 ** (attempt - 1))
            else:
                return
    raise RuntimeError(f"Failed to download {destination.name} from upstream")


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_zone(zone_id, zone, staging):
    print(f"Building {zone_id}", flush=True)
    archive = staging / f"{zone_id}.zip"
    map_name, poi_name, segments = zone["map"], zone["poi"], zone["rd5"]

    with TemporaryDirectory(prefix=f"{zone_id}-", dir=staging) as raw_dir:
        raw = Path(raw_dir)
        download([f"{base}/maps/v5/asia/india/{map_name}" for base in MAPSFORGE], raw / map_name)
        download([f"{base}/pois/v5/asia/india/{poi_name}" for base in MAPSFORGE], raw / poi_name)
        for name in segments:
            download([f"{BROUTER}/{name}"], raw / name)

        with ZipFile(archive, "w", compression=ZIP_STORED) as bundle:
            bundle.write(raw / map_name, map_name)
            bundle.write(raw / poi_name, poi_name)
            for name in segments:
                bundle.write(raw / name, f"segments/{name}")
            bundle.write(ROOT / "NOTICE.txt", "NOTICE.txt")

    size = archive.stat().st_size
    if size >= ASSET_LIMIT:
        raise ValueError(f"{archive.name} is {size:,} bytes and must be under 2 GiB")
    print(f"  Finished {archive.name} ({size:,} bytes)", flush=True)
    return {
        "id": zone_id,
        "fileName": archive.name,
        "sizeBytes": size,
        "sha256": sha256_file(archive),
        "mapFile": map_name,
        "poiFile": poi_name,
        "rd5Count": len(segments),
    }


def write_release_notes(path, entries, config):
    lines = [
        "Offline map, POI search and BRouter routing bundles for NavBeam Android.",
        "",
        "| Bundle | States and union territories | Size |",
        "| --- | --- | ---: |",
    ]
    for entry in entries:
        coverage = config[entry["id"]]["coverage"]
        lines.append(f'| `{entry["fileName"]}` | {coverage} | {entry["sizeBytes"]:,} bytes |')
    lines.extend([
        "",
        "### Verify downloads",
        "",
        "Save `checksums.sha256` alongside your downloaded ZIPs and run one of these commands.",
        "",
        "```sh",
        "sha256sum --ignore-missing -c checksums.sha256  # Linux",
        "shasum -a 256 --ignore-missing -c checksums.sha256  # macOS",
        "```",
        "",
        "Each downloaded ZIP should report `OK`. The release manifest also lists every ZIP's SHA-256 hash.",
        "",
        "### Attribution",
        "",
        "Map data © OpenStreetMap contributors (ODbL), rendered with Mapsforge, routed with BRouter",
        "",
        "Each ZIP includes `NOTICE.txt` with data attribution and upstream download links.",
        "",
        "[OpenStreetMap copyright](https://www.openstreetmap.org/copyright) · "
        "[Open Database License 1.0](https://opendatacommons.org/licenses/odbl/1-0/) · "
        "[Mapsforge license](https://github.com/mapsforge/mapsforge/blob/master/COPYING.LESSER) · "
        "[BRouter license](https://github.com/abrensch/brouter/blob/master/LICENSE)",
    ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main():
    config = json.loads((ROOT / "zones.json").read_text(encoding="utf-8"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default=utc_now().strftime("india-%Y-%m"), help="release tag")
    parser.add_argument("--zones", help=f"comma-separated IDs (default: all). Choices: {', '.join(config)}")
    parser.add_argument("--release-notes", type=Path, help="optional path for Markdown release notes")
    args = parser.parse_args()

    if args.zones is None:
        selected = list(config)
    else:
        requested = {zone.strip() for zone in args.zones.split(",")}
        if unknown := requested - config.keys():
            parser.error(f"unknown zone IDs: {', '.join(repr(zone) for zone in sorted(unknown))}")
        selected = [zone for zone in config if zone in requested]

    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".build-", dir=dist) as staging_dir:
        staging = Path(staging_dir)
        entries = [build_zone(zone, config[zone], staging) for zone in selected]
        manifest = {
            "version": args.tag,
            "generatedAtUtc": utc_now().isoformat(timespec="seconds").replace("+00:00", "Z"),
            "zones": entries,
        }
        (staging / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        (staging / "checksums.sha256").write_text(
            "".join(f'{entry["sha256"]}  {entry["fileName"]}\n' for entry in entries),
            encoding="utf-8",
        )
        if args.release_notes:
            write_release_notes(args.release_notes, entries, config)

        for entry in entries:
            name = entry["fileName"]
            (staging / name).replace(dist / name)
        for zone in config.keys() - set(selected):
            (dist / f"{zone}.zip").unlink(missing_ok=True)
        for name in ("checksums.sha256", "manifest.json"):
            (staging / name).replace(dist / name)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Build failed: {error}")
