#!/usr/bin/env python3
"""Build offline India PMTiles zone bundles and their release metadata."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from typing import IO, Any, NotRequired, TypedDict
from urllib.request import Request, urlopen
from zipfile import ZIP_STORED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
GEOFABRIK = "https://download.geofabrik.de"
DEFAULT_REPO = "SaltMango/navbeam-maps"
CATALOG_SCHEMA_VERSION = 1
PLANETILER_URL = (
    "https://github.com/onthegomap/planetiler/releases/latest/download/planetiler.jar"
)
MAPSFORGE = (
    "https://ftp-stud.hs-esslingen.de/pub/Mirrors/download.mapsforge.org",
    "https://download.mapsforge.org",
)
BROUTER = "https://brouter.de/brouter/segments4"

ASSET_LIMIT = 2 * 1024**3
CHUNK_SIZE = 1024**2
ATTEMPTS = 3

PMTILES_HEADER_SIZE = 127
PMTILES_MAGIC = b"PMTiles\x03"
PMTILES_HEADER_STRUCT = struct.Struct("<8sQQQQQQQQQQQBBBBBBiiiiBii")
PMTILES_ROOT_LIMIT = 16384
PMTILES_METADATA_LIMIT = 1024 * 1024
ALLOWED_COMPRESSIONS = {1, 2}  # 1 = none, 2 = gzip
MVT_TILE_TYPE = 1
MVT_FIRST_BYTE = 0x1A
REQUIRED_VECTOR_LAYERS = {"water", "transportation", "transportation_name", "place"}

POI_MAGIC = b"mapsforge binary POI"
SQLITE_MAGIC = b"SQLite format 3\0"
POI_TABLES = {"metadata", "poi_categories", "poi_category_map", "poi_data"}
ZIP_LOCAL_HEADER_MAGIC = b"PK\x03\x04"


class ZoneConfig(TypedDict):
    """Zone entry loaded from zones.json."""

    id: str
    name: str
    coverage: str
    pmtiles: str
    pbf: str
    poi: str
    rd5: list[str]
    bbox: NotRequired[list[float]]


class CountryConfig(TypedDict):
    """Country/region entry loaded from zones.json."""

    id: str
    name: str
    geofabrikPath: str
    mapsforgePath: str
    zones: list[ZoneConfig]


class ManifestEntry(TypedDict):
    """Per-zone entry written into manifest.json and catalog.json."""

    id: str
    name: str
    coverage: str
    fileName: str
    downloadUrl: str
    sizeBytes: int
    sha256: str
    pmtilesFile: str
    poiFile: str
    rd5Count: int
    bbox: NotRequired[list[float]]


class CountryManifest(TypedDict):
    """Per-country release manifest written into manifest.json."""

    id: str
    name: str
    version: str
    generatedAtUtc: str
    zones: list[ManifestEntry]


class Catalog(TypedDict):
    """Top-level multi-country catalog written into catalog.json."""

    schemaVersion: int
    updatedAtUtc: str
    countries: list[CountryManifest]


@dataclass(frozen=True)
class PMTilesHeader:
    """Decoded 127-byte PMTiles v3 binary header."""

    root_offset: int
    root_length: int
    metadata_offset: int
    metadata_length: int
    leaf_dirs_offset: int
    leaf_dirs_length: int
    tile_data_offset: int
    tile_data_length: int
    addressed_tiles_count: int
    tile_entries_count: int
    tile_contents_count: int
    clustered: int
    internal_compression: int
    tile_compression: int
    tile_type: int
    min_zoom: int
    max_zoom: int
    center_zoom: int


@dataclass
class DirectoryEntry:
    """Single entry decoded from a PMTiles v3 directory."""

    tile_id: int
    run_length: int = 0
    length: int = 0
    offset: int = 0


def utc_now() -> datetime:
    """Return the current UTC timestamp."""
    return datetime.now(UTC)


def default_jvm_heap() -> str:
    """Choose a safe -Xmx value (~75% of physical RAM, clamped to 2g..12g)."""
    sysconf = getattr(os, "sysconf", None)
    if sysconf is None:
        return "6g"
    try:
        page_size = int(sysconf("SC_PAGE_SIZE"))
        pages = int(sysconf("SC_PHYS_PAGES"))
        total_gib = (page_size * pages) / (1024**3)
        heap_gib = max(2, min(12, int(total_gib * 0.75)))
        return f"{heap_gib}g"
    except (OSError, ValueError):
        return "6g"


def validate_upstream_file(path: Path) -> None:
    """Validate downloaded upstream .osm.pbf, .poi, .rd5, or .jar files."""
    if path.stat().st_size == 0:
        raise ValueError("empty download")
    if path.suffix in {".rd5", ".pbf"}:
        return
    if path.suffix == ".jar":
        with path.open("rb") as source:
            if source.read(4) != ZIP_LOCAL_HEADER_MAGIC:
                raise ValueError("invalid .jar header")
        return

    with path.open("rb") as source:
        header = source.read(len(POI_MAGIC))
    if path.suffix == ".poi":
        if header == POI_MAGIC:
            return
        # Mapsforge's POI writer produces SQLite databases with a POI-specific schema.
        if header.startswith(SQLITE_MAGIC):
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
                tables = {
                    str(row[0])
                    for row in db.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    )
                }
            if tables >= POI_TABLES:
                return
    raise ValueError(f"invalid {path.suffix} header or schema")


def download(urls: Sequence[str], destination: Path) -> None:
    """Download the first working URL into destination with retries and validation."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    for url in urls:
        request = Request(url, headers={"User-Agent": "NavBeam-Maps/2.0"})
        for attempt in range(1, ATTEMPTS + 1):
            print(f"  Downloading {url} ({attempt}/{ATTEMPTS})", flush=True)
            try:
                with urlopen(request, timeout=120) as response:
                    if response.status != 200:
                        raise ValueError(f"unexpected HTTP status {response.status}")
                    if response.headers.get_content_type() == "text/html":
                        raise ValueError("received HTML instead of a data file")
                    length_hdr = response.headers.get("Content-Length")
                    with destination.open("wb") as target:
                        shutil.copyfileobj(response, target, length=CHUNK_SIZE)
                if length_hdr is not None:
                    expected_len = int(length_hdr)
                    if destination.stat().st_size != expected_len:
                        raise ValueError(
                            "download size does not match "
                            f"Content-Length ({length_hdr})"
                        )
                validate_upstream_file(destination)
            except (OSError, HTTPException, ValueError, sqlite3.Error) as error:
                destination.unlink(missing_ok=True)
                print(f"  Download failed: {error}", file=sys.stderr, flush=True)
                if attempt < ATTEMPTS:
                    sleep(2 ** (attempt - 1))
            else:
                return
    raise RuntimeError(f"Failed to download {destination.name} from upstream")


