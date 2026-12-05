"""Unit tests for PMTiles v3 validation, ZIP validation, and zone configuration."""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, TypedDict
from unittest import mock
from zipfile import ZIP_STORED, ZipFile

from scripts import build_zones

ROOT = Path(__file__).resolve().parents[1]


class RawDirectoryEntry(TypedDict):
    """Input entry shape for synthetic PMTiles directory encoding."""

    tile_id: int
    run_length: int
    length: int
    offset: int


def encode_varint(value: int) -> bytes:
    """Encode a non-negative integer as ULEB128 varint."""
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def encode_directory(entries: list[RawDirectoryEntry]) -> bytes:
    """Serialize PMTiles v3 columnar varint directory entries."""
    out = bytearray(encode_varint(len(entries)))
    last_id = 0
    for entry in entries:
        out.extend(encode_varint(entry["tile_id"] - last_id))
        last_id = entry["tile_id"]
    for entry in entries:
        out.extend(encode_varint(entry["run_length"]))
    for entry in entries:
        out.extend(encode_varint(entry["length"]))
    for idx, entry in enumerate(entries):
        prev = entries[idx - 1]
        if idx > 0 and entry["offset"] == prev["offset"] + prev["length"]:
            out.extend(encode_varint(0))
        else:
            out.extend(encode_varint(entry["offset"] + 1))
    return bytes(out)


def valid_metadata() -> dict[str, Any]:
    """Return minimal valid PMTiles TileJSON metadata."""
    return {
        "name": "test-zone",
        "scheme": "xyz",
        "vector_layers": [
            {"id": "water"},
            {"id": "transportation"},
            {"id": "transportation_name"},
            {"id": "place"},
        ],
    }


def make_pmtiles_bytes(
    *,
    magic: bytes = build_zones.PMTILES_MAGIC,
    internal_compression: int = 2,
    tile_compression: int = 2,
    tile_type: int = 1,
    min_zoom: int = 0,
    max_zoom: int = 14,
    metadata: dict[str, Any] | None = None,
    first_tile_raw: bytes = b"\x1a\x02\x08\x01",
    use_leaf: bool = False,
    root_offset: int = 127,
    force_metadata_len: int | None = None,
    overlap_sections: bool = False,
    leaf_after_tile_data: bool = False,
) -> bytes:
    """Build a synthetic PMTiles v3 archive for unit tests."""
    resolved_meta = valid_metadata() if metadata is None else metadata

    def compress_internal(raw: bytes) -> bytes:
        return gzip.compress(raw) if internal_compression == 2 else raw

    def compress_tile(raw: bytes) -> bytes:
        return gzip.compress(raw) if tile_compression == 2 else raw

    tile_blob = compress_tile(first_tile_raw)
    meta_blob = compress_internal(json.dumps(resolved_meta).encode("utf-8"))
    if force_metadata_len is not None:
        meta_blob = meta_blob.ljust(force_metadata_len, b"\x00")

    if use_leaf:
        leaf_dir_blob = compress_internal(
            encode_directory(
                [{"tile_id": 0, "run_length": 1, "length": len(tile_blob), "offset": 0}]
            )
        )
        root_dir_blob = compress_internal(
            encode_directory(
                [
                    {
                        "tile_id": 0,
                        "run_length": 0,
                        "length": len(leaf_dir_blob),
                        "offset": 0,
                    }
                ]
            )
        )
    else:
        leaf_dir_blob = b""
        root_dir_blob = compress_internal(
            encode_directory(
                [{"tile_id": 0, "run_length": 1, "length": len(tile_blob), "offset": 0}]
            )
        )

    metadata_offset = root_offset + len(root_dir_blob)
    if overlap_sections:
        metadata_offset = root_offset + max(0, len(root_dir_blob) - 1)

    if leaf_after_tile_data:
        tile_offset = max(16384, metadata_offset + len(meta_blob))
        leaf_offset = tile_offset + len(tile_blob)
    else:
        leaf_offset = metadata_offset + len(meta_blob)
        tile_offset = leaf_offset + len(leaf_dir_blob)

    header = build_zones.PMTILES_HEADER_STRUCT.pack(
        magic,
        root_offset,
        len(root_dir_blob),
        metadata_offset,
        len(meta_blob),
        leaf_offset,
        len(leaf_dir_blob),
        tile_offset,
        len(tile_blob),
        1,
        1,
        1,
        1,
        internal_compression,
        tile_compression,
        tile_type,
        min_zoom,
        max_zoom,
        0,
        0,
        100,
        100,
        5,
        50,
        50,
    )
    buf = bytearray(
        max(
            tile_offset + len(tile_blob),
            leaf_offset + len(leaf_dir_blob),
            root_offset + len(root_dir_blob),
        )
    )
    buf[0:127] = header
    buf[root_offset : root_offset + len(root_dir_blob)] = root_dir_blob
    buf[metadata_offset : metadata_offset + len(meta_blob)] = meta_blob
    if leaf_dir_blob:
        buf[leaf_offset : leaf_offset + len(leaf_dir_blob)] = leaf_dir_blob
    buf[tile_offset : tile_offset + len(tile_blob)] = tile_blob
    return bytes(buf)


