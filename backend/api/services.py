"""External API clients (OSRM routing, Nominatim geocoding, Open-Meteo
weather) plus route geometry / checkpoint sampling.

All providers are free and need no API key. Every call is cached in-process
(small LRU) so repeated plans for the same corridor don't re-hit upstreams.
"""
from __future__ import annotations

import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import requests

OSRM_BASE = os.environ.get("OSRM_BASE_URL", "https://router.project-osrm.org")
NOMINATIM_BASE = os.environ.get("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org")
OPEN_METEO_BASE = os.environ.get("OPEN_METEO_BASE_URL", "https://api.open-meteo.com")
USER_AGENT = "spotter-weather-truck-routing/1.0 (+https://github.com/Hanish2022/spotter-weather-truck-routing)"
TIMEOUT = 20

MILES_PER_METER = 1 / 1609.344


class UpstreamError(Exception):
    """Raised when a third-party API cannot satisfy the request."""


# ---------------------------------------------------------------- geocoding
class GeocodeUnavailable(Exception):
    """Nominatim refused or failed (it blocks busy shared hosting IPs); the
    browser geocodes instead and re-posts coordinates."""


@lru_cache(maxsize=256)
def geocode(place: str) -> dict:
    try:
        resp = requests.get(
            f"{NOMINATIM_BASE}/search",
            params={"q": place, "format": "jsonv2", "limit": 1},
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        results = resp.json()  # a block page is HTML, so this can fail too
    except (requests.RequestException, ValueError) as exc:
        raise GeocodeUnavailable(place) from exc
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


class WeatherNeeded(Exception):
    """Open-Meteo refused the server (429: free quota is per IP, and hosted
    free tiers share IPs). Carries what the browser should fetch instead."""

    def __init__(self, cells: list, params: dict):
        super().__init__("weather needed from client")
        self.cells, self.params = cells, params


def weather_params(start: datetime, end: datetime) -> dict:
    """Open-Meteo query (minus coordinates); also sent to the browser fallback."""
    return {
        "hourly": "wind_speed_10m,rain,showers,snowfall",
        "wind_speed_unit": "mph",
        "precipitation_unit": "inch",
        "start_date": start.date().isoformat(),
        "end_date": end.date().isoformat(),
        "timezone": "UTC",
    }


_HOUR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:00$")


def _num(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v < 1000:
        raise ValueError("bad weather value")
    return float(v)


def parse_hourly(h: dict) -> dict:
    """Open-Meteo ``hourly`` block -> {hour_iso: (wind_mph, rain_in_hr, snow_in_hr)}.
    Rain is rain + showers; ``precipitation`` is not used because it also
    contains snowfall's water equivalent. Strict, since the browser fallback
    sends this block back to us."""
    cols = [h["time"], h["wind_speed_10m"], h["rain"], h["showers"], h["snowfall"]]
    if any(not isinstance(c, list) or len(c) != len(cols[0]) for c in cols) or len(cols[0]) > 24 * 20:
        raise ValueError("bad hourly block")
    out = {}
    for t, wind, rain, showers, snow in zip(*cols):
        if not isinstance(t, str) or not _HOUR_RE.match(t):
            raise ValueError("bad hour")
        out[t] = (_num(wind), _num(rain) + _num(showers), _num(snow))
    return out


def fetch_hourly_weather(
    points: list[tuple[float, float]], start: datetime, end: datetime,
    client_weather: list | None = None,
) -> list[dict]:
    """Hourly weather for many points in batched multi-location calls.

    Returns one dict per point: {hour_iso: (wind_mph, rain_in_hr, snow_in_hr)}.
    Open-Meteo returns spec units directly (mph, inches); snowfall is snow
    depth over the preceding hour. ``client_weather`` is the browser
    fallback's [{lat, lng, hourly}] for the cells WeatherNeeded asked for.
    """
    params = weather_params(start, end)
    dates = (params["start_date"], params["end_date"])
    chunk = 40  # keeps URL length and upstream load reasonable

    def fetch(batch):
        resp = requests.get(
            f"{OPEN_METEO_BASE}/v1/forecast",
            params={
                **params,
                "latitude": ",".join(str(p[0]) for p in batch),
                "longitude": ",".join(str(p[1]) for p in batch),
            },
            headers={"User-Agent": USER_AGENT},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        locations = payload if isinstance(payload, list) else [payload]
        return [parse_hourly(loc["hourly"]) for loc in locations]

    # Open-Meteo bills each location against a 600/min free quota and its
    # model grid is ~0.1°, so snap to 0.1° cells, dedup, and cache per cell.
    cells = [(round(lat, 1), round(lng, 1)) for lat, lng in points]
    unique = list(dict.fromkeys(cells))
    now = time.monotonic()
    wanted = set(unique)
    for entry in client_weather or []:
        try:
            cell = (round(float(entry["lat"]), 1), round(float(entry["lng"]), 1))
            if cell in wanted:
                _WEATHER_CACHE[(cell, *dates)] = (now, parse_hourly(entry["hourly"]))
        except (KeyError, TypeError, ValueError):
            continue  # ignore malformed entries; still-missing cells are re-requested
    missing = [
        c for c in unique
        if (c, *dates) not in _WEATHER_CACHE or now - _WEATHER_CACHE[(c, *dates)][0] > WEATHER_TTL
    ]
    batches = [missing[i : i + chunk] for i in range(0, len(missing), chunk)]
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:  # map() keeps batch order
            fetched = [by_hour for result in pool.map(fetch, batches) for by_hour in result]
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 429 and client_weather is None:
            # Ask for every cell, not just the missing ones: the retry may land
            # on another worker process with a different cache.
            raise WeatherNeeded([list(c) for c in unique], params) from exc
        raise
    for cell, by_hour in zip(missing, fetched):
        _WEATHER_CACHE[(cell, *dates)] = (now, by_hour)
    return [_WEATHER_CACHE[(c, *dates)][1] for c in cells]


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