def sha256_file(path: Path) -> str:
    """Compute lowercase SHA-256 hex digest for path."""
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_pmtiles_header(source: IO[bytes]) -> PMTilesHeader:
    """Parse and return the 127-byte PMTiles v3 binary header."""
    source.seek(0)
    raw = source.read(PMTILES_HEADER_SIZE)
    if len(raw) != PMTILES_HEADER_SIZE:
        raise ValueError(f"PMTiles file too small for header ({len(raw)} bytes)")
    fields = PMTILES_HEADER_STRUCT.unpack(raw)
    if fields[0] != PMTILES_MAGIC:
        raise ValueError(f"invalid PMTiles magic/version: {fields[0]!r}")
    return PMTilesHeader(
        root_offset=int(fields[1]),
        root_length=int(fields[2]),
        metadata_offset=int(fields[3]),
        metadata_length=int(fields[4]),
        leaf_dirs_offset=int(fields[5]),
        leaf_dirs_length=int(fields[6]),
        tile_data_offset=int(fields[7]),
        tile_data_length=int(fields[8]),
        addressed_tiles_count=int(fields[9]),
        tile_entries_count=int(fields[10]),
        tile_contents_count=int(fields[11]),
        clustered=int(fields[12]),
        internal_compression=int(fields[13]),
        tile_compression=int(fields[14]),
        tile_type=int(fields[15]),
        min_zoom=int(fields[16]),
        max_zoom=int(fields[17]),
        center_zoom=int(fields[22]),
    )


def _decompress_pmtiles_block(data: bytes, compression: int) -> bytes:
    if compression == 1:
        return data
    if compression == 2:
        return gzip.decompress(data)
    raise ValueError(f"unsupported PMTiles compression codec: {compression}")


def _read_varint(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated varint in PMTiles directory")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return value, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint overflow in PMTiles directory")


def _decode_directory(raw_bytes: bytes, compression: int) -> list[DirectoryEntry]:
    buf = _decompress_pmtiles_block(raw_bytes, compression)
    pos = 0
    num_entries, pos = _read_varint(buf, pos)
    if num_entries == 0:
        raise ValueError("PMTiles directory has zero entries")

    entries: list[DirectoryEntry] = []
    last_id = 0
    for _ in range(num_entries):
        delta, pos = _read_varint(buf, pos)
        last_id += delta
        entries.append(DirectoryEntry(tile_id=last_id))

    for entry in entries:
        entry.run_length, pos = _read_varint(buf, pos)

    for entry in entries:
        entry.length, pos = _read_varint(buf, pos)

    for idx, entry in enumerate(entries):
        val, pos = _read_varint(buf, pos)
        if val == 0 and idx > 0:
            entry.offset = entries[idx - 1].offset + entries[idx - 1].length
        else:
            if val == 0:
                raise ValueError("first directory entry has zero encoded offset")
            entry.offset = val - 1
    return entries


def _read_exact_slice(source: IO[bytes], offset: int, length: int, label: str) -> bytes:
    source.seek(offset)
    data = source.read(length)
    if len(data) != length:
        raise ValueError(
            f"truncated {label} at offset {offset} (expected {length}, got {len(data)})"
        )
    return data


