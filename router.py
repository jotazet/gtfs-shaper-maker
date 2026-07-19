"""HTTP client for GraphHopper-compatible routing engines.

Works with both OpenRailRouting (tram/rail) and vanilla GraphHopper (bus):
both expose the same API surface - POST /match with a GPX body for map
matching and POST /route with a JSON body for A-to-B routing, returning
`paths[0].points.coordinates` as [lon, lat] pairs when points_encoded=false.
"""

import requests


class GraphHopperClient:
    def __init__(self, base_url, profile, gps_accuracy=50, timeout=60, fill_gaps=False):
        self.base_url = base_url.rstrip("/")
        self.profile = profile
        self.gps_accuracy = gps_accuracy
        self.timeout = timeout
        # fill_gaps is OpenRailRouting-specific: route across gaps the matcher
        # could not snap, returning one continuous path.
        self.fill_gaps = fill_gaps
        self.session = requests.Session()

    def match(self, points):
        """Map-match a sequence of (lat, lon) points. Returns [[lon, lat], ...] or None."""
        params = {
            "profile": self.profile,
            "points_encoded": "false",
            "gps_accuracy": self.gps_accuracy,
        }
        if self.fill_gaps:
            params["fill_gaps"] = "true"
        try:
            response = self.session.post(
                f"{self.base_url}/match",
                params=params,
                data=_to_gpx(points).encode("utf-8"),
                headers={"Content-Type": "application/gpx+xml"},
                timeout=self.timeout,
            )
        except requests.exceptions.RequestException:
            return None
        if response.status_code != 200:
            return None
        return _extract_coordinates(response.json())

    def route(self, points):
        """Route through a sequence of (lat, lon) points. Returns [[lon, lat], ...] or None."""
        body = {
            "profile": self.profile,
            # GraphHopper expects [lon, lat] pairs in JSON requests.
            "points": [[lon, lat] for lat, lon in points],
            "points_encoded": False,
            "instructions": False,
            "calc_points": True,
        }
        try:
            response = self.session.post(
                f"{self.base_url}/route", json=body, timeout=self.timeout
            )
        except requests.exceptions.RequestException:
            return None
        if response.status_code != 200:
            return None
        return _extract_coordinates(response.json())


def fetch_trip_geometry(client, points):
    """Fetch the geometry for a trip's stop sequence of (lat, lon) points.

    Tries map matching first, then routing through all stops, then routing
    only between the first and last stop. Returns (coords, method) where
    coords is [[lon, lat], ...] or None and method is one of
    'match', 'route', 'route_endpoints', 'skipped'.
    """
    coords = client.match(points)
    if coords and len(coords) >= 2:
        return coords, "match"

    coords = client.route(points)
    if coords and len(coords) >= 2:
        return coords, "route"

    if len(points) >= 2:
        coords = client.route([points[0], points[-1]])
        if coords and len(coords) >= 2:
            return coords, "route_endpoints"

    return None, "skipped"


def _to_gpx(points):
    trkpts = "\n".join(
        f'      <trkpt lat="{lat}" lon="{lon}"/>' for lat, lon in points
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="gtfs-shaper-maker" xmlns="http://www.topografix.com/GPX/1/1">\n'
        "  <trk>\n"
        "    <trkseg>\n"
        f"{trkpts}\n"
        "    </trkseg>\n"
        "  </trk>\n"
        "</gpx>\n"
    )


def _extract_coordinates(data):
    paths = data.get("paths") or []
    if not paths:
        return None
    coords = (paths[0].get("points") or {}).get("coordinates") or []
    if not coords:
        return None
    # Drop the elevation component if present, keep [lon, lat].
    return [[point[0], point[1]] for point in coords]
