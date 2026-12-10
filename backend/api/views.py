"""JSON API: POST /api/plan builds the full trip plan in one round trip —
routes, checkpoints with risk, recommendation, and the 0-48h heatmap grid —
so the frontend slider never needs the network again."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import requests
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import services
from .risk import Risk, checkpoint_risk, recommend, summarise

ALLOWED_SPACING = (10, 25, 50)
HEATMAP_HOURS = 48
MAX_HEATMAP_POINTS = 220


def health(_request):
    return JsonResponse({"status": "ok"})


def _parse_departure(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_place(payload: dict, field: str) -> dict:
    coords = payload.get(f"{field}_coords")
    if coords and "lat" in coords and "lng" in coords:
        return {
            "name": payload.get(field) or f"{coords['lat']}, {coords['lng']}",
            "lat": float(coords["lat"]),
            "lng": float(coords["lng"]),
        }
    place = (payload.get(field) or "").strip()
    if not place:
        raise ValueError(f"'{field}' is required.")
    return services.geocode(place)


@csrf_exempt
@require_POST
def plan(request):
    try:
        payload = json.loads(request.body or "{}")
        origin = _resolve_place(payload, "origin")
        destination = _resolve_place(payload, "destination")
        departure = _parse_departure(payload["departure"])
        load_lb = float(payload.get("load_lb", 0))
        spacing = float(payload.get("spacing_miles", 25))
        if spacing not in ALLOWED_SPACING:
            raise ValueError("spacing_miles must be one of 10, 25, 50.")
        if load_lb < 0:
            raise ValueError("load_lb cannot be negative.")
        now = datetime.now(timezone.utc)
        if departure > now + timedelta(days=15):
            raise ValueError(
                "Departure is beyond the 16-day weather forecast window; "
                "pick a date within the next two weeks."
            )
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except services.UpstreamError as exc:
        return JsonResponse({"error": str(exc)}, status=502)
    except requests.RequestException:
        return JsonResponse(
            {"error": "A third-party service (geocoding) is unreachable. Try again shortly."},
            status=502,
        )

    try:
        raw_routes = services.fetch_routes(origin, destination, wanted=3)
    except (services.UpstreamError, requests.RequestException) as exc:
        return JsonResponse({"error": f"Routing failed: {exc}"}, status=502)

    # Build checkpoints per route, then fetch weather for every unique
    # checkpoint + heatmap point in batched calls.
    routes = []
    for raw in raw_routes:
        geometry = services._geometry_latlng(raw)
        total_miles = raw["distance"] * services.MILES_PER_METER
        checkpoints = services.sample_checkpoints(
            geometry, spacing, departure, raw["duration"], total_miles
        )
        routes.append(
            {
                "source": raw.get("source", "OSRM alternative"),
                "distance_miles": round(total_miles, 1),
                "duration_seconds": raw["duration"],
                "geometry": services.simplify_geometry(geometry),
                "checkpoints": checkpoints,
            }
        )

    # Heatmap grid: checkpoints of all routes (deduped to ~0.05° cells),
    # capped so the payload stays light; slider data is per-hour risk.
    heat_points: list[tuple[float, float]] = []
    seen_cells = set()
    for route in routes:
        for cp in route["checkpoints"]:
            cell = (round(cp["lat"] / 0.05), round(cp["lng"] / 0.05))
            if cell not in seen_cells:
                seen_cells.add(cell)
                heat_points.append((cp["lat"], cp["lng"]))
    if len(heat_points) > MAX_HEATMAP_POINTS:
        stride = len(heat_points) / MAX_HEATMAP_POINTS
        heat_points = [heat_points[int(i * stride)] for i in range(MAX_HEATMAP_POINTS)]

    checkpoint_points = [
        (cp["lat"], cp["lng"]) for route in routes for cp in route["checkpoints"]
    ]
    longest = max(r["duration_seconds"] for r in routes)
    weather_end = departure + timedelta(
        seconds=max(longest, HEATMAP_HOURS * 3600) + 3600
    )
    try:
        weather = services.fetch_hourly_weather(
            checkpoint_points + heat_points, departure, weather_end
        )
    except requests.RequestException:
        return JsonResponse(
            {"error": "Weather service (Open-Meteo) is unreachable. Try again shortly."},
            status=502,
        )
    checkpoint_weather = weather[: len(checkpoint_points)]
    heat_weather = weather[len(checkpoint_points) :]

    # Score checkpoints and summarise each route.
    summaries = []
    cursor = 0
    for route in routes:
        scored = []
        for cp in route["checkpoints"]:
            wind, rain, snow = services.weather_at(checkpoint_weather[cursor], cp["eta"])
            cursor += 1
            risk = checkpoint_risk(wind, rain, snow, load_lb)
            scored.append(
                {
                    **cp,
                    "wind_mph": round(wind, 1),
                    "rain_in_hr": round(rain, 3),
                    "snow_in_hr": round(snow, 2),
                    "risk": risk,
                }
            )
        route["checkpoints"] = scored
        summaries.append(summarise(scored, route["duration_seconds"]))

    best = recommend(summaries)

    out_routes = []
    for i, (route, summary) in enumerate(zip(routes, summaries)):
        eta = departure + timedelta(seconds=route["duration_seconds"])
        out_routes.append(
            {
                "id": i,
                "label": f"Route {chr(65 + i)}",
                "source": route["source"],
                "recommended": i == best,
                "distance_miles": route["distance_miles"],
                "duration_hours": round(route["duration_seconds"] / 3600, 2),
                "eta": eta.isoformat(),
                "geometry": route["geometry"],
                "summary": {
                    "no_travel_miles": summary.no_travel_miles,
                    "severe_miles": summary.severe_miles,
                    "high_miles": summary.high_miles,
                    "average_risk": summary.average_risk,
                    "max_risk": max(
                        (cp["risk"] for cp in route["checkpoints"]), default=Risk.LOW
                    ).label,
                },
                "checkpoints": [
                    {
                        "lat": cp["lat"],
                        "lng": cp["lng"],
                        "distance_miles": cp["distance_miles"],
                        "eta": cp["eta"].isoformat(),
                        "wind_mph": cp["wind_mph"],
                        "rain_in_hr": cp["rain_in_hr"],
                        "snow_in_hr": cp["snow_in_hr"],
                        "risk": cp["risk"].label,
                        "risk_score": int(cp["risk"]),
                    }
                    for cp in route["checkpoints"]
                ],
            }
        )

    heatmap = []
    for (lat, lng), by_hour in zip(heat_points, heat_weather):
        hourly_risk = []
        for h in range(HEATMAP_HOURS + 1):
            wind, rain, snow = services.weather_at(
                by_hour, departure + timedelta(hours=h)
            )
            hourly_risk.append(int(checkpoint_risk(wind, rain, snow, load_lb)))
        heatmap.append({"lat": lat, "lng": lng, "hourly_risk": hourly_risk})

    return JsonResponse(
        {
            "origin": origin,
            "destination": destination,
            "departure": departure.isoformat(),
            "load_lb": load_lb,
            "spacing_miles": spacing,
            "routes": out_routes,
            "recommended_route_id": best,
            "heatmap": {
                "hours": HEATMAP_HOURS,
                "start": departure.isoformat(),
                "points": heatmap,
            },
        }
    )