def _find_first_tile_entry(source: IO[bytes], header: PMTilesHeader) -> DirectoryEntry:
    """Walk root/leaf varint directories to locate the first non-empty tile entry."""
    dir_bytes = _read_exact_slice(
        source, header.root_offset, header.root_length, "root directory"
    )
    entries = _decode_directory(dir_bytes, header.internal_compression)

    depth = 0
    while True:
        for entry in entries:
            if entry.run_length > 0 and entry.length > 0:
                return entry
        leaf = next((e for e in entries if e.run_length == 0 and e.length > 0), None)
        if leaf is None:
            raise ValueError("PMTiles directories contain no non-empty tile entries")
        depth += 1
        if depth > 8:
            raise ValueError("PMTiles leaf directory nesting exceeded depth limit")
        leaf_offset = header.leaf_dirs_offset + leaf.offset
        leaf_bytes = _read_exact_slice(
            source, leaf_offset, leaf.length, "leaf directory"
        )
        entries = _decode_directory(leaf_bytes, header.internal_compression)


def read_pmtiles_metadata(path: Path) -> tuple[PMTilesHeader, dict[str, Any]]:
    """Return (header, metadata_dict) from a PMTiles v3 archive."""
    with path.open("rb") as source:
        header = read_pmtiles_header(source)
        raw_meta = _read_exact_slice(
            source, header.metadata_offset, header.metadata_length, "metadata"
        )
    meta_bytes = _decompress_pmtiles_block(raw_meta, header.internal_compression)
    metadata = json.loads(meta_bytes.decode("utf-8"))
    if not isinstance(metadata, dict):
        raise TypeError("PMTiles metadata must be a JSON object")
    return header, metadata


def _sections_in_canonical_order(header: PMTilesHeader) -> bool:
    """Return True if sections are non-overlapping in canonical PMTiles order."""
    root_end = header.root_offset + header.root_length
    meta_end = header.metadata_offset + header.metadata_length
    leaf_end = header.leaf_dirs_offset + header.leaf_dirs_length

    if header.root_offset < PMTILES_HEADER_SIZE or root_end > header.metadata_offset:
        return False
    if header.leaf_dirs_length > 0:
        if meta_end > header.leaf_dirs_offset:
            return False
        if header.tile_data_length > 0 and leaf_end > header.tile_data_offset:
            return False
    elif header.tile_data_length > 0 and meta_end > header.tile_data_offset:
        return False
    return True


def _copy_slice(
    source: IO[bytes],
    target: IO[bytes],
    offset: int,
    length: int,
    label: str,
) -> None:
    """Stream length bytes from source[offset:] to target."""
    source.seek(offset)
    remaining = length
    while remaining > 0:
        chunk = source.read(min(CHUNK_SIZE, remaining))
        if not chunk:
            raise ValueError(
                f"truncated {label} at offset {offset} "
                f"(expected {length}, missing {remaining})"
            )
        target.write(chunk)
        remaining -= len(chunk)


def normalize_pmtiles_layout(pmtiles_path: Path) -> None:
    """Reorder PMTiles sections to root_dir, metadata, leaf_dirs, tile_data."""
    file_size = pmtiles_path.stat().st_size
    if file_size < PMTILES_HEADER_SIZE:
        raise ValueError(f"PMTiles archive too small ({file_size} bytes)")

    with pmtiles_path.open("rb") as source:
        header = read_pmtiles_header(source)
        if _sections_in_canonical_order(header):
            return

        source.seek(0)
        raw_header = source.read(PMTILES_HEADER_SIZE)
        fields = list(PMTILES_HEADER_STRUCT.unpack(raw_header))

        sections = [
            ("root_dir", header.root_offset, header.root_length),
            ("metadata", header.metadata_offset, header.metadata_length),
        ]
        if header.leaf_dirs_length > 0:
            sections.append(
                ("leaf_dirs", header.leaf_dirs_offset, header.leaf_dirs_length)
            )
        if header.tile_data_length > 0:
            sections.append(
                ("tile_data", header.tile_data_offset, header.tile_data_length)
            )

        ordered = sorted(sections, key=lambda item: item[1])
        cursor = PMTILES_HEADER_SIZE
        for name, off, length in ordered:
            if off < cursor or off + length > file_size:
                raise ValueError(
                    f"PMTiles {name} [{off}, {off + length}) overlaps or exceeds EOF"
                )
            cursor = off + length

        new_root_off = PMTILES_HEADER_SIZE
        new_meta_off = new_root_off + header.root_length
        new_leaf_off = new_meta_off + header.metadata_length
        new_tile_off = new_leaf_off + header.leaf_dirs_length

        fields[1] = new_root_off
        fields[3] = new_meta_off
        fields[5] = new_leaf_off
        fields[7] = new_tile_off

        print(
            f"  Normalizing PMTiles section order in {pmtiles_path.name}",
            flush=True,
        )
        repacked = pmtiles_path.with_suffix(".pmtiles.repacked")
        try:
            with repacked.open("wb") as target:
                target.write(PMTILES_HEADER_STRUCT.pack(*fields))
                _copy_slice(
                    source, target, header.root_offset, header.root_length, "root_dir"
                )
                _copy_slice(
                    source,
                    target,
                    header.metadata_offset,
                    header.metadata_length,
                    "metadata",
                )
                if header.leaf_dirs_length > 0:
                    _copy_slice(
                        source,
                        target,
                        header.leaf_dirs_offset,
                        header.leaf_dirs_length,
                        "leaf_dirs",
                    )
                if header.tile_data_length > 0:
                    _copy_slice(
                        source,
                        target,
                        header.tile_data_offset,
                        header.tile_data_length,
                        "tile_data",
                    )
        except Exception:
            repacked.unlink(missing_ok=True)
            raise

    repacked.replace(pmtiles_path)