class ZonesConfigTest(unittest.TestCase):
    """Tests for zones.json configuration."""

    def test_zones_json_contract(self) -> None:
        raw = json.loads((ROOT / "zones.json").read_text(encoding="utf-8"))
        countries: list[build_zones.CountryConfig] = raw["countries"]
        self.assertTrue(countries)
        india = next((c for c in countries if c["id"] == "india"), None)
        self.assertIsNotNone(india)
        assert india is not None
        self.assertEqual(india["name"], "India")
        self.assertEqual(india["geofabrikPath"], "asia/india")
        self.assertEqual(india["mapsforgePath"], "pois/v5/asia/india")

        expected_ids = [
            "southern-zone",
            "western-zone",
            "central-zone",
            "northern-zone",
            "eastern-zone",
            "north-eastern-zone",
        ]
        self.assertEqual([z["id"] for z in india["zones"]], expected_ids)
        for zone in india["zones"]:
            zone_id = zone["id"]
            self.assertTrue(zone["name"])
            self.assertTrue(zone["coverage"])
            self.assertNotIn("map", zone)
            self.assertEqual(zone["pmtiles"], f"{zone_id}.pmtiles")
            self.assertEqual(zone["pbf"], f"{zone_id}-latest.osm.pbf")
            self.assertEqual(zone["poi"], f"{zone_id}.poi")
            self.assertTrue(zone["rd5"])
            for segment in zone["rd5"]:
                self.assertTrue(segment.endswith(".rd5"))


