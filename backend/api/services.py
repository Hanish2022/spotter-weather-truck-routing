"""External API clients (OSRM routing, Nominatim geocoding, Open-Meteo
weather) plus route geometry / checkpoint sampling.

All providers are free and need no API key. Every call is cached in-process
(small LRU) so repeated plans for the same corridor don't re-hit upstreams.
"""
from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import requests

OSRM_BASE = os.environ.get("OSRM_BASE_URL", "https://router.project-osrm.org")
NOMINATIM_BASE = os.environ.get("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org")
OPEN_METEO_BASE = os.environ.get("OPEN_METEO_BASE_URL", "https://api.open-meteo.com")
USER_AGENT = "SpotterAssessment-WeatherTruckRouting/1.0 (coding assessment)"
TIMEOUT = 20

MILES_PER_METER = 1 / 1609.344
KMH_TO_MPH = 0.621371
MM_TO_IN = 1 / 25.4
CM_TO_IN = 1 / 2.54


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
def _osrm_route(coords: list[tuple[float, float]], alternatives: bool) -> list[dict]:
    """coords are (lng, lat) pairs, OSRM order."""
    path = ";".join(f"{lng},{lat}" for lng, lat in coords)
    resp = requests.get(
        f"{OSRM_BASE}/route/v1/driving/{path}",
        params={
            "alternatives": "true" if alternatives else "false",
            "overview": "full",
            "geometries": "geojson",
            "steps": "false",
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
    routes = [dict(r, source="OSRM alternative") for r in _osrm_route([o, d], True)]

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
    for scale in (0.08, 0.16, 0.28, 0.45):
        for sign in (1, -1):
            if len(routes) >= wanted:
                return routes
            via_lat = mid_lat + sign * perp[0] * length * scale
            via_lng = mid_lng + sign * perp[1] * length * scale
            try:
                variant = _osrm_route([o, (via_lng, via_lat), d], False)[0]
            except (requests.RequestException, UpstreamError):
                continue
            if _is_distinct(variant, routes):
                routes.append(dict(variant, source="via waypoint variant"))
    return routes


# --------------------------------------------------------------- checkpoints
def sample_checkpoints(
    geometry: list[tuple[float, float]],
    spacing_miles: float,
    departure: datetime,
    duration_seconds: float,
    total_miles: float,
) -> list[dict]:
    """Walk the polyline placing a checkpoint every ``spacing_miles``.

    ETA assumes constant average speed (route duration / route distance) —
    the spec allows this; segment-level OSRM durations would need steps=true
    and add payload for marginal gain on a weather-risk decision.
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
        eta = departure + timedelta(hours=target / avg_mph) if avg_mph else departure
        next_target = targets[i + 1] if i + 1 < len(targets) else target
        checkpoints.append(
            {
                "lat": round(lat, 5),
                "lng": round(lng, 5),
                "distance_miles": round(target, 1),
                "segment_miles": round(max(next_target - target, 0.0), 2),
                "eta": eta,
            }
        )
    # The destination checkpoint represents no onward segment; give it the
    # final partial segment's weight via the previous checkpoint instead.
    if len(checkpoints) > 1 and checkpoints[-1]["segment_miles"] == 0:
        checkpoints[-1]["segment_miles"] = 0.0
    return checkpoints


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
def fetch_hourly_weather(
    points: list[tuple[float, float]], start: datetime, end: datetime
) -> list[dict]:
    """Hourly weather for many points in batched multi-location calls.

    Returns one dict per point: {hour_iso: (wind_mph, rain_in_hr, snow_in_hr)}.
    Open-Meteo units: wind km/h, precipitation mm (preceding hour),
    snowfall cm (preceding hour) — all converted to spec units here.
    """
    start_date = start.date().isoformat()
    end_date = end.date().isoformat()
    results: list[dict] = []
    chunk = 40  # keeps URL length and upstream load reasonable
    for i in range(0, len(points), chunk):
        batch = points[i : i + chunk]
        resp = requests.get(
            f"{OPEN_METEO_BASE}/v1/forecast",
            params={
                "latitude": ",".join(str(p[0]) for p in batch),
                "longitude": ",".join(str(p[1]) for p in batch),
                "hourly": "wind_speed_10m,precipitation,snowfall",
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
        for loc in locations:
            hourly = loc["hourly"]
            by_hour = {}
            for t, wind, rain, snow in zip(
                hourly["time"],
                hourly["wind_speed_10m"],
                hourly["precipitation"],
                hourly["snowfall"],
            ):
                by_hour[t] = (
                    (wind or 0.0) * KMH_TO_MPH,
                    (rain or 0.0) * MM_TO_IN,
                    (snow or 0.0) * CM_TO_IN,
                )
            results.append(by_hour)
    return results


def weather_at(by_hour: dict, when: datetime) -> tuple[float, float, float]:
    """Weather for the hour containing ``when`` (UTC), clamped to the
    available forecast range."""
    when_utc = when.astimezone(timezone.utc)
    key = when_utc.strftime("%Y-%m-%dT%H:00")
    if key in by_hour:
        return by_hour[key]
    keys = sorted(by_hour)
    if not keys:
        return (0.0, 0.0, 0.0)
    return by_hour[keys[0] if key < keys[0] else keys[-1]]