def _sections_in_canonical_order(header: PMTilesHeader) -> bool:
    """Return True if sections are non-overlapping in canonical PMTiles order."""
    root_end = header.root_offset + header.root_length
    meta_end = header.metadata_offset + header.metadata_length
    leaf_end = header.leaf_dirs_offset + header.leaf_dirs_length

    if header.root_offset < PMTILES_HEADER_SIZE or root_end > header.metadata_offset:
        return False
    if header.leaf_dirs_length > 0:
        if meta_end > header.leaf_dirs_offset:
            return False
        if header.tile_data_length > 0 and leaf_end > header.tile_data_offset:
            return False
    elif header.tile_data_length > 0 and meta_end > header.tile_data_offset:
        return False
    return True


def _copy_slice(
    source: IO[bytes],
    target: IO[bytes],
    offset: int,
    length: int,
    label: str,
) -> None:
    """Stream length bytes from source[offset:] to target."""
    source.seek(offset)
    remaining = length
    while remaining > 0:
        chunk = source.read(min(CHUNK_SIZE, remaining))
        if not chunk:
            raise ValueError(
                f"truncated {label} at offset {offset} "
                f"(expected {length}, missing {remaining})"
            )
        target.write(chunk)
        remaining -= len(chunk)


def normalize_pmtiles_layout(pmtiles_path: Path) -> None:
    """Reorder PMTiles sections to root_dir, metadata, leaf_dirs, tile_data."""
    file_size = pmtiles_path.stat().st_size
    if file_size < PMTILES_HEADER_SIZE:
        raise ValueError(f"PMTiles archive too small ({file_size} bytes)")

    with pmtiles_path.open("rb") as source:
        header = read_pmtiles_header(source)
        if _sections_in_canonical_order(header):
            return

        source.seek(0)
        raw_header = source.read(PMTILES_HEADER_SIZE)
        fields = list(PMTILES_HEADER_STRUCT.unpack(raw_header))

        sections = [
            ("root_dir", header.root_offset, header.root_length),
            ("metadata", header.metadata_offset, header.metadata_length),
        ]
        if header.leaf_dirs_length > 0:
            sections.append(("leaf_dirs", header.leaf_dirs_offset, header.leaf_dirs_length))
        if header.tile_data_length > 0:
            sections.append(("tile_data", header.tile_data_offset, header.tile_data_length))

        ordered = sorted(sections, key=lambda item: item[1])
        cursor = PMTILES_HEADER_SIZE
        for name, off, length in ordered:
            if off < cursor or off + length > file_size:
                raise ValueError(
                    f"PMTiles {name} [{off}, {off + length}) overlaps or exceeds EOF"
                )
            cursor = off + length

        new_root_off = PMTILES_HEADER_SIZE
        new_meta_off = new_root_off + header.root_length
        new_leaf_off = new_meta_off + header.metadata_length
        new_tile_off = new_leaf_off + header.leaf_dirs_length

        fields[1] = new_root_off
        fields[3] = new_meta_off
        fields[5] = new_leaf_off
        fields[7] = new_tile_off

        print(
            f"  Normalizing PMTiles section order in {pmtiles_path.name}",
            flush=True,
        )
        repacked = pmtiles_path.with_suffix(".pmtiles.repacked")
        try:
            with repacked.open("wb") as target:
                target.write(PMTILES_HEADER_STRUCT.pack(*fields))
                _copy_slice(
                    source, target, header.root_offset, header.root_length, "root_dir"
                )
                _copy_slice(
                    source,
                    target,
                    header.metadata_offset,
                    header.metadata_length,
                    "metadata",
                )
                if header.leaf_dirs_length > 0:
                    _copy_slice(
                        source,
                        target,
                        header.leaf_dirs_offset,
                        header.leaf_dirs_length,
                        "leaf_dirs",
                    )
                if header.tile_data_length > 0:
                    _copy_slice(
                        source,
                        target,
                        header.tile_data_offset,
                        header.tile_data_length,
                        "tile_data",
                    )
        except Exception:
            repacked.unlink(missing_ok=True)
            raise

    repacked.replace(pmtiles_path)


