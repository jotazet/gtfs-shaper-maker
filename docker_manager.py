"""Manages the Docker-based routing engines (OpenRailRouting + GraphHopper).

Starts the containers defined in docker/docker-compose.yml, waits until they
are ready (the first start imports the OSM graph, which can take many
minutes), and detects OSM file changes via a checksum marker so graph caches
are rebuilt when a different .osm.pbf is supplied.
"""

import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

import requests

DOCKER_DIR = Path(__file__).resolve().parent / "docker"
COMPOSE_FILE = DOCKER_DIR / "docker-compose.yml"

# GTFS route_type -> (compose service, base url, routing profile, cache subdir)
MODE_TARGETS = {
    0: ("railrouting", "http://localhost:45889", "tram", "rail"),
    2: ("railrouting", "http://localhost:45889", "rail", "rail"),
    3: ("graphhopper-bus", "http://localhost:45890", "bus", "bus"),
}

SERVICE_CACHES = {"railrouting": "rail", "graphhopper-bus": "bus"}

READY_POLL_INTERVAL_S = 3
READY_TIMEOUT_S = 3600


def ensure_engines(osm_path, route_types, force_reimport=False):
    """Start the routing engines needed for the given route types and wait
    until they answer requests. Returns {route_type: (base_url, profile)}."""
    _preflight()

    osm_path = Path(osm_path).resolve()
    services = sorted({MODE_TARGETS[rt][0] for rt in route_types})

    print("Checking OSM file checksum...")
    checksum = _sha256(osm_path)
    for service in services:
        _prepare_cache(service, checksum, force_reimport)

    _write_env(osm_path)

    print(f"Starting routing engines: {', '.join(services)} (docker compose up)...")
    _compose("up", "-d", "--build", *services)

    for service in services:
        _wait_until_ready(service)

    return {rt: (MODE_TARGETS[rt][1], MODE_TARGETS[rt][2]) for rt in route_types}


def teardown():
    """Stop and remove the routing engine containers."""
    _preflight()
    # Compose needs OSM_FILE for interpolation even on `down`; if the tool
    # never ran, write a placeholder so teardown works.
    if not (DOCKER_DIR / ".env").exists():
        _write_env("/dev/null")
    print("Stopping routing engines (docker compose down)...")
    _compose("down")


def _preflight():
    if shutil.which("docker") is None:
        sys.exit("Docker is not installed (the 'docker' command was not found). "
                 "Install Docker: https://docs.docker.com/get-docker/")
    result = subprocess.run(
        ["docker", "info"], capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.exit("The Docker daemon is not running. Start Docker and try again.\n"
                 f"({result.stderr.strip().splitlines()[-1] if result.stderr.strip() else 'docker info failed'})")
    result = subprocess.run(
        ["docker", "compose", "version"], capture_output=True, text=True
    )
    if result.returncode != 0:
        sys.exit("The 'docker compose' plugin is not available. "
                 "Install Docker Compose v2: https://docs.docker.com/compose/install/")


def _prepare_cache(service, checksum, force_reimport):
    cache_dir = DOCKER_DIR / "cache" / SERVICE_CACHES[service]
    cache_dir.mkdir(parents=True, exist_ok=True)
    marker = cache_dir / ".pbf.sha256"

    cache_populated = any(entry.name != marker.name for entry in cache_dir.iterdir())
    stale = marker.read_text().strip() != checksum if marker.exists() else cache_populated

    if force_reimport or stale:
        reason = "--force-reimport" if force_reimport else "OSM file changed"
        print(f"{reason}: clearing the '{SERVICE_CACHES[service]}' graph cache, "
              f"'{service}' will re-import on start...")
        # Ignore errors: the service may simply not be running/created yet.
        subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_FILE), "stop", service],
            capture_output=True, text=True, cwd=DOCKER_DIR,
        )
        for entry in cache_dir.iterdir():
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()

    marker.write_text(checksum + "\n")


def _write_env(osm_path):
    (DOCKER_DIR / ".env").write_text(f"OSM_FILE={osm_path}\n")


def _compose(*args):
    result = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), *args],
        cwd=DOCKER_DIR, text=True,
    )
    if result.returncode != 0:
        sys.exit(f"'docker compose {' '.join(args)}' failed (exit code {result.returncode}).")


def _wait_until_ready(service):
    base_url = next(t[1] for t in MODE_TARGETS.values() if t[0] == service)
    print(f"Waiting for '{service}' at {base_url} "
          "(the first start imports the OSM graph and can take many minutes)...")
    started = time.time()
    last_note = started
    while time.time() - started < READY_TIMEOUT_S:
        for endpoint in ("/health", "/info"):
            try:
                if requests.get(base_url + endpoint, timeout=3).status_code == 200:
                    print(f"'{service}' is ready.")
                    return
            except requests.exceptions.RequestException:
                pass
        _fail_if_exited(service)
        if time.time() - last_note > 30:
            elapsed = int(time.time() - started)
            print(f"Still waiting for '{service}' ({elapsed}s)... "
                  f"Follow progress with: docker compose -f {COMPOSE_FILE} logs -f {service}")
            last_note = time.time()
        time.sleep(READY_POLL_INTERVAL_S)
    sys.exit(f"'{service}' did not become ready within {READY_TIMEOUT_S // 60} minutes. "
             f"Check the logs: docker compose -f {COMPOSE_FILE} logs {service}")


def _fail_if_exited(service):
    result = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "ps", "--all", "--format", "json", service],
        capture_output=True, text=True, cwd=DOCKER_DIR,
    )
    output = result.stdout.strip()
    if result.returncode != 0 or not output:
        return
    try:
        # Newer compose prints one JSON object per line, older ones a JSON array.
        entries = json.loads(output) if output.startswith("[") else [
            json.loads(line) for line in output.splitlines()
        ]
    except json.JSONDecodeError:
        return
    for entry in entries:
        if entry.get("State", "") in ("exited", "dead", "restarting"):
            sys.exit(f"Container for '{service}' exited unexpectedly. "
                     f"Check the logs: docker compose -f {COMPOSE_FILE} logs {service}")


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