class PMTilesValidationTest(unittest.TestCase):
    """Tests for PMTiles v3 binary, metadata, and MVT validation."""

    def _validate(self, data: bytes) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "test.pmtiles"
            path.write_bytes(data)
            build_zones.validate_pmtiles(path)

    def test_valid_gzip_and_uncompressed_and_leaf(self) -> None:
        self._validate(make_pmtiles_bytes(internal_compression=2, tile_compression=2))
        self._validate(make_pmtiles_bytes(internal_compression=1, tile_compression=1))
        self._validate(make_pmtiles_bytes(use_leaf=True))

    def test_valid_omitted_scheme(self) -> None:
        meta = valid_metadata()
        meta.pop("scheme")
        self._validate(make_pmtiles_bytes(metadata=meta))

    def test_rejects_bad_magic_and_version(self) -> None:
        with self.assertRaisesRegex(ValueError, "magic/version"):
            self._validate(make_pmtiles_bytes(magic=b"PMTiles\x02"))

    def test_rejects_brotli_and_zstd(self) -> None:
        with self.assertRaisesRegex(ValueError, "internal_compression"):
            self._validate(make_pmtiles_bytes(internal_compression=3))
        with self.assertRaisesRegex(ValueError, "tile_compression"):
            self._validate(make_pmtiles_bytes(tile_compression=4))

    def test_rejects_non_mvt_tile_type(self) -> None:
        with self.assertRaisesRegex(ValueError, "tile_type"):
            self._validate(make_pmtiles_bytes(tile_type=2))

    def test_rejects_invalid_zoom_range(self) -> None:
        with self.assertRaisesRegex(ValueError, "zoom range"):
            self._validate(make_pmtiles_bytes(min_zoom=10, max_zoom=5))
        with self.assertRaisesRegex(ValueError, "zoom range"):
            self._validate(make_pmtiles_bytes(min_zoom=0, max_zoom=32))

    def test_rejects_root_directory_past_16k(self) -> None:
        with self.assertRaisesRegex(ValueError, "16384"):
            self._validate(make_pmtiles_bytes(root_offset=16384))

    def test_rejects_overlapping_sections(self) -> None:
        with self.assertRaisesRegex(ValueError, "overlaps"):
            self._validate(make_pmtiles_bytes(overlap_sections=True))

    def test_normalizes_planetiler_streaming_layout(self) -> None:
        raw = make_pmtiles_bytes(use_leaf=True, leaf_after_tile_data=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "streaming.pmtiles"
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "leaf directories"):
                build_zones.validate_pmtiles(path)

            build_zones.normalize_pmtiles_layout(path)
            build_zones.validate_pmtiles(path)
            # Second call is a no-op when already in canonical order.
            before = path.read_bytes()
            build_zones.normalize_pmtiles_layout(path)
            self.assertEqual(path.read_bytes(), before)

    def test_rejects_oversized_metadata(self) -> None:
        with self.assertRaisesRegex(ValueError, "metadata length"):
            self._validate(
                make_pmtiles_bytes(
                    internal_compression=1,
                    force_metadata_len=build_zones.PMTILES_METADATA_LIMIT + 1,
                )
            )

    def test_rejects_tiles_key_and_bad_scheme(self) -> None:
        meta_tiles = valid_metadata()
        meta_tiles["tiles"] = ["https://example.com/{z}/{x}/{y}.pbf"]
        with self.assertRaisesRegex(ValueError, "'tiles'"):
            self._validate(make_pmtiles_bytes(metadata=meta_tiles))

        meta_tms = valid_metadata()
        meta_tms["scheme"] = "tms"
        with self.assertRaisesRegex(ValueError, "scheme"):
            self._validate(make_pmtiles_bytes(metadata=meta_tms))

    def test_rejects_missing_required_vector_layer(self) -> None:
        meta = valid_metadata()
        meta["vector_layers"] = [
            layer for layer in meta["vector_layers"] if layer["id"] != "place"
        ]
        with self.assertRaisesRegex(ValueError, "place"):
            self._validate(make_pmtiles_bytes(metadata=meta))

    def test_rejects_non_mvt_first_tile_byte(self) -> None:
        with self.assertRaisesRegex(ValueError, "0x1a"):
            self._validate(make_pmtiles_bytes(first_tile_raw=b"\x00\x01\x02"))

    def test_sanitize_metadata_invokes_pmtiles_edit_when_tiles_present(self) -> None:
        meta = valid_metadata()
        meta["tiles"] = ["https://example.com/{z}/{x}/{y}.pbf"]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "zone.pmtiles"
            archive.write_bytes(make_pmtiles_bytes(metadata=meta))

            with mock.patch("scripts.build_zones.subprocess.run") as run_mock:
                build_zones.sanitize_pmtiles_metadata(
                    archive, "/usr/bin/pmtiles", tmp_path
                )
                self.assertEqual(run_mock.call_count, 1)
                edit_args = run_mock.call_args_list[0].args[0]
                self.assertEqual(
                    edit_args[0:3], ["/usr/bin/pmtiles", "edit", str(archive)]
                )
                meta_flag = next(
                    arg for arg in edit_args if arg.startswith("--metadata=")
                )
                cleaned = json.loads(
                    Path(meta_flag.split("=", 1)[1]).read_text(encoding="utf-8")
                )
                self.assertNotIn("tiles", cleaned)
                self.assertEqual(cleaned["scheme"], "xyz")

                build_zones.verify_with_pmtiles_cli(archive, "/usr/bin/pmtiles")
                self.assertEqual(run_mock.call_count, 2)
                self.assertEqual(
                    run_mock.call_args_list[1].args[0],
                    ["/usr/bin/pmtiles", "verify", str(archive)],
                )


