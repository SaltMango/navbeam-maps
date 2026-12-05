# NavBeam India offline maps

Download an offline bundle for NavBeam on Android from the [latest release](https://github.com/SaltMango/navbeam-maps/releases/latest). Each ZIP contains an OpenMapTiles-compatible PMTiles v3 vector map archive, a Mapsforge point-of-interest search index, and BRouter routing segments. Pick the zones that cover your trip.

| Zone | States and union territories | ZIP |
| --- | --- | --- |
| Southern | Kerala, Tamil Nadu, Karnataka, Andhra Pradesh, Telangana, Puducherry, Lakshadweep, Andaman & Nicobar | [southern-zone.zip](https://github.com/SaltMango/navbeam-maps/releases/latest/download/southern-zone.zip) |
| Western | Maharashtra, Gujarat, Goa, Dadra & Nagar Haveli, Daman & Diu | [western-zone.zip](https://github.com/SaltMango/navbeam-maps/releases/latest/download/western-zone.zip) |
| Central | Madhya Pradesh, Chhattisgarh, Uttar Pradesh, Uttarakhand | [central-zone.zip](https://github.com/SaltMango/navbeam-maps/releases/latest/download/central-zone.zip) |
| Northern | Delhi, Rajasthan, Haryana, Punjab, Chandigarh, Himachal Pradesh, Jammu & Kashmir, Ladakh | [northern-zone.zip](https://github.com/SaltMango/navbeam-maps/releases/latest/download/northern-zone.zip) |
| Eastern | West Bengal, Odisha, Bihar, Jharkhand | [eastern-zone.zip](https://github.com/SaltMango/navbeam-maps/releases/latest/download/eastern-zone.zip) |
| North-Eastern | Assam, Sikkim, Arunachal Pradesh, Meghalaya, Manipur, Mizoram, Nagaland, Tripura | [north-eastern-zone.zip](https://github.com/SaltMango/navbeam-maps/releases/latest/download/north-eastern-zone.zip) |

## Import into NavBeam

1. Download your zone ZIP to your phone and extract it in Android's Files app (or import the ZIP directly if supported by your NavBeam version).
2. Open **Menu** in NavBeam and tap the provider row under **Map & Routing API**. Select **OSM** and tap **Confirm** if you're switching providers.
3. Open the provider row again and tap **Manage Map** to reach **Offline India Zones**.
4. Tap **Import** or **Import Update** on the matching zone card. Select the extracted `.pmtiles` and `.poi` files and every `.rd5` file in `segments/`, one file at a time.

## Verify a download

Save [checksums.sha256](https://github.com/SaltMango/navbeam-maps/releases/latest/download/checksums.sha256) from the same release alongside the ZIPs you downloaded. In that directory, run the command for your operating system. Each downloaded ZIP should report `OK`.

```sh
sha256sum --ignore-missing -c checksums.sha256  # Linux
shasum -a 256 --ignore-missing -c checksums.sha256  # macOS
```

The [release manifest](https://github.com/SaltMango/navbeam-maps/releases/latest/download/manifest.json) includes the size and SHA-256 hash of each bundle.

## Build and publish

In GitHub Actions, run **Release India offline maps** to build and publish all six zones. The default tag is `india-YYYY-MM` in UTC. The same workflow runs on the first day of each month at 03:00 UTC from the default branch.

Enter a comma-separated `zones` filter to publish a test prerelease. Filtered runs use `india-YYYY-MM-test` by default, keeping all six download links on the latest full release. To use a custom tag, enter it in `tag_name`. Reruns against an existing tag update its map assets and release notes.

Run the packager locally with Python 3.11+, Java 25+ (for Planetiler `latest`), and optionally `pmtiles` (`go-pmtiles`) on `PATH`:

```sh
python3 scripts/build_zones.py
python3 scripts/build_zones.py --tag india-local-test --zones north-eastern-zone
```

Each successful build replaces the generated zone bundles, checksum list and manifest in `dist/` with the selected set. The script downloads one zone at a time from Geofabrik, builds PMTiles v3 vector tiles via Planetiler, validates PMTiles headers/metadata/MVT tiles, and verifies the resulting ZIP structure.

## License

The repository's packaging code and release workflow are licensed under the GNU General Public License v3.0. [Full license text](LICENSE)

## Attribution

Map data © OpenStreetMap contributors (ODbL), vector tiles generated with Planetiler (OpenMapTiles schema, PMTiles v3), POI search with Mapsforge, routed with BRouter

Each zone ZIP includes a notice with the map data license and upstream links. [Data notice](NOTICE.txt)

[OpenStreetMap copyright](https://www.openstreetmap.org/copyright) · [Open Database License 1.0 for map data](https://opendatacommons.org/licenses/odbl/1-0/) · [Planetiler](https://github.com/onthegomap/planetiler) · [OpenMapTiles](https://openmaptiles.org/) · [Mapsforge license](https://github.com/mapsforge/mapsforge/blob/master/COPYING.LESSER) · [BRouter license](https://github.com/abrensch/brouter/blob/master/LICENSE)
