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
from .risk import Risk, checkpoint_risk, intensity, recommend, summarise

ALLOWED_SPACING = (10, 25, 50)
HEATMAP_HOURS = 48
MAX_HEATMAP_POINTS = 300
MAX_LOAD_LB = 120_000


def health(_request):
    return JsonResponse({"status": "ok"})


def _parse_departure(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_place(payload: dict, field: str) -> dict:
    coords = payload.get(f"{field}_coords")
    if isinstance(coords, dict) and "lat" in coords and "lng" in coords:
        lat, lng = float(coords["lat"]), float(coords["lng"])
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValueError(f"'{field}_coords' is out of range.")
        return {"name": str(payload.get(field) or f"{lat}, {lng}")[:200], "lat": lat, "lng": lng}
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
        client_weather = payload.get("weather")
        if client_weather is not None and (
            not isinstance(client_weather, list) or len(client_weather) > 2000
        ):
            raise ValueError("weather must be a list of at most 2000 locations.")
        if spacing not in ALLOWED_SPACING:
            raise ValueError("spacing_miles must be one of 10, 25, 50.")
        if not 0 <= load_lb <= MAX_LOAD_LB:
            raise ValueError(f"load_lb must be between 0 and {MAX_LOAD_LB:,}.")
        if services._haversine_miles(
            (origin["lat"], origin["lng"]), (destination["lat"], destination["lng"])
        ) < 0.5:
            raise ValueError("Origin and destination resolve to the same location.")
        now = datetime.now(timezone.utc)
        if departure > now + timedelta(days=15):
            raise ValueError(
                "Departure is beyond the 16-day weather forecast window; "
                "pick a date within the next two weeks."
            )
    except services.GeocodeUnavailable:
        # 202: the browser geocodes these on its own IP and re-posts *_coords.
        fields = [f for f in ("origin", "destination") if not payload.get(f"{f}_coords")]
        return JsonResponse({"need_geocode": {"fields": fields}}, status=202)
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
    geometries = [services._geometry_latlng(raw) for raw in raw_routes]
    for raw, geometry in zip(raw_routes, geometries):
        total_miles = raw["distance"] * services.MILES_PER_METER
        checkpoints = services.sample_checkpoints(
            geometry, spacing, departure, raw["duration"], total_miles,
            services.vertex_seconds(raw),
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

    # Heatmap grid: a corridor around all routes (on-route plus lateral
    # offsets), capped so the payload stays light; slider data is per-hour.
    heat_points = services.corridor_points(geometries, cap=MAX_HEATMAP_POINTS)

    checkpoint_points = [
        (cp["lat"], cp["lng"]) for route in routes for cp in route["checkpoints"]
    ]
    longest = max(r["duration_seconds"] for r in routes)
    weather_end = departure + timedelta(
        seconds=max(longest, HEATMAP_HOURS * 3600) + 3600
    )
    try:
        weather = services.fetch_hourly_weather(
            checkpoint_points + heat_points, departure, weather_end,
            client_weather=client_weather,
        )
    except services.WeatherNeeded as need:
        # 202 (not an error, keeps the console clean): the browser fetches these cells from Open-Meteo on its own
        # IP/quota and re-posts the plan with them (see frontend api.js).
        return JsonResponse(
            {"need_weather": {"cells": need.cells, "params": need.params}}, status=202
        )
    except requests.RequestException as exc:
        rate_limited = getattr(exc.response, "status_code", None) == 429
        return JsonResponse(
            {"error": "Weather service rate limit reached; please retry in about a minute."
             if rate_limited else
             "Weather service (Open-Meteo) is unreachable. Try again shortly."},
            status=503 if rate_limited else 502,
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
    warnings = []
    if summaries[best].no_travel_miles > 0:
        warnings.append(
            "Recommended route still crosses No-Travel conditions — consider delaying departure."
        )
    if len(routes) < 3:
        warnings.append(f"Only {len(routes)} distinct route(s) found for this trip.")

    out_routes = []
    for i, (route, summary) in enumerate(zip(routes, summaries)):
        eta = departure + timedelta(seconds=route["duration_seconds"])
        geometry = route["geometry"]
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
                    "low_miles": summary.low_miles,
                    "moderate_miles": summary.moderate_miles,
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
                        "segment_miles": cp["segment_miles"],
                        "geometry_index": min(
                            range(len(geometry)),
                            key=lambda j: (geometry[j][0] - cp["lat"]) ** 2
                            + (geometry[j][1] - cp["lng"]) ** 2,
                        ),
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
        hourly_risk, hourly_intensity = [], []
        for h in range(HEATMAP_HOURS + 1):
            wind, rain, snow = services.weather_at(
                by_hour, departure + timedelta(hours=h)
            )
            risk = checkpoint_risk(wind, rain, snow, load_lb)
            hourly_risk.append(int(risk))
            hourly_intensity.append(intensity(wind, rain, snow, risk))
        heatmap.append(
            {
                "lat": lat,
                "lng": lng,
                "hourly_risk": hourly_risk,
                "hourly_intensity": hourly_intensity,
            }
        )

    return JsonResponse(
        {
            "origin": origin,
            "destination": destination,
            "departure": departure.isoformat(),
            "load_lb": load_lb,
            "spacing_miles": spacing,
            "routes": out_routes,
            "recommended_route_id": best,
            "warnings": warnings,
            "heatmap": {
                "hours": HEATMAP_HOURS,
                "start": departure.isoformat(),
                "points": heatmap,
            },
        }
    )