def _validate_pmtiles_header(header: PMTilesHeader, file_size: int) -> None:
    if header.internal_compression not in ALLOWED_COMPRESSIONS:
        codec = header.internal_compression
        raise ValueError(f"invalid internal_compression {codec} (must be 1 or 2)")
    if header.tile_compression not in ALLOWED_COMPRESSIONS:
        raise ValueError(
            f"invalid tile_compression {header.tile_compression} (must be 1 or 2)"
        )
    if header.tile_type != MVT_TILE_TYPE:
        raise ValueError(f"invalid tile_type {header.tile_type} (must be 1 for MVT)")

    if not (0 <= header.min_zoom <= header.max_zoom <= 31):
        raise ValueError(
            f"invalid zoom range min={header.min_zoom}, max={header.max_zoom}"
        )

    root_off, root_len = header.root_offset, header.root_length
    root_end = root_off + root_len
    if root_off < PMTILES_HEADER_SIZE or root_len == 0 or root_end > PMTILES_ROOT_LIMIT:
        raise ValueError(
            f"root directory [{root_off}, {root_end}) must fit within "
            f"[{PMTILES_HEADER_SIZE}, {PMTILES_ROOT_LIMIT}]"
        )

    meta_off, meta_len = header.metadata_offset, header.metadata_length
    if meta_len == 0 or meta_len > PMTILES_METADATA_LIMIT:
        raise ValueError(
            f"metadata length {meta_len} must be in (0, {PMTILES_METADATA_LIMIT}]"
        )

    leaf_off, leaf_len = header.leaf_dirs_offset, header.leaf_dirs_length
    tile_off, tile_len = header.tile_data_offset, header.tile_data_length
    meta_end = meta_off + meta_len
    leaf_end = leaf_off + leaf_len
    tile_end = tile_off + tile_len

    if root_end > meta_off:
        raise ValueError("PMTiles root directory overlaps or follows metadata")
    if leaf_len > 0:
        if meta_end > leaf_off:
            raise ValueError("PMTiles metadata overlaps or follows leaf directories")
        if tile_len > 0 and leaf_end > tile_off:
            raise ValueError("PMTiles leaf directories overlap or follow tile data")
    elif tile_len > 0 and meta_end > tile_off:
        raise ValueError("PMTiles metadata overlaps or follows tile data")

    sections_end = max(
        root_end,
        meta_end,
        leaf_end if leaf_len > 0 else 0,
        tile_end if tile_len > 0 else 0,
    )
    if sections_end > file_size:
        raise ValueError(
            f"PMTiles sections extend beyond EOF ({sections_end} > {file_size})"
        )


def _validate_pmtiles_metadata(meta: dict[str, Any]) -> None:
    if "tiles" in meta:
        raise ValueError("PMTiles metadata must not contain 'tiles' key")
    scheme = meta.get("scheme")
    if scheme is not None and scheme != "xyz":
        raise ValueError(
            f"PMTiles metadata scheme must be 'xyz' or omitted, got {scheme!r}"
        )

    vector_layers = meta.get("vector_layers")
    if not isinstance(vector_layers, list):
        raise TypeError("PMTiles metadata missing 'vector_layers' list")
    layer_ids = {
        str(layer.get("id"))
        for layer in vector_layers
        if isinstance(layer, dict) and layer.get("id") is not None
    }
    missing = REQUIRED_VECTOR_LAYERS - layer_ids
    if missing:
        raise ValueError(
            f"PMTiles vector_layers missing required layers: {sorted(missing)}"
        )


def validate_pmtiles(path: Path) -> None:
    """Enforce NavBeam OfflineMapValidator requirements on a PMTiles v3 archive."""
    file_size = path.stat().st_size
    if file_size < PMTILES_HEADER_SIZE:
        raise ValueError(f"PMTiles archive too small ({file_size} bytes)")

    with path.open("rb") as source:
        header = read_pmtiles_header(source)
        _validate_pmtiles_header(header, file_size)

        raw_meta = _read_exact_slice(
            source, header.metadata_offset, header.metadata_length, "metadata"
        )
        decompressed_meta = _decompress_pmtiles_block(
            raw_meta, header.internal_compression
        )
        meta = json.loads(decompressed_meta.decode("utf-8"))
        if not isinstance(meta, dict):
            raise TypeError("PMTiles metadata must be a JSON object")
        _validate_pmtiles_metadata(meta)

        first_tile = _find_first_tile_entry(source, header)
        raw_tile = _read_exact_slice(
            source,
            header.tile_data_offset + first_tile.offset,
            first_tile.length,
            "first MVT tile",
        )
        tile_payload = _decompress_pmtiles_block(raw_tile, header.tile_compression)
        if not tile_payload or tile_payload[0] != MVT_FIRST_BYTE:
            first = f"0x{tile_payload[0]:02x}" if tile_payload else "empty"
            raise ValueError(
                f"first tile is not valid MVT protobuf (expected 0x1a, got {first})"
            )


def resolve_pmtiles_cli(pmtiles_bin: Path | str | None) -> str | None:
    """Resolve explicit path or PATH lookup for go-pmtiles CLI."""
    if pmtiles_bin is not None:
        return str(pmtiles_bin)
    return shutil.which("pmtiles")


def sanitize_pmtiles_metadata(
    pmtiles_path: Path,
    pmtiles_bin: Path | str | None,
    work_dir: Path,
) -> None:
    """Strip disallowed 'tiles' key / invalid 'scheme' if present."""
    _, metadata = read_pmtiles_metadata(pmtiles_path)
    needs_edit = "tiles" in metadata or (
        metadata.get("scheme") is not None and metadata.get("scheme") != "xyz"
    )
    cli = resolve_pmtiles_cli(pmtiles_bin)

    if needs_edit:
        if not cli:
            raise RuntimeError(
                "PMTiles metadata requires sanitization ('tiles' or invalid 'scheme'), "
                "but 'pmtiles' CLI (go-pmtiles) was not found"
            )
        cleaned = dict(metadata)
        cleaned.pop("tiles", None)
        if cleaned.get("scheme") not in (None, "xyz"):
            cleaned["scheme"] = "xyz"
        meta_file = work_dir / f"{pmtiles_path.stem}.metadata.json"
        meta_file.write_text(json.dumps(cleaned), encoding="utf-8")
        print(
            f"  Stripping 'tiles'/normalizing metadata in {pmtiles_path.name}",
            flush=True,
        )
        subprocess.run(
            [cli, "edit", str(pmtiles_path), f"--metadata={meta_file}"],
            check=True,
        )


