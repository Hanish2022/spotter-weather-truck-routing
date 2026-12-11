import { useEffect, useMemo, useRef, useState } from 'react';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import { RISK_COLORS, fmtDateTime, fmtDuration, fmtTime } from './api.js';

// leaflet.heat attaches itself to a global L, so expose it before a lazy import.
let heatPluginReady = null;
function loadHeatPlugin() {
  if (!heatPluginReady) {
    window.L = L;
    heatPluginReady = import('leaflet.heat');
  }
  return heatPluginReady;
}

// Stops follow the risk classes (backend intensity floor = class / 4): weather that
// is still Low reads as cool blue/green, so calm days don't look like Moderate.
const HEAT_GRADIENT = { 0.04: '#7dd3fc', 0.15: '#22c55e', 0.27: '#eab308', 0.5: '#f97316', 0.75: '#ef4444', 1: '#7c3aed' };
const HEAT_CSS = `linear-gradient(90deg, ${Object.entries(HEAT_GRADIENT).sort(([a], [b]) => a - b)
  .map(([stop, color]) => `${color} ${stop * 100}%`).join(', ')})`;
// Ground-sized blobs (km) so the ~15-20 mi corridor grid reads as one band at any zoom.
const HEAT_RADIUS_KM = 18;
// Corridor blobs overlap and leaflet.heat composites them; this weight was tuned
// (with minOpacity ~0) so the rendered heat value tracks the forecast intensity
// (measured: all-Low corridor, median 0.15, renders in the green/blue band).
const HEAT_WEIGHT = 0.6;
// Slider moves in quarter hours so the truck glides; heat frames are hourly.
const SLIDER_STEP = 0.25;
const PLAY_STEP_MS = 120; // ~2 forecast hours per second
const FOCUS_ZOOM = 10;

const FADED_STYLE = { color: '#98a2b3', weight: 4, opacity: 0.75, dashArray: null };
// White halo under the selected route's risk colours (reads cleanly on the light basemap).
const CASING_STYLE = { color: '#ffffff', weight: 11, opacity: 1, dashArray: null };

function popupHtml(cp) {
  return `<div class="cp-popup">
    <span class="pill risk-${cp.risk.toLowerCase().replace(/\s+/g, '-')}">${cp.risk} risk</span>
    <span>Mile ${cp.distance_miles} · ETA ${fmtTime(cp.eta)}</span>
    <span>Wind ${cp.wind_mph} mph</span>
    <span>Rain ${cp.rain_in_hr} in/hr · Snow ${cp.snow_in_hr} in/hr</span>
  </div>`;
}

