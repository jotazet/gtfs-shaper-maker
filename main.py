import argparse
import math
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import gtfs_kit as gk
import pandas as pd

import docker_manager
from router import GraphHopperClient, fetch_trip_geometry

# Mode names accepted on the CLI -> GTFS route_type
MODE_ROUTE_TYPES = {"tram": 0, "rail": 2, "bus": 3}

# Rail/tram use OpenRailRouting, whose matcher can fill gaps itself.
FILL_GAPS_ROUTE_TYPES = {0, 2}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate GTFS shapes.txt using GraphHopper-based routing engines in Docker."
    )
    parser.add_argument("file_name", nargs="?", help="Path to the GTFS zip file")
    parser.add_argument("--osm", type=Path,
                        help="Path to the OSM extract (.osm.pbf) covering the feed area")
    parser.add_argument("--modes", default="tram,rail,bus",
                        help="Comma-separated modes to shape: tram,rail,bus (default: all)")
    parser.add_argument("--workers", type=int, default=12,
                        help="Parallel requests to the routing engines (default: 12)")
    parser.add_argument("--gps-accuracy", type=int, default=50,
                        help="Map matching GPS accuracy in metres (default: 50)")
    parser.add_argument("--force-reimport", action="store_true",
                        help="Clear the graph caches and re-import the OSM file")
    parser.add_argument("--teardown", action="store_true",
                        help="Stop the Docker containers (standalone, or after the run)")
    return parser.parse_args(argv)


def parse_modes(modes_arg):
    route_types = set()
    for mode in modes_arg.split(","):
        mode = mode.strip().lower()
        if not mode:
            continue
        if mode not in MODE_ROUTE_TYPES:
            sys.exit(f"Unknown mode '{mode}'. Available modes: {', '.join(MODE_ROUTE_TYPES)}")
        route_types.add(MODE_ROUTE_TYPES[mode])
    if not route_types:
        sys.exit("No valid modes selected.")
    return route_types


def build_tasks(feed, route_types):
    """Group trips by identical stop sequences.

    Returns a list of (route_type, stop_ids, trip_ids) with one entry per
    unique stop sequence, so each sequence is routed only once and the
    resulting shape is shared by all trips that follow it.
    """
    routes = feed.routes[feed.routes["route_type"].isin(route_types)]
    trips = feed.trips[feed.trips["route_id"].isin(routes["route_id"])]
    trip_route_type = (
        trips.merge(routes[["route_id", "route_type"]], on="route_id")
        .set_index("trip_id")["route_type"]
        .to_dict()
    )
    stop_times = feed.stop_times[feed.stop_times["trip_id"].isin(trips["trip_id"])]

    sequences = defaultdict(list)
    for trip_id, group in stop_times.groupby("trip_id"):
        stop_ids = group.sort_values("stop_sequence")["stop_id"].tolist()
        if len(stop_ids) < 3:
            continue
        sequences[(trip_route_type[trip_id], tuple(stop_ids))].append(trip_id)

    return [(rt, list(stop_ids), trip_ids) for (rt, stop_ids), trip_ids in sequences.items()]


# Max distance (metres) the simplified polyline may deviate from the original
# geometry. Small enough to stay on the road and keep every stop on the line,
# large enough to drop redundant points on straight segments.
SIMPLIFY_TOLERANCE_M = 5.0