def verify_with_pmtiles_cli(
    pmtiles_path: Path,
    pmtiles_bin: Path | str | None,
) -> None:
    """Run go-pmtiles verify when available on PATH or via --pmtiles-bin."""
    cli = resolve_pmtiles_cli(pmtiles_bin)
    if cli:
        print(f"  Verifying {pmtiles_path.name} with pmtiles CLI", flush=True)
        subprocess.run([cli, "verify", str(pmtiles_path)], check=True)


def ensure_planetiler_jar(planetiler_jar: Path | None, cache_dir: Path) -> Path:
    """Locate an existing planetiler.jar or download latest into cache_dir."""
    if planetiler_jar is not None:
        if not planetiler_jar.is_file():
            raise FileNotFoundError(f"planetiler.jar not found at {planetiler_jar}")
        validate_upstream_file(planetiler_jar)
        return planetiler_jar

    env_jar = os.environ.get("PLANETILER_JAR")
    if env_jar:
        path = Path(env_jar)
        if not path.is_file():
            raise FileNotFoundError(f"PLANETILER_JAR not found at {path}")
        validate_upstream_file(path)
        return path

    target = cache_dir / "planetiler.jar"
    if target.is_file():
        try:
            validate_upstream_file(target)
            return target
        except ValueError:
            target.unlink(missing_ok=True)
    download([PLANETILER_URL], target)
    return target


def build_pmtiles(
    zone_id: str,
    geofabrik_path: str,
    pbf_name: str,
    pmtiles_path: Path,
    raw_dir: Path,
    planetiler_jar: Path,
    sources_dir: Path,
    jvm_heap: str,
    pmtiles_bin: Path | str | None,
) -> None:
    """Download Geofabrik extract, run Planetiler to PMTiles, sanitize and validate."""
    pbf_path = raw_dir / pbf_name
    base_url = f"{GEOFABRIK}/{geofabrik_path.strip('/')}"
    download(
        [
            f"{base_url}/{zone_id}/{pbf_name}",
            f"{base_url}/{pbf_name}",
        ],
        pbf_path,
    )

    planetiler_tmp = raw_dir / "planetiler-tmp"
    planetiler_tmp.mkdir(parents=True, exist_ok=True)
    sources_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        "java",
        f"-Xmx{jvm_heap}",
        "-jar",
        str(planetiler_jar),
        f"--osm-path={pbf_path}",
        f"--output={pmtiles_path}",
        "--download",
        f"--download-dir={sources_dir}",
        f"--tmpdir={planetiler_tmp}",
        "--force",
    ]
    print(f"  Running Planetiler for {zone_id} (-Xmx{jvm_heap})", flush=True)
    subprocess.run(cmd, check=True)

    # Free extract & temp databases before downloading .poi/.rd5 or zipping.
    pbf_path.unlink(missing_ok=True)
    shutil.rmtree(planetiler_tmp, ignore_errors=True)

    sanitize_pmtiles_metadata(pmtiles_path, pmtiles_bin, raw_dir)
    normalize_pmtiles_layout(pmtiles_path)
    verify_with_pmtiles_cli(pmtiles_path, pmtiles_bin)
    validate_pmtiles(pmtiles_path)


def validate_zip_bundle(archive_path: Path, zone: ZoneConfig) -> None:
    """Verify ZIP magic, size ceiling, safe entry names, and exact allowed file set."""
    size = archive_path.stat().st_size
    if size == 0:
        raise ValueError(f"{archive_path.name} is empty")
    if size >= ASSET_LIMIT:
        raise ValueError(
            f"{archive_path.name} is {size:,} bytes and must be under 2 GiB"
        )

    with archive_path.open("rb") as source:
        if source.read(4) != ZIP_LOCAL_HEADER_MAGIC:
            raise ValueError(
                f"{archive_path.name} does not start with ZIP local header 50 4B 03 04"
            )

    required = {
        zone["pmtiles"],
        zone["poi"],
        *(f"segments/{name}" for name in zone["rd5"]),
    }
    allowed = required | {"NOTICE.txt"}

    with ZipFile(archive_path, "r") as bundle:
        names = bundle.namelist()

    if len(names) != len(set(names)):
        raise ValueError(f"{archive_path.name} contains duplicate ZIP entries")

    for name in names:
        if "\\" in name or name.startswith("/") or ".." in Path(name).parts:
            raise ValueError(
                f"{archive_path.name} contains unsafe entry path: {name!r}"
            )

    found = set(names)
    if extra := found - allowed:
        raise ValueError(
            f"{archive_path.name} contains unexpected entries: {sorted(extra)}"
        )
    if missing := required - found:
        raise ValueError(
            f"{archive_path.name} is missing required entries: {sorted(missing)}"
        )


