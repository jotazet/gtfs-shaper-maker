
# 🚆 GTFS Shaper Maker

Generates a GTFS `shapes.txt` for **tram**, **rail** and **bus** trips by routing every
trip's stop sequence over OpenStreetMap data with GraphHopper-based routing engines
running locally in Docker.

The program manages the engines for you: on the first run it starts the containers,
imports your OSM extract into routing graphs (this takes a few minutes) and then
map-matches every trip. The containers and graph caches are kept between runs, so
subsequent runs start in seconds.

---

## ⚙️ How it works

| GTFS `route_type` | Mode | Engine | Profile |
|---|---|---|---|
| 0 | Tram | [OpenRailRouting](https://github.com/geofabrik/OpenRailRouting) (GraphHopper fork for railways) | `tram` |
| 2 | Rail | OpenRailRouting | `rail` |
| 3 | Bus | [GraphHopper](https://github.com/graphhopper/graphhopper) | `bus` |

Vanilla GraphHopper only routes on roads, which is why trams and trains use
Geofabrik's OpenRailRouting fork — it routes on actual railway tracks, knows that
trains cannot make sharp turns, and supports railway-specific OSM attributes
(gauge, electrification, preferred direction).

For every **unique stop sequence** (shared by all trips that follow it) the tool:

1. Map-matches the stop coordinates onto the track/road network (`/match`),
2. falls back to routing through all stops (`/route`) if matching fails,
3. falls back to routing only start → end as a last resort,
4. writes the resulting geometry as one shape shared by all trips of that sequence.

The output is a new GTFS zip (`shaped-<input>.zip`) with `shapes.txt` and the
`shape_id` column of `trips.txt` filled in.

---

## 🛠 Prerequisites

- **Docker** (with the `docker compose` plugin) — the routing engines run in containers
- **Python 3.10+**
- An **OSM extract** (`.osm.pbf`) covering your feed's area, e.g. from
  [download.geofabrik.de](https://download.geofabrik.de/)
  (for a Kraków feed: `europe/poland/malopolskie-latest.osm.pbf`)

---

## 🚀 Setup and run

```bash
git clone https://github.com/jotazet/gtfs-shaper-maker.git
cd gtfs-shaper-maker

python -m venv env
source env/bin/activate
pip install -r requirements.txt

python main.py gtfs-file-name.zip --osm malopolskie-latest.osm.pbf
```

That's it — the Docker containers are built, started and re-used automatically.

### Options

```
python main.py <gtfs.zip> --osm <map.osm.pbf> [options]

--modes tram,rail,bus   Which modes to shape (default: all three)
--workers 12            Parallel requests to the routing engines
--gps-accuracy 50       Map matching accuracy in metres
--force-reimport        Clear the graph caches and re-import the OSM file
--teardown              Stop the containers after the run
```

Stop the containers without generating anything:

```bash
python main.py --teardown
```

---

## 📌 Notes

- **First run per OSM file is slow**: both engines import the extract into a routing
  graph (minutes for a regional extract, much longer for a whole country). Progress
  can be followed with `docker compose -f docker/docker-compose.yml logs -f`.
- **Memory**: graph imports are RAM-hungry. Defaults are `-Xmx4g` for the rail engine
  and `-Xmx2g` for the bus engine; override with `RAIL_JAVA_OPTS` / `BUS_JAVA_OPTS`
  environment variables (picked up by docker-compose).
- **Changing the OSM file** is detected automatically (checksum) and triggers a
  re-import. If an import was interrupted and a cache is broken, run once with
  `--force-reimport`.
- Trips whose stops fall outside the OSM extract are reported and skipped.
- Ports used on localhost: `45889` (OpenRailRouting), `45890` (GraphHopper bus).
  These are deliberately uncommon to avoid clashing with other local services.
- This tool is still under development — contributions, bug reports and suggestions
  are welcome!