def simplify_coordinates(coords, tolerance_m=SIMPLIFY_TOLERANCE_M):
    """Ramer-Douglas-Peucker simplification of a [[lon, lat], ...] polyline.

    Unlike naive every-Nth thinning, this keeps the line within tolerance_m of
    every original point, so it preserves corners, detours and stop positions
    (a stop lying on the route stays on the simplified line) while still
    dropping redundant points along straights.
    """
    if len(coords) <= 2:
        return coords

    lat0 = coords[len(coords) // 2][1]
    kx = math.cos(math.radians(lat0)) * 111320.0  # metres per degree longitude
    ky = 110540.0                                  # metres per degree latitude
    pts = [(lon * kx, lat * ky) for lon, lat in coords]

    keep = [False] * len(coords)
    keep[0] = keep[-1] = True
    stack = [(0, len(coords) - 1)]
    while stack:
        start, end = stack.pop()
        ax, ay = pts[start]
        bx, by = pts[end]
        dx, dy = bx - ax, by - ay
        seg2 = dx * dx + dy * dy
        dmax, idx = 0.0, -1
        for i in range(start + 1, end):
            px, py = pts[i]
            if seg2 == 0:
                d = math.hypot(px - ax, py - ay)
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg2
                t = 0.0 if t < 0 else 1.0 if t > 1 else t
                d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
            if d > dmax:
                dmax, idx = d, i
        if dmax > tolerance_m and idx != -1:
            keep[idx] = True
            stack.append((start, idx))
            stack.append((idx, end))
    return [coords[i] for i in range(len(coords)) if keep[i]]


def fetch_shape(client, stop_coords, stop_ids):
    points = []
    for stop_id in stop_ids:
        lat, lon = stop_coords.get(stop_id, (None, None))
        if lat is None or lon is None:
            return None, "skipped"
        points.append((lat, lon))

    coords, method = fetch_trip_geometry(client, points)
    if coords is None:
        return None, method
    return simplify_coordinates(coords), method


def main(argv=None):
    args = parse_args(argv)

    if args.file_name is None:
        if args.teardown:
            docker_manager.teardown()
            return
        sys.exit("No GTFS file given. Usage: python main.py <gtfs.zip> --osm <map.osm.pbf>")

    input_path = Path(args.file_name)
    if not input_path.is_file():
        sys.exit(f"GTFS file not found: {input_path}")
    if args.osm is None:
        sys.exit("--osm is required: path to an OSM extract (.osm.pbf) covering the feed area, "
                 "e.g. from https://download.geofabrik.de/")
    if not args.osm.is_file():
        sys.exit(f"OSM file not found: {args.osm}")

    route_types = parse_modes(args.modes)
    start = time.time()

    # 1. Load GTFS data
    print(f"Loading GTFS feed {input_path}...")
    feed = gk.read_feed(input_path, dist_units="km")

    # 2. Collect unique stop sequences for the selected modes
    tasks = build_tasks(feed, route_types)
    if not tasks:
        sys.exit("No trips with at least 3 stops found for the selected modes.")
    used_route_types = {rt for rt, _, _ in tasks}
    trip_count = sum(len(trip_ids) for _, _, trip_ids in tasks)
    print(f"Found {trip_count} trips in {len(tasks)} unique stop sequences.")

    # 3. Start the routing engines (Docker) and wait until they are ready
    targets = docker_manager.ensure_engines(args.osm, used_route_types, args.force_reimport)
    clients = {
        rt: GraphHopperClient(
            base_url, profile,
            gps_accuracy=args.gps_accuracy,
            fill_gaps=rt in FILL_GAPS_ROUTE_TYPES,
        )
        for rt, (base_url, profile) in targets.items()
    }

    # 4. Cache of stop coordinates
    stop_coords = {
        row["stop_id"]: (row["stop_lat"], row["stop_lon"])
        for _, row in feed.stops.iterrows()
    }

    # 5. Fetch one shape per unique stop sequence, in parallel
    all_shapes = []
    methods = Counter()
    skipped_trips = []
    shape_count = 0

    print(f"Generating shapes with {args.workers} parallel workers...")
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(fetch_shape, clients[rt], stop_coords, stop_ids): (rt, trip_ids)
            for rt, stop_ids, trip_ids in tasks
        }
        for future in as_completed(futures):
            _, trip_ids = futures[future]
            coords, method = future.result()
            methods[method] += 1
            if coords is None:
                skipped_trips.extend(trip_ids)
                continue

            shape_id = f"sh_{shape_count}"
            shape_count += 1
            all_shapes.append(pd.DataFrame({
                "shape_id": shape_id,
                "shape_pt_lat": [lat for lon, lat in coords],
                "shape_pt_lon": [lon for lon, lat in coords],
                "shape_pt_sequence": range(len(coords)),
                "shape_dist_traveled": None,
            }))
            feed.trips.loc[feed.trips["trip_id"].isin(trip_ids), "shape_id"] = shape_id

    # 6. Combine all shapes and save the updated GTFS file
    if not all_shapes:
        sys.exit("No shapes could be generated - check that the OSM extract covers the feed "
                 "area and that the routing engines are healthy.")
    feed.shapes = pd.concat(all_shapes, ignore_index=True)

    output_path = input_path.with_name(f"shaped-{input_path.name}")
    feed.to_file(output_path)

    print(f"\nDone: {output_path}")
    print(f"  shapes generated:      {shape_count} "
          f"(map matched: {methods['match']}, routed via stops: {methods['route']}, "
          f"routed start-end only: {methods['route_endpoints']})")
    if skipped_trips:
        print(f"  trips without a shape: {len(skipped_trips)} "
              f"(e.g. {', '.join(map(str, skipped_trips[:5]))})")
    print(f"Execution time: {time.time() - start:.2f} seconds")

    if args.teardown:
        docker_manager.teardown()


if __name__ == "__main__":
    main()