def build_zone(
    country: CountryConfig,
    zone: ZoneConfig,
    tag: str,
    repo: str,
    staging: Path,
    planetiler_jar: Path,
    sources_dir: Path,
    jvm_heap: str,
    pmtiles_bin: Path | str | None,
) -> ManifestEntry:
    """Build and validate a single zone ZIP archive and return its manifest entry."""
    zone_id = zone["id"]
    print(f"Building {country['id']}/{zone_id}", flush=True)
    archive = staging / f"{zone_id}.zip"
    pmtiles_name = zone["pmtiles"]
    pbf_name = zone["pbf"]
    poi_name = zone["poi"]
    segments = zone["rd5"]
    mapsforge_path = country["mapsforgePath"].strip("/")

    with TemporaryDirectory(prefix=f"{zone_id}-", dir=staging) as raw_dir:
        raw = Path(raw_dir)
        pmtiles_path = raw / pmtiles_name
        build_pmtiles(
            zone_id=zone_id,
            geofabrik_path=country["geofabrikPath"],
            pbf_name=pbf_name,
            pmtiles_path=pmtiles_path,
            raw_dir=raw,
            planetiler_jar=planetiler_jar,
            sources_dir=sources_dir,
            jvm_heap=jvm_heap,
            pmtiles_bin=pmtiles_bin,
        )
        download(
            [f"{base}/{mapsforge_path}/{poi_name}" for base in MAPSFORGE],
            raw / poi_name,
        )
        for name in segments:
            download([f"{BROUTER}/{name}"], raw / name)

        with ZipFile(archive, "w", compression=ZIP_STORED) as bundle:
            bundle.write(pmtiles_path, pmtiles_name)
            bundle.write(raw / poi_name, poi_name)
            for name in segments:
                bundle.write(raw / name, f"segments/{name}")
            bundle.write(ROOT / "NOTICE.txt", "NOTICE.txt")

    validate_zip_bundle(archive, zone)
    size = archive.stat().st_size
    print(f"  Finished {archive.name} ({size:,} bytes)", flush=True)
    entry: ManifestEntry = {
        "id": zone_id,
        "name": zone["name"],
        "coverage": zone["coverage"],
        "fileName": archive.name,
        "downloadUrl": f"https://github.com/{repo}/releases/download/{tag}/{archive.name}",
        "sizeBytes": size,
        "sha256": sha256_file(archive),
        "pmtilesFile": pmtiles_name,
        "poiFile": poi_name,
        "rd5Count": len(segments),
    }
    if "bbox" in zone:
        entry["bbox"] = zone["bbox"]
    return entry


