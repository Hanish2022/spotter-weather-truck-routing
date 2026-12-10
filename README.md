# Weather-Aware Truck Routing

A React + Django web app that helps a truck driver choose the safest route
based on weather, load weight, and travel time. Enter an origin, destination,
departure time, and load; the app generates three route options, samples the
forecast weather at checkpoints along each route **at the truck's estimated
arrival time there**, scores every checkpoint with the spec's risk thresholds
and load rules, recommends a route, and renders everything on a map with a
0–48 hour weather heatmap slider.

Built for the Spotter Labs Full Stack Developer assessment. No API keys
anywhere — every upstream is free.

![Stack](https://img.shields.io/badge/React-Vite-61dafb) ![Stack](https://img.shields.io/badge/Django-5.1-092e20) ![Stack](https://img.shields.io/badge/Leaflet-OSM-199900)

## How it works

```
Browser (React + Leaflet)
  │  POST /api/plan {origin, destination, departure, load_lb, spacing_miles}
  ▼
Django ──► Nominatim   geocode origin / destination
       ──► OSRM        3 route options (alternatives + waypoint variants)
       ──► Open-Meteo  hourly wind / rain / snow, batched multi-location
  │
  ▼  one JSON payload: routes, scored checkpoints, recommendation,
     and a 49-frame (0–48h) heatmap grid
Browser renders map + cards; the heatmap slider swaps pre-fetched frames
client-side — zero network while sliding.
```

### Route generation

OSRM's public server with `alternatives=true` usually returns only 1–2
routes. When it returns fewer than three, the backend synthesises additional
variants by routing via waypoints offset perpendicular from the corridor
midpoint (growing offsets, both sides), keeping only variants whose distance
differs by ≥2% from routes already found — so the third option is a genuinely
different road, not a one-street detour. Each route is labelled with its
source ("OSRM alternative" vs "via waypoint variant") so the UI never
overstates where a route came from.

### Checkpoints & ETAs

The route polyline is walked by cumulative haversine distance, placing a
checkpoint every 10 / 25 / 50 miles (user's choice, default 25). ETA at a
checkpoint assumes constant average speed (OSRM duration ÷ distance), which
the spec allows; segment-level durations would add payload for marginal gain
on a weather decision. Weather is read for the forecast hour containing the
ETA — so a checkpoint 6 hours down the road is judged on the weather 6 hours
from departure, not the weather now.

### Risk model (exactly per spec)

| Condition | Low | Moderate | High | Severe | No Travel |
|---|---|---|---|---|---|
| Wind (mph) | <25 | 25–34 | 35–44 | 45–54 | ≥55 |
| Rain (in/hr) | <0.10 | 0.10–0.25 | 0.25–0.50 | 0.50–1.00 | >1.00 |
| Snow (in/hr) | <0.5 | 0.5–1.0 | 1.0–2.0 | 2.0–3.0 | >3.0 |

Checkpoint risk = worst of the three, then load rules: ≥55 mph wind is
No Travel for any load; 45–54 mph with load >30,000 lb is No Travel;
35–44 mph with load >40,000 lb is Severe.

Unit conversions happen at the API boundary: Open-Meteo returns wind in km/h,
precipitation in mm (preceding hour) and snowfall in cm (preceding hour);
all are converted to mph and in/hr before classification.

### Recommendation

Per spec, in order: **fewest Severe miles → fewest High miles → lowest
average (distance-weighted) risk → shortest travel time.** One deliberate
extension, documented in `api/risk.py`: No-Travel miles rank *before* Severe
miles — a mile the rules say not to drive at all must never be traded against
merely severe miles. "Miles by risk" weights each checkpoint by the road
segment it represents, so spacing choices don't distort the comparison.

### Heatmap

The backend returns risk scores for a deduped grid of corridor points for
every hour 0–48 after departure (load rules applied). The frontend
pre-computes 49 `[lat, lng, intensity]` frames once, so sliding or playing
the forecast is a pure client-side layer swap — no requests, no jank.

### Performance notes

- One round trip per plan; weather fetched in batched multi-location calls
  (40 points/request), geocoding LRU-cached.
- Route geometry is stride-simplified to ≤900 points for the map payload
  (full geometry stays server-side for checkpoint placement).
- Typical plan payload ≈ 70 KB; typical latency is dominated by upstreams
  (OSRM + Open-Meteo), ~3–8 s for a 300-mile corridor at 25-mile spacing.

## Project layout

```
backend/
  config/          env-driven settings, urls (API + SPA fallback), wsgi
  api/
    risk.py        pure risk/load/recommendation logic (unit-tested)
    services.py    OSRM / Nominatim / Open-Meteo clients, checkpoint sampling
    views.py       POST /api/plan, GET /api/health
    cors.py        minimal CORS for split deploys
    tests.py       12 tests: thresholds, load rules, ranking, summaries
  requirements.txt, Procfile
frontend/
  src/App.jsx      form, route cards, checkpoint table, heatmap controls
  src/MapView.jsx  Leaflet map, risk markers + popups, heat layer
  src/api.js       API client, risk colours, formatters
render.yaml        one-service Render blueprint
```

## Run locally

Backend (terminal 1):

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py runserver          # http://localhost:8000
python manage.py test               # risk-logic unit tests
```

Frontend (terminal 2):

```bash
cd frontend
npm install
npm run dev                         # http://localhost:5173 (proxies /api)
```

The app auto-plans Chicago → St. Louis on load so the map is never empty.
Presets cover a few corridors; any US city pair works.

## Deploy

**Option A — single service (simplest, recommended for the hosted link).**
`render.yaml` is included: on Render, "New → Blueprint", point at this repo.
The build compiles the React app and Django serves it (WhiteNoise) alongside
the API on one URL. Railway works the same way with the `backend/Procfile`
plus a frontend build step.

**Option B — split.** Frontend to Vercel/Netlify (`frontend/`, build
`npm run build`, output `dist`, env `VITE_API_URL=https://<backend>`), backend
to Render/Railway (`backend/`, gunicorn via Procfile, env `DJANGO_DEBUG=0`,
`DJANGO_SECRET_KEY=…`, `CORS_ALLOWED_ORIGINS=https://<frontend>`).

Environment variables: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG`,
`DJANGO_ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, and optionally
`OSRM_BASE_URL` / `NOMINATIM_BASE_URL` / `OPEN_METEO_BASE_URL` to self-host
upstreams. Frontend: `VITE_API_URL` (empty = same origin).

## Trade-offs & limitations

- **OSRM alternatives are thin** on many corridors; waypoint variants fill
  the gap but can occasionally produce a route no dispatcher would pick.
  They're labelled as variants in the UI.
- **Constant-speed ETAs** ignore traffic, rest stops, and terrain. Fine for
  hourly weather granularity.
- **Surface wind only** (Open-Meteo `wind_speed_10m`); gusts would sharpen
  the load rules but aren't in the spec.
- **Forecast window**: departures beyond ~15 days are rejected with a clear
  message (Open-Meteo's 16-day horizon).
- Public OSRM/Nominatim are rate-limited fair-use services; a production
  version would self-host OSRM and cache weather grids. The base URLs are
  env-configurable for exactly that.

## Demo script (for the Loom, ~6 minutes)

1. **0:00** — The problem: safest route ≠ fastest route when weather and a
   heavy load interact. The app plans Chicago → St. Louis on load.
2. **0:45** — Route cards: distance, time, ETA, miles-by-risk bar, max-risk
   badge, and *why* the recommended route won (spec order, in plain words).
3. **1:45** — Click another route; checkpoint markers recolour by risk.
   Open a marker popup: mile, ETA, wind/rain/snow at arrival hour.
4. **2:45** — Change the load to 45,000 lb and re-plan: explain the load
   rules (45–54 mph + >30k lb = No Travel; 35–44 mph + >40k lb = Severe).
5. **3:45** — Heatmap slider: drag 0→48h, then Play. Point out it's
   pre-fetched — no network while sliding (show the Network tab staying idle).
6. **4:45** — Switch spacing to 10 mi for a denser checkpoint table; try a
   preset (Denver → Kansas City) to show a longer corridor.
7. **5:30** — Code tour: `risk.py` (pure, tested), `services.py` (batching,
   unit conversion, waypoint variants), one-payload API design. Close with
   trade-offs above.
