"""External API clients (OSRM routing, Nominatim geocoding, Open-Meteo
weather) plus route geometry / checkpoint sampling.

All providers are free and need no API key. Every call is cached in-process
(small LRU) so repeated plans for the same corridor don't re-hit upstreams.
"""
from __future__ import annotations

import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import requests

OSRM_BASE = os.environ.get("OSRM_BASE_URL", "https://router.project-osrm.org")
NOMINATIM_BASE = os.environ.get("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org")
OPEN_METEO_BASE = os.environ.get("OPEN_METEO_BASE_URL", "https://api.open-meteo.com")
USER_AGENT = "SpotterAssessment-WeatherTruckRouting/1.0 (coding assessment)"
TIMEOUT = 20

MILES_PER_METER = 1 / 1609.344


class UpstreamError(Exception):
    """Raised when a third-party API cannot satisfy the request."""


# ---------------------------------------------------------------- geocoding
@lru_cache(maxsize=256)
def geocode(place: str) -> dict:
    resp = requests.get(
        f"{NOMINATIM_BASE}/search",
        params={"q": place, "format": "jsonv2", "limit": 1},
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    results = resp.json()
    if not results:
        raise UpstreamError(f"Could not find a location for '{place}'.")
    top = results[0]
    return {
        "name": top.get("display_name", place),
        "lat": float(top["lat"]),
        "lng": float(top["lon"]),
    }


# ------------------------------------------------------------------ routing
@lru_cache(maxsize=128)  # callers treat results as read-only
def _osrm_route(coords: tuple[tuple[float, float], ...], alternatives: bool) -> list[dict]:
    """coords are (lng, lat) pairs, OSRM order."""
    path = ";".join(f"{lng},{lat}" for lng, lat in coords)
    resp = requests.get(
        f"{OSRM_BASE}/route/v1/driving/{path}",
        params={
            "alternatives": "true" if alternatives else "false",
            "overview": "full",
            "geometries": "geojson",
            "steps": "false",
            "annotations": "duration",
        },
        headers={"User-Agent": USER_AGENT},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise UpstreamError("Routing service could not find a drivable route.")
    return data["routes"]


def _haversine_miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    """a, b are (lat, lng)."""
    r = 3958.8
    lat1, lng1, lat2, lng2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlat, dlng = lat2 - lat1, lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def _geometry_latlng(route: dict) -> list[tuple[float, float]]:
    return [(lat, lng) for lng, lat in route["geometry"]["coordinates"]]


def vertex_seconds(route: dict) -> list[float] | None:
    """Cumulative drive seconds at each geometry vertex from OSRM's
    per-segment duration annotations (legs concatenated), scaled so the last
    vertex equals the route duration. None if the shapes don't line up."""
    durations = [d for leg in route.get("legs", []) for d in leg.get("annotation", {}).get("duration", [])]
    if len(durations) + 1 != len(route["geometry"]["coordinates"]):
        return None
    cumulative = [0.0]
    for d in durations:
        cumulative.append(cumulative[-1] + d)
    scale = route["duration"] / cumulative[-1] if cumulative[-1] else 1.0
    return [c * scale for c in cumulative]


def _is_distinct(route: dict, existing: list[dict]) -> bool:
    """A generated variant counts as a real alternative only if its distance
    differs meaningfully from routes we already have (avoids near-duplicates
    that differ by a single street)."""
    for other in existing:
        if abs(route["distance"] - other["distance"]) / max(other["distance"], 1) < 0.02:
            return False
    return True


def fetch_routes(origin: dict, destination: dict, wanted: int = 3) -> list[dict]:
    """Return up to ``wanted`` routes: OSRM alternatives first; if OSRM
    returns fewer (common — it often returns 1-2), synthesise variants by
    routing via waypoints offset perpendicular from the corridor midpoint.
    Each route is tagged with how it was produced so the UI can be honest.
    """
    o = (origin["lng"], origin["lat"])
    d = (destination["lng"], destination["lat"])
    routes = [dict(r, source="OSRM alternative") for r in _osrm_route((o, d), True)]

    if len(routes) >= wanted:
        return routes[:wanted]

    # Perpendicular offsets (degrees, scaled by corridor length) either side
    # of the midpoint, growing until we have enough distinct routes.
    mid_lat = (origin["lat"] + destination["lat"]) / 2
    mid_lng = (origin["lng"] + destination["lng"]) / 2
    dlat = destination["lat"] - origin["lat"]
    dlng = destination["lng"] - origin["lng"]
    length = math.hypot(dlat, dlng) or 1.0
    perp = (-dlng / length, dlat / length)  # unit vector, (lat, lng) space

    def variant(scale_sign):
        scale, sign = scale_sign
        via = (mid_lng + sign * perp[1] * length * scale, mid_lat + sign * perp[0] * length * scale)
        try:
            return _osrm_route((o, via, d), False)[0]
        except (requests.RequestException, UpstreamError):
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        for scale in (0.08, 0.16, 0.28, 0.45):
            # Both sides of the corridor for this scale are fetched in parallel.
            for candidate in pool.map(variant, [(scale, 1), (scale, -1)]):
                if len(routes) >= wanted:
                    return routes
                if candidate and _is_distinct(candidate, routes):
                    routes.append(dict(candidate, source="via waypoint variant"))
    return routes


# --------------------------------------------------------------- checkpoints
def sample_checkpoints(
    geometry: list[tuple[float, float]],
    spacing_miles: float,
    departure: datetime,
    duration_seconds: float,
    total_miles: float,
    seconds_at_vertex: list[float] | None = None,
) -> list[dict]:
    """Walk the polyline placing a checkpoint every ``spacing_miles``.

    ETA is interpolated from OSRM's per-segment durations
    (``seconds_at_vertex``, see vertex_seconds); without them it falls back
    to constant average speed (route duration / route distance).
    Each checkpoint's ``segment_miles`` is half the gap to its neighbours
    (midpoint weighting), so the weights sum to the route length.
    """
    cumulative = [0.0]
    for prev, cur in zip(geometry, geometry[1:]):
        cumulative.append(cumulative[-1] + _haversine_miles(prev, cur))
    polyline_miles = cumulative[-1] or total_miles
    # Scale polyline distances onto OSRM's authoritative route distance.
    scale = total_miles / polyline_miles if polyline_miles else 1.0
    avg_mph = total_miles / (duration_seconds / 3600) if duration_seconds else 55.0

    targets = []
    dist = 0.0
    while dist < total_miles:
        targets.append(dist)
        dist += spacing_miles
    targets.append(total_miles)

    checkpoints = []
    seg = 0
    for i, target in enumerate(targets):
        target_poly = target / scale
        while seg < len(cumulative) - 2 and cumulative[seg + 1] < target_poly:
            seg += 1
        seg_len = cumulative[seg + 1] - cumulative[seg]
        frac = 0.0 if seg_len == 0 else (target_poly - cumulative[seg]) / seg_len
        frac = min(max(frac, 0.0), 1.0)
        lat = geometry[seg][0] + frac * (geometry[seg + 1][0] - geometry[seg][0])
        lng = geometry[seg][1] + frac * (geometry[seg + 1][1] - geometry[seg][1])
        if seconds_at_vertex:
            sec = seconds_at_vertex[seg] + frac * (seconds_at_vertex[seg + 1] - seconds_at_vertex[seg])
        else:
            sec = target / avg_mph * 3600 if avg_mph else 0.0
        prev_target = targets[i - 1] if i > 0 else target
        next_target = targets[i + 1] if i + 1 < len(targets) else target
        checkpoints.append(
            {
                "lat": round(lat, 5),
                "lng": round(lng, 5),
                "distance_miles": round(target, 1),
                "segment_miles": round((next_target - prev_target) / 2, 2),
                "eta": departure + timedelta(seconds=sec),
            }
        )
    return checkpoints


def corridor_points(
    geometries: list[list[tuple[float, float]]],
    step_miles: float = 15,
    offsets_miles: tuple = (-40, -20, 0, 20, 40),
    cell_deg: float = 0.15,
    cap: int = 450,
) -> list[tuple[float, float]]:
    """Heatmap grid: points every ``step_miles`` along each route and at
    perpendicular offsets either side, deduped to ``cell_deg`` cells and
    stride-thinned to ``cap``."""
    points, seen = [], set()
    for geometry in geometries:
        samples, walked = [geometry[0]], 0.0
        for prev, cur in zip(geometry, geometry[1:]):
            walked += _haversine_miles(prev, cur)
            if walked >= step_miles:
                samples.append(cur)
                walked = 0.0
        if samples[-1] != geometry[-1]:
            samples.append(geometry[-1])
        for i, (lat0, lng0) in enumerate(samples):
            a, b = samples[max(i - 1, 0)], samples[min(i + 1, len(samples) - 1)]
            # Direction of travel in (east, north) miles; offset along (-north, east).
            coslat = math.cos(math.radians(lat0))
            east, north = (b[1] - a[1]) * coslat, b[0] - a[0]
            norm = math.hypot(east, north) or 1.0
            for off in offsets_miles:
                lat = lat0 + off * (east / norm) / 69.0
                lng = lng0 - off * (north / norm) / (69.0 * coslat)
                cell = (round(lat / cell_deg), round(lng / cell_deg))
                if cell not in seen:
                    seen.add(cell)
                    points.append((round(lat, 4), round(lng, 4)))
    if len(points) > cap:
        stride = len(points) / cap
        points = [points[int(i * stride)] for i in range(cap)]
    return points


def simplify_geometry(
    geometry: list[tuple[float, float]], max_points: int = 900
) -> list[list[float]]:
    """Stride-sample the polyline for the map payload (full geometry is only
    needed server-side for checkpoint placement)."""
    if len(geometry) <= max_points:
        return [[round(lat, 5), round(lng, 5)] for lat, lng in geometry]
    stride = math.ceil(len(geometry) / max_points)
    sampled = geometry[::stride]
    if sampled[-1] != geometry[-1]:
        sampled.append(geometry[-1])
    return [[round(lat, 5), round(lng, 5)] for lat, lng in sampled]


# ------------------------------------------------------------------ weather
WEATHER_TTL = 20 * 60  # seconds; forecasts update hourly
# shortcut: unbounded per-process dict, fine for one small dyno; use Redis if scaled out.
_WEATHER_CACHE: dict = {}


def fetch_hourly_weather(
    points: list[tuple[float, float]], start: datetime, end: datetime
) -> list[dict]:
    """Hourly weather for many points in batched multi-location calls.

    Returns one dict per point: {hour_iso: (wind_mph, rain_in_hr, snow_in_hr)}.
    Open-Meteo returns spec units directly (mph, inches). Rain is
    rain + showers; ``precipitation`` is not used because it also contains
    snowfall's water equivalent. Snowfall is snow depth (inches) over the
    preceding hour.
    """
    start_date = start.date().isoformat()
    end_date = end.date().isoformat()
    chunk = 40  # keeps URL length and upstream load reasonable

    def fetch(batch):
        resp = requests.get(
            f"{OPEN_METEO_BASE}/v1/forecast",
            params={
                "latitude": ",".join(str(p[0]) for p in batch),
                "longitude": ",".join(str(p[1]) for p in batch),
                "hourly": "wind_speed_10m,rain,showers,snowfall",
                "wind_speed_unit": "mph",
                "precipitation_unit": "inch",
                "start_date": start_date,
                "end_date": end_date,
                "timezone": "UTC",
            },
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        locations = payload if isinstance(payload, list) else [payload]
        out = []
        for loc in locations:
            h = loc["hourly"]
            out.append(
                {
                    t: (wind or 0.0, (rain or 0.0) + (showers or 0.0), snow or 0.0)
                    for t, wind, rain, showers, snow in zip(
                        h["time"], h["wind_speed_10m"], h["rain"], h["showers"], h["snowfall"]
                    )
                }
            )
        return out

    # Open-Meteo bills each location against a 600/min free quota and its
    # model grid is ~0.1°, so snap to 0.1° cells, dedup, and cache per cell.
    cells = [(round(lat, 1), round(lng, 1)) for lat, lng in points]
    now = time.monotonic()
    missing = list(dict.fromkeys(
        c for c in cells
        if (c, start_date, end_date) not in _WEATHER_CACHE
        or now - _WEATHER_CACHE[(c, start_date, end_date)][0] > WEATHER_TTL
    ))
    batches = [missing[i : i + chunk] for i in range(0, len(missing), chunk)]
    with ThreadPoolExecutor(max_workers=4) as pool:  # map() keeps batch order
        fetched = [by_hour for result in pool.map(fetch, batches) for by_hour in result]
    for cell, by_hour in zip(missing, fetched):
        _WEATHER_CACHE[(cell, start_date, end_date)] = (now, by_hour)
    return [_WEATHER_CACHE[(c, start_date, end_date)][1] for c in cells]


def weather_at(by_hour: dict, when: datetime) -> tuple[float, float, float]:
    """Weather for the hour containing ``when`` (UTC), clamped to the
    available forecast range."""
    when_utc = when.astimezone(timezone.utc)
    # Open-Meteo's value at T covers T-1h..T, so the bucket containing the
    # ETA is the next full hour (an exact hour keeps its own bucket).
    hour = when_utc.replace(minute=0, second=0, microsecond=0)
    if hour != when_utc:
        hour += timedelta(hours=1)
    key = hour.strftime("%Y-%m-%dT%H:00")
    if key in by_hour:
        return by_hour[key]
    keys = sorted(by_hour)
    if not keys:
        return (0.0, 0.0, 0.0)
    return by_hour[keys[0] if key < keys[0] else keys[-1]]
