import { useEffect, useMemo, useRef } from 'react';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import { RISK_COLORS, ROUTE_COLORS, fmtTime } from './api.js';

// leaflet.heat attaches to the global L; expose it, then load lazily.
// If the plugin ever fails, we fall back to soft risk circles.
let heatPluginReady = null;
function loadHeatPlugin() {
  if (!heatPluginReady) {
    window.L = L;
    heatPluginReady = import('leaflet.heat').then(() => true).catch(() => false);
  }
  return heatPluginReady;
}

export default function MapView({ plan, selectedId, onSelectRoute, showHeat, heatHour }) {
  const mapRef = useRef(null);
  const layersRef = useRef({ routes: null, checkpoints: null, heat: null, heatFallback: null });

  // Pre-compute one [lat, lng, intensity] array per forecast hour so sliding
  // is a pure client-side layer swap — zero network, zero recomputation.
  const heatFrames = useMemo(() => {
    if (!plan) return [];
    const points = plan.heatmap.points;
    return Array.from({ length: plan.heatmap.hours + 1 }, (_, h) =>
      points.map((p) => [p.lat, p.lng, 0.18 + (p.hourly_risk[h] / 4) * 0.82]),
    );
  }, [plan]);

  useEffect(() => {
    if (!mapRef.current) {
      const map = L.map('map', { scrollWheelZoom: true }).setView([39.5, -98.35], 4);
      L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; OpenStreetMap contributors',
        maxZoom: 18,
      }).addTo(map);
      mapRef.current = map;
    }
  }, []);

  // Routes + checkpoints whenever the plan or selection changes.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !plan) return;
    const layers = layersRef.current;
    if (layers.routes) layers.routes.remove();
    if (layers.checkpoints) layers.checkpoints.remove();

    const routeGroup = L.layerGroup();
    plan.routes.forEach((route) => {
      const selected = route.id === selectedId;
      const line = L.polyline(route.geometry, {
        color: route.recommended ? '#16a34a' : ROUTE_COLORS[route.id % ROUTE_COLORS.length],
        weight: selected ? 6 : 3,
        opacity: selected ? 0.95 : 0.45,
      });
      line.on('click', () => onSelectRoute(route.id));
      line.bindTooltip(
        `${route.label}${route.recommended ? ' · Recommended' : ''} — ` +
        `${route.distance_miles} mi`,
      );
      line.addTo(routeGroup);
    });
    routeGroup.addTo(map);
    layers.routes = routeGroup;

    const selected = plan.routes.find((r) => r.id === selectedId) || plan.routes[0];
    const cpGroup = L.layerGroup();
    selected.checkpoints.forEach((cp) => {
      L.circleMarker([cp.lat, cp.lng], {
        radius: cp.risk_score >= 3 ? 8 : 6,
        color: '#fff',
        weight: 1.5,
        fillColor: RISK_COLORS[cp.risk],
        fillOpacity: 0.95,
      })
        .bindPopup(
          `<div class="cp-popup">
             <strong style="color:${RISK_COLORS[cp.risk]}">${cp.risk} risk</strong>
             <span>Mile ${cp.distance_miles} · ETA ${fmtTime(cp.eta)}</span>
             <span>Wind ${cp.wind_mph} mph</span>
             <span>Rain ${cp.rain_in_hr} in/hr · Snow ${cp.snow_in_hr} in/hr</span>
           </div>`,
        )
        .addTo(cpGroup);
    });
    // Origin / destination pins.
    [[plan.origin, 'Origin'], [plan.destination, 'Destination']].forEach(([place, kind]) => {
      L.circleMarker([place.lat, place.lng], {
        radius: 7, color: '#111827', weight: 2, fillColor: '#fff', fillOpacity: 1,
      }).bindTooltip(`${kind}: ${place.name}`).addTo(cpGroup);
    });
    cpGroup.addTo(map);
    layers.checkpoints = cpGroup;
  }, [plan, selectedId, onSelectRoute]);

  // Fit the corridor when a new plan arrives.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !plan) return;
    const bounds = L.latLngBounds(
      plan.routes.flatMap((r) => r.geometry.filter((_, i) => i % 10 === 0)),
    );
    map.fitBounds(bounds.pad(0.08));
  }, [plan]);

  // Heatmap: create once per plan, then only swap the frame on slide.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !plan) return;
    let cancelled = false;
    loadHeatPlugin().then((ok) => {
      if (cancelled) return;
      const layers = layersRef.current;
      if (layers.heat) { layers.heat.remove(); layers.heat = null; }
      if (layers.heatFallback) { layers.heatFallback.remove(); layers.heatFallback = null; }
      if (ok && L.heatLayer) {
        layers.heat = L.heatLayer(heatFrames[0] || [], {
          radius: 34,
          blur: 24,
          maxZoom: 10,
          minOpacity: 0.35,
          gradient: { 0.2: '#22c55e', 0.45: '#eab308', 0.65: '#f97316', 0.85: '#ef4444', 1.0: '#7c3aed' },
        });
        if (showHeat) layers.heat.addTo(map);
      }
    });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [plan, heatFrames]);

  useEffect(() => {
    const map = mapRef.current;
    const layers = layersRef.current;
    if (!map || !plan) return;
    if (layers.heat) {
      if (showHeat && !map.hasLayer(layers.heat)) layers.heat.addTo(map);
      if (!showHeat && map.hasLayer(layers.heat)) layers.heat.remove();
      if (showHeat) layers.heat.setLatLngs(heatFrames[heatHour] || []);
    } else if (showHeat) {
      // Fallback soft circles if the heat plugin is unavailable.
      if (layers.heatFallback) layers.heatFallback.remove();
      const group = L.layerGroup();
      const labels = Object.keys(RISK_COLORS);
      plan.heatmap.points.forEach((p) => {
        L.circle([p.lat, p.lng], {
          radius: 22000, stroke: false,
          fillColor: RISK_COLORS[labels[p.hourly_risk[heatHour]]],
          fillOpacity: 0.28,
        }).addTo(group);
      });
      group.addTo(map);
      layers.heatFallback = group;
    } else if (layers.heatFallback) {
      layers.heatFallback.remove();
      layers.heatFallback = null;
    }
  }, [plan, showHeat, heatHour, heatFrames]);

  return <div id="map" className="map" />;
}