const TRUCK_SVG = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2"
  stroke-linecap="round" stroke-linejoin="round"><path d="M2 6.5h11v9.5H2z"/><path d="M13 9.5h4.5l3.5 3.5v3H13z"/>
  <circle cx="6.5" cy="17.5" r="1.8" fill="currentColor"/><circle cx="17" cy="17.5" r="1.8" fill="currentColor"/></svg>`;

// Where the truck is at time t (ms) on a route, interpolated between checkpoint
// ETAs (each checkpoint's weather is sampled at exactly that ETA).
export function truckAt(route, t) {
  const cps = route.checkpoints;
  const times = cps.map((cp) => Date.parse(cp.eta));
  if (t <= times[0]) return { lat: cps[0].lat, lng: cps[0].lng, mile: 0, cp: cps[0], state: 'departing' };
  const last = cps.length - 1;
  if (t >= times[last]) return { lat: cps[last].lat, lng: cps[last].lng, mile: cps[last].distance_miles, cp: cps[last], state: 'arrived' };
  let i = 0;
  while (times[i + 1] <= t) i += 1;
  const f = (t - times[i]) / (times[i + 1] - times[i]);
  const lerp = (a, b) => a + f * (b - a);
  return {
    lat: lerp(cps[i].lat, cps[i + 1].lat),
    lng: lerp(cps[i].lng, cps[i + 1].lng),
    mile: lerp(cps[i].distance_miles, cps[i + 1].distance_miles),
    cp: f < 0.5 ? cps[i] : cps[i + 1],
    state: 'en route',
  };
}

function fmtOffset(h) {
  const whole = Math.floor(h);
  const m = Math.round((h - whole) * 60);
  return m ? `+${whole}h ${m}m` : `+${whole}h`;
}

// Place each route's label (in screen pixels, after the map is fitted) where it
// overlaps no label already placed and sits as far as possible from the other
// routes, so labels of corridors that share a road don't stack.
function labelPoint(map, route, routes, placed, width) {
  const px = (ll) => map.latLngToContainerPoint(ll);
  const others = routes.filter((r) => r !== route)
    .flatMap((r) => r.geometry.filter((_, i) => i % 5 === 0)).map(px);
  const n = route.geometry.length;
  let best = null;
  for (let f = 0.2; f <= 0.8; f += 0.04) {
    const ll = route.geometry[Math.floor(n * f)];
    const p = px(ll);
    const clear = placed.every((q) => Math.abs(p.x - q.x) > (width + q.width) / 2 + 6 || Math.abs(p.y - q.y) > 28);
    const gap = Math.min(150, ...others.map((o) => p.distanceTo(o)));
    const score = (clear ? 1000 : 0) + gap - 20 * Math.abs(f - 0.5); // slight pull to the middle
    if (!best || score > best.score) best = { ll, p, score };
  }
  placed.push({ x: best.p.x, y: best.p.y, width });
  return best.ll;
}

// Split the line at midpoints between checkpoints (each checkpoint covers half
// the gap to its neighbours) and colour every piece by that checkpoint's risk.
function riskSegments(route) {
  const { geometry, checkpoints: cps } = route;
  if (!cps.length || cps.some((cp) => cp.geometry_index == null)) {
    return [{ latlngs: geometry, color: '#2563eb' }];
  }
  const mid = (i) => Math.round((cps[i].geometry_index + cps[i + 1].geometry_index) / 2);
  return cps.map((cp, i) => ({
    latlngs: geometry.slice(i === 0 ? 0 : mid(i - 1), i === cps.length - 1 ? geometry.length : mid(i) + 1),
    color: RISK_COLORS[cp.risk],
  }));
}

export default function MapView({ plan, selectedId, hoverId, onSelectRoute, focus, loading }) {
  const containerRef = useRef(null);
  const mapRef = useRef(null);
  const planLayersRef = useRef(null); // { lines, dots, labels } keyed by route id
  const cpMarkersRef = useRef([]); // selected route's checkpoint markers, by index
  const heatRef = useRef(null);
  const truckRef = useRef(null);

  const [showHeat, setShowHeat] = useState(true);
  const [hour, setHour] = useState(0);
  const [playing, setPlaying] = useState(false);

  // One [lat, lng, intensity] array per forecast hour, built once per plan:
  // sliding is then a pure setLatLngs swap (no network, no recomputation).
  const heatFrames = useMemo(() => {
    if (!plan) return [];
    const points = plan.heatmap.points;
    return Array.from({ length: plan.heatmap.hours + 1 }, (_, h) =>
      points.map((p) => [p.lat, p.lng, HEAT_WEIGHT * (p.hourly_intensity?.[h] ?? p.hourly_risk[h] / 4)]),
    );
  }, [plan]);

  // Map instance (created once) + keep its size in sync with the layout.
  useEffect(() => {
    if (!mapRef.current) {
      const map = L.map(containerRef.current, { preferCanvas: true, zoomSnap: 0.5 })
        .setView([39.5, -98.35], 4);
      L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; OpenStreetMap contributors',
        maxZoom: 18,
        // OSM blocks tile requests without a Referer; Django's default policy (same-origin) strips it.
        referrerPolicy: 'strict-origin-when-cross-origin',
      }).addTo(map);
      // Fixed z-order: heat (overlayPane, 400) < routes < checkpoints < labels (markerPane).
      map.createPane('routes').style.zIndex = 420;
      map.createPane('checkpoints').style.zIndex = 430;
      map.routeRenderer = L.canvas({ pane: 'routes', tolerance: 6 });
      map.cpRenderer = L.canvas({ pane: 'checkpoints', tolerance: 4 });
      mapRef.current = map;
    }
    const resize = new ResizeObserver(() => mapRef.current.invalidateSize());
    resize.observe(containerRef.current);
    return () => resize.disconnect();
  }, []);

  // Per-plan layers: route lines, faint checkpoint dots, labels, endpoints.
  useEffect(() => {
    const map = mapRef.current;
    if (!plan) return undefined;
    const group = L.layerGroup().addTo(map);
    const layers = { lines: {}, dots: {}, labels: {} };

    // Fit first (labels are placed in pixels). No animation: canvas markers scale up grotesquely during a long zoom transition.
    map.fitBounds(L.latLngBounds(plan.routes.flatMap((r) => r.geometry)).pad(0.08), {
      animate: false, paddingBottomRight: [0, 60], // clear of the forecast bar
    });

    const placedLabels = [];
    plan.routes.forEach((route) => {
      layers.lines[route.id] = L.polyline(route.geometry, { ...FADED_STYLE, renderer: map.routeRenderer })
        .on('click', () => onSelectRoute(route.id))
        .addTo(group);

      layers.dots[route.id] = L.layerGroup(route.checkpoints.map((cp) => L.circleMarker([cp.lat, cp.lng], {
        renderer: map.cpRenderer, interactive: false, radius: 2.5,
        stroke: false, fillColor: RISK_COLORS[cp.risk], fillOpacity: 0.45,
      })));

      const text = `${route.label.replace(/^Route\s+/, '')}${route.recommended ? ' ★' : ''} · ` +
        `${fmtDuration(route.duration_hours)} · max ${route.summary.max_risk}`;
      const at = labelPoint(map, route, plan.routes, placedLabels, 7 * text.length + 20); // ~12px font
      layers.labels[route.id] = L.marker(at, {
        title: `Select ${route.label}`,
        icon: L.divIcon({ className: 'route-label', iconSize: null, html: `<span>${text}</span>` }),
      }).on('click', () => onSelectRoute(route.id)).addTo(group);
    });

    [[plan.origin, 'Origin'], [plan.destination, 'Destination']].forEach(([place, kind]) => {
      L.circleMarker([place.lat, place.lng], {
        renderer: map.cpRenderer, radius: 7, color: '#101828', weight: 3, fillColor: '#fff', fillOpacity: 1,
      }).bindTooltip(`${kind}: ${place.name}`).addTo(group);
    });

    planLayersRef.current = layers;
    return () => {
      Object.values(layers.dots).forEach((dots) => dots.remove());
      group.remove();
      planLayersRef.current = null;
    };
  }, [plan, onSelectRoute]);

  // Selection: restyle the existing lines; only the selected route's overlay is rebuilt.
  useEffect(() => {
    const map = mapRef.current;
    const layers = planLayersRef.current;
    if (!plan || !layers) return undefined;
    const selected = plan.routes.find((r) => r.id === selectedId) || plan.routes[0];

    plan.routes.forEach(({ id }) => {
      const isSelected = id === selected.id;
      // The selected route's base line becomes the dark casing under its risk segments.
      layers.lines[id].setStyle(isSelected ? CASING_STYLE : FADED_STYLE);
      if (isSelected) layers.lines[id].bringToFront();
      if (isSelected) layers.dots[id].remove(); else layers.dots[id].addTo(map);
      layers.labels[id].getElement()?.classList.toggle('selected', isSelected);
      layers.labels[id].setZIndexOffset(isSelected ? 1000 : 0);
    });

    const overlay = L.layerGroup().addTo(map);
    riskSegments(selected).forEach(({ latlngs, color }) => {
      L.polyline(latlngs, { renderer: map.routeRenderer, color, weight: 6, opacity: 1, interactive: false })
        .addTo(overlay);
    });
    cpMarkersRef.current = selected.checkpoints.map((cp) => L.circleMarker([cp.lat, cp.lng], {
      renderer: map.cpRenderer, radius: cp.risk_score >= 3 ? 7 : 5.5,
      color: '#fff', weight: 2, fillColor: RISK_COLORS[cp.risk], fillOpacity: 1,
    }).bindPopup(popupHtml(cp)).addTo(overlay));

    return () => overlay.remove();
  }, [plan, selectedId]);

  // Hovering a route card previews that route on the map.
  useEffect(() => {
    const layers = planLayersRef.current;
    if (!plan || !layers) return;
    plan.routes.forEach(({ id }) => {
      if (id === selectedId) return;
      layers.lines[id].setStyle(id === hoverId
        ? { color: '#475467', weight: 6, opacity: 1, dashArray: null }
        : FADED_STYLE);
      if (id === hoverId) layers.lines[id].bringToFront();
    });
  }, [plan, selectedId, hoverId]);

  // Checkpoint table row → fly to the checkpoint and open its popup.
  useEffect(() => {
    const marker = focus && cpMarkersRef.current[focus.index];
    if (!marker) return;
    const map = mapRef.current;
    containerRef.current.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    map.once('moveend', () => marker.openPopup());
    map.flyTo(marker.getLatLng(), Math.max(map.getZoom(), FOCUS_ZOOM), { duration: 0.6 });
  }, [focus]);

  // Heat layer: created once per plan; radius tracks zoom so the band stays continuous.
  useEffect(() => {
    const map = mapRef.current;
    if (!plan) return undefined;
    setHour(0);
    setPlaying(false);
    let cancelled = false;
    const fitRadius = () => {
      const metersPerPx = (156543 * Math.cos((map.getCenter().lat * Math.PI) / 180)) / 2 ** map.getZoom();
      // Upper cap: browsers clip very large canvas shadow blurs into hard-edged squares.
      const r = Math.min(60, Math.max(4, (HEAT_RADIUS_KM * 1000) / metersPerPx));
      heatRef.current?.setOptions({ radius: r, blur: 0.9 * r });
    };
    loadHeatPlugin().then(() => {
      if (cancelled) return;
      // maxZoom 0 turns off leaflet.heat's zoom-dependent intensity scaling.
      heatRef.current = L.heatLayer(heatFrames[0], { maxZoom: 0, minOpacity: 0.02, gradient: HEAT_GRADIENT });
      fitRadius();
      if (showHeat) heatRef.current.addTo(map);
    });
    map.on('zoomend', fitRadius);
    return () => {
      cancelled = true;
      map.off('zoomend', fitRadius);
      heatRef.current?.remove();
      heatRef.current = null;
    };
    // showHeat is applied by the effect below; toggling must not rebuild the layer.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [plan, heatFrames]);

  useEffect(() => {
    const heat = heatRef.current;
    if (!heat) return;
    if (showHeat) heat.addTo(mapRef.current); else heat.remove();
  }, [showHeat]);

  const frame = Math.floor(hour);
  useEffect(() => {
    heatRef.current?.setLatLngs(heatFrames[frame] || []);
  }, [frame, heatFrames]);

  // The selected route's truck, positioned at departure + slider hour.
  const selected = plan && (plan.routes.find((r) => r.id === selectedId) || plan.routes[0]);
  const truck = selected && truckAt(selected, Date.parse(plan.heatmap.start) + hour * 3600e3);
  useEffect(() => {
    const map = mapRef.current;
    if (!truck) return undefined;
    if (!truckRef.current) {
      truckRef.current = L.marker([truck.lat, truck.lng], {
        icon: L.divIcon({ className: 'truck-pin', iconSize: [34, 34], html: TRUCK_SVG }),
        zIndexOffset: 2000, keyboard: false, interactive: false,
      }).addTo(map);
    } else {
      truckRef.current.setLatLng([truck.lat, truck.lng]);
    }
    return undefined;
  }, [plan, truck?.lat, truck?.lng]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => () => { truckRef.current?.remove(); truckRef.current = null; }, [plan]);

  // Playback: steady tick that loops back to +0h.
  useEffect(() => {
    if (!playing) return undefined;
    const timer = setInterval(() => setHour((h) => (h + SLIDER_STEP > heatFrames.length - 1 ? 0 : h + SLIDER_STEP)), PLAY_STEP_MS);
    return () => clearInterval(timer);
  }, [playing, heatFrames.length]);

  const hours = plan?.heatmap.hours ?? 48;
  const heatTime = plan && fmtDateTime(new Date(Date.parse(plan.heatmap.start) + hour * 3600e3));
  const heatDisabled = !plan;
  const arrivePct = selected ? Math.min(100, (selected.duration_hours / hours) * 100) : null;

  return (
    <div className="map-wrap">
      <div className="map-frame">
        <div ref={containerRef} className="map" aria-label="Route map" />
        {plan && (
          <div className="map-overlay heat-key" aria-live="polite">
            <div className="heat-key-time"><b>{fmtOffset(hour)}</b> {heatTime}</div>
            {truck && (
              <div className="truck-status">
                <span className="truck-dot" aria-hidden="true" dangerouslySetInnerHTML={{ __html: TRUCK_SVG }} />
                <div>
                  <strong>{selected.label} · {truck.state === 'en route' ? `mile ${Math.round(truck.mile)}` : truck.state}</strong>
                  <span>
                    Near mile {truck.cp.distance_miles}: wind {truck.cp.wind_mph} mph · rain {truck.cp.rain_in_hr} in/h
                    {' · '}<em className={`risk-text risk-${truck.cp.risk.toLowerCase().replace(/\s+/g, '-')}`}>{truck.cp.risk}</em>
                  </span>
                </div>
              </div>
            )}
            {showHeat && (
              <>
                <div className="heat-key-bar" style={{ background: HEAT_CSS }} />
                <div className="heat-key-labels"><span>Calm</span><span>Weather severity</span><span>Severe</span></div>
              </>
            )}
          </div>
        )}
        {loading && (
          <div className="map-loading" role="status">
            <span><div className="spinner" /> Routing options &amp; sampling weather…</span>
          </div>
        )}

      <div className="map-overlay heatbar">
        <label className="heat-toggle">
          <input
            type="checkbox" checked={showHeat}
            onChange={(e) => { setShowHeat(e.target.checked); setPlaying(false); }}
          />
          Weather heatmap
        </label>
        <button
          type="button" className="play" disabled={heatDisabled}
          aria-pressed={playing} onClick={() => setPlaying((p) => !p)}
        >
          <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor" aria-hidden="true">
            {playing ? <path d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z" /> : <path d="M8 5.5v13l11-6.5z" />}
          </svg>
          {playing ? 'Pause' : 'Play trip'}
        </button>
        <div className="slider-wrap">
          <input
            type="range" min="0" max={hours} step={SLIDER_STEP} value={hour}
            disabled={heatDisabled}
            onChange={(e) => { setPlaying(false); setHour(Number(e.target.value)); }}
            aria-label="Forecast time after departure"
            aria-valuetext={heatTime ? `${fmtOffset(hour)}, ${heatTime}` : undefined}
          />
          {arrivePct != null && (
            <span className="arrive-mark" style={{ left: `${arrivePct}%` }} title={`${selected.label} arrives ${fmtOffset(selected.duration_hours)}`}>
              Arrive
            </span>
          )}
        </div>
        <span className="heat-time">{fmtOffset(hour)} / {hours}h</span>
      </div>
      </div>
    </div>
  );
}