def write_release_notes(
    path: Path,
    country: CountryConfig,
    entries: Sequence[ManifestEntry],
) -> None:
    """Write Markdown release notes summarizing built zone bundles."""
    lines = [
        (
            f"Offline PMTiles v3 vector map, POI search and BRouter routing bundles "
            f"for {country['name']} on NavBeam Android."
        ),
        "",
        "| Bundle | Coverage | Size |",
        "| --- | --- | ---: |",
    ]
    for entry in entries:
        lines.append(
            f"| `{entry['fileName']}` | {entry['coverage']} | {entry['sizeBytes']:,} bytes |"
        )
    lines.extend(
        [
            "",
            "### Verify downloads",
            "",
            (
                "Save `checksums.sha256` alongside your downloaded ZIPs and run one of "
                "these commands."
            ),
            "",
            "```sh",
            "sha256sum --ignore-missing -c checksums.sha256  # Linux",
            "shasum -a 256 --ignore-missing -c checksums.sha256  # macOS",
            "```",
            "",
            (
                "Each downloaded ZIP should report `OK`. The release manifest also "
                "lists every ZIP's SHA-256 hash."
            ),
            "",
            "### Attribution",
            "",
            (
                "Map data © OpenStreetMap contributors (ODbL), vector tiles generated "
                "with Planetiler (OpenMapTiles schema, PMTiles v3), POI search with "
                "Mapsforge, routed with BRouter"
            ),
            "",
            "Each ZIP includes `NOTICE.txt` with data attribution and upstream links.",
            "",
            (
                "[OpenStreetMap copyright](https://www.openstreetmap.org/copyright) · "
                "[Open Database License 1.0]"
                "(https://opendatacommons.org/licenses/odbl/1-0/) · "
                "[Planetiler](https://github.com/onthegomap/planetiler) · "
                "[OpenMapTiles](https://openmaptiles.org/) · "
                "[Mapsforge license]"
                "(https://github.com/mapsforge/mapsforge/blob/master/COPYING.LESSER) · "
                "[BRouter license](https://github.com/abrensch/brouter/blob/master/LICENSE)"
            ),
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def merge_into_catalog(
    catalog_path: Path,
    manifest: CountryManifest,
    country_order: Sequence[str] | None = None,
) -> Catalog:
    """Merge a country manifest into catalog.json and return the updated catalog."""
    existing_countries: dict[str, CountryManifest] = {}
    if catalog_path.exists():
        raw_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        for country in raw_catalog.get("countries", []):
            existing_countries[country["id"]] = country

    existing_countries[manifest["id"]] = manifest

    ordered_ids: list[str] = []
    if country_order:
        for cid in country_order:
            if cid in existing_countries:
                ordered_ids.append(cid)
    for cid in existing_countries:
        if cid not in ordered_ids:
            ordered_ids.append(cid)

    catalog: Catalog = {
        "schemaVersion": CATALOG_SCHEMA_VERSION,
        "updatedAtUtc": utc_now().isoformat(timespec="seconds").replace("+00:00", "Z"),
        "countries": [existing_countries[cid] for cid in ordered_ids],
    }
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    catalog_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    return catalog


def main() -> None:
    """CLI entrypoint for building offline PMTiles zone bundles and manifests."""
    raw_config = json.loads((ROOT / "zones.json").read_text(encoding="utf-8"))
    countries: list[CountryConfig] = raw_config["countries"]
    countries_by_id = {country["id"]: country for country in countries}
    default_country = countries[0]["id"]

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--country",
        default=default_country,
        choices=list(countries_by_id),
        help=f"country ID from zones.json (default: {default_country})",
    )
    parser.add_argument(
        "--tag",
        help="release tag (default: <country>-YYYY-MM in UTC)",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPO),
        help=f"GitHub owner/repo for downloadUrl (default: {DEFAULT_REPO})",
    )
    parser.add_argument(
        "--zones",
        help="comma-separated zone IDs within the selected country (default: all)",
    )
    parser.add_argument(
        "--release-notes",
        type=Path,
        help="optional path for Markdown release notes",
    )
    parser.add_argument(
        "--planetiler-jar",
        type=Path,
        help="path to planetiler.jar (default: cache/planetiler.jar)",
    )
    parser.add_argument(
        "--sources-dir",
        type=Path,
        default=ROOT / "cache" / "sources",
        help="Planetiler auxiliary sources cache directory",
    )
    parser.add_argument(
        "--jvm-heap",
        default=default_jvm_heap(),
        help="JVM heap size passed to -Xmx (e.g. 12g)",
    )
    parser.add_argument(
        "--pmtiles-bin",
        type=Path,
        help="optional path to go-pmtiles CLI binary",
    )
    parser.add_argument(
        "--merge-manifest",
        type=Path,
        help="merge an existing manifest.json into --catalog without building zones",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        help="optional path to catalog.json to create/update with the built manifest",
    )
    args = parser.parse_args()

    if args.merge_manifest is not None:
        if args.catalog is None:
            parser.error("--merge-manifest requires --catalog")
        country_manifest: CountryManifest = json.loads(
            args.merge_manifest.read_text(encoding="utf-8")
        )
        merge_into_catalog(
            args.catalog,
            country_manifest,
            country_order=[c["id"] for c in countries],
        )
        return

    country = countries_by_id[args.country]
    tag = args.tag or utc_now().strftime(f"{country['id']}-%Y-%m")
    zones_by_id = {zone["id"]: zone for zone in country["zones"]}

    if args.zones is None:
        selected = list(country["zones"])
    else:
        requested = {zone.strip() for zone in args.zones.split(",")}
        if unknown := requested - zones_by_id.keys():
            formatted = ", ".join(repr(zone) for zone in sorted(unknown))
            parser.error(f"unknown zone IDs for {country['id']}: {formatted}")
        selected = [zone for zone in country["zones"] if zone["id"] in requested]

    cache_dir = ROOT / "cache"
    cache_dir.mkdir(exist_ok=True)
    planetiler_jar = ensure_planetiler_jar(args.planetiler_jar, cache_dir)

    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=".build-", dir=dist) as staging_dir:
        staging = Path(staging_dir)
        entries = [
            build_zone(
                country=country,
                zone=zone,
                tag=tag,
                repo=args.repo,
                staging=staging,
                planetiler_jar=planetiler_jar,
                sources_dir=args.sources_dir,
                jvm_heap=args.jvm_heap,
                pmtiles_bin=args.pmtiles_bin,
            )
            for zone in selected
        ]
        manifest: CountryManifest = {
            "id": country["id"],
            "name": country["name"],
            "version": tag,
            "generatedAtUtc": utc_now()
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "zones": entries,
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )
        (staging / "checksums.sha256").write_text(
            "".join(f"{entry['sha256']}  {entry['fileName']}\n" for entry in entries),
            encoding="utf-8",
        )
        if args.release_notes:
            write_release_notes(args.release_notes, country, entries)

        for entry in entries:
            name = entry["fileName"]
            (staging / name).replace(dist / name)
        selected_ids = {zone["id"] for zone in selected}
        for zone_id in zones_by_id.keys() - selected_ids:
            (dist / f"{zone_id}.zip").unlink(missing_ok=True)
        for name in ("checksums.sha256", "manifest.json"):
            (staging / name).replace(dist / name)

    if args.catalog is not None:
        merge_into_catalog(
            args.catalog,
            manifest,
            country_order=[c["id"] for c in countries],
        )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.CalledProcessError,
    ) as error:
        sys.exit(f"Build failed: {error}")