class ZipValidationTest(unittest.TestCase):
    """Tests for zone ZIP bundle validation."""

    def setUp(self) -> None:
        self.zone_id = "north-eastern-zone"
        self.zone: build_zones.ZoneConfig = {
            "id": self.zone_id,
            "name": "North-Eastern Zone",
            "coverage": "Assam",
            "pmtiles": "north-eastern-zone.pmtiles",
            "pbf": "north-eastern-zone-latest.osm.pbf",
            "poi": "north-eastern-zone.poi",
            "rd5": ["E85_N20.rd5"],
        }

    def test_valid_zip_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / f"{self.zone_id}.zip"
            with ZipFile(archive, "w", compression=ZIP_STORED) as zf:
                zf.writestr(self.zone["pmtiles"], b"pmtiles")
                zf.writestr(self.zone["poi"], b"poi")
                zf.writestr("segments/E85_N20.rd5", b"rd5")
                zf.writestr("NOTICE.txt", b"notice")
            build_zones.validate_zip_bundle(archive, self.zone)

    def test_rejects_map_file_or_extra_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / f"{self.zone_id}.zip"
            with ZipFile(archive, "w", compression=ZIP_STORED) as zf:
                zf.writestr(self.zone["pmtiles"], b"pmtiles")
                zf.writestr(self.zone["poi"], b"poi")
                zf.writestr("segments/E85_N20.rd5", b"rd5")
                zf.writestr("north-eastern-zone.map", b"legacy")
            with self.assertRaisesRegex(ValueError, "unexpected entries"):
                build_zones.validate_zip_bundle(archive, self.zone)

    def test_rejects_unsafe_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / f"{self.zone_id}.zip"
            with ZipFile(archive, "w", compression=ZIP_STORED) as zf:
                zf.writestr(self.zone["pmtiles"], b"pmtiles")
                zf.writestr(self.zone["poi"], b"poi")
                zf.writestr("segments/E85_N20.rd5", b"rd5")
                zf.writestr("../evil.txt", b"x")
            with self.assertRaisesRegex(ValueError, "unsafe entry path"):
                build_zones.validate_zip_bundle(archive, self.zone)


class CatalogMergeTest(unittest.TestCase):
    """Tests for multi-country catalog.json merging."""

    def _sample_manifest(
        self, country_id: str, name: str, version: str, zone_id: str
    ) -> build_zones.CountryManifest:
        return {
            "id": country_id,
            "name": name,
            "version": version,
            "generatedAtUtc": "2026-12-05T10:00:00Z",
            "zones": [
                {
                    "id": zone_id,
                    "name": zone_id.title(),
                    "coverage": "Sample coverage",
                    "fileName": f"{zone_id}.zip",
                    "downloadUrl": f"https://github.com/SaltMango/navbeam-maps/releases/download/{version}/{zone_id}.zip",
                    "sizeBytes": 1234,
                    "sha256": "abc",
                    "pmtilesFile": f"{zone_id}.pmtiles",
                    "poiFile": f"{zone_id}.poi",
                    "rd5Count": 1,
                }
            ],
        }

    def test_creates_updates_and_orders_countries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            catalog_path = Path(tmp) / "catalog.json"
            uk_v1 = self._sample_manifest("uk", "United Kingdom", "uk-2026-12", "scotland")
            india_v1 = self._sample_manifest("india", "India", "india-2026-12", "southern-zone")
            india_v2 = self._sample_manifest("india", "India", "india-2027-01", "southern-zone")

            build_zones.merge_into_catalog(catalog_path, uk_v1, country_order=["india", "uk"])
            catalog = build_zones.merge_into_catalog(
                catalog_path, india_v1, country_order=["india", "uk"]
            )
            self.assertEqual(catalog["schemaVersion"], 1)
            self.assertEqual([c["id"] for c in catalog["countries"]], ["india", "uk"])

            updated = build_zones.merge_into_catalog(
                catalog_path, india_v2, country_order=["india", "uk"]
            )
            self.assertEqual(len(updated["countries"]), 2)
            self.assertEqual(updated["countries"][0]["version"], "india-2027-01")


if __name__ == "__main__":
    unittest.main()
