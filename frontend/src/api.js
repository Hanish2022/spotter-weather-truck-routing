const API_BASE = import.meta.env.VITE_API_URL || '';

async function postPlan(payload) {
  const res = await fetch(`${API_BASE}/api/plan`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  return { res, data: await res.json().catch(() => ({})) };
}

// Open-Meteo's free quota is per IP and hosted free tiers share IPs, so when
// the server is rate-limited (202 need_weather) the browser fetches the same
// forecast on its own quota and the server scores it as usual.
async function fetchWeatherInBrowser({ cells, params }) {
  const batches = [];
  for (let i = 0; i < cells.length; i += 40) batches.push(cells.slice(i, i + 40));
  const results = await Promise.all(batches.map(async (batch) => {
    const query = new URLSearchParams({
      ...params,
      latitude: batch.map((c) => c[0]).join(','),
      longitude: batch.map((c) => c[1]).join(','),
    });
    const res = await fetch(`https://api.open-meteo.com/v1/forecast?${query}`);
    if (!res.ok) throw new Error('Weather service (Open-Meteo) is busy right now — please retry in a minute.');
    const body = await res.json();
    const locations = Array.isArray(body) ? body : [body];
    return batch.map(([lat, lng], i) => ({ lat, lng, hourly: locations[i].hourly }));
  }));
  return results.flat();
}

// Same idea for geocoding: Nominatim blocks busy shared hosting IPs.
async function geocodeInBrowser(place) {
  const query = new URLSearchParams({ q: place, format: 'jsonv2', limit: '1' });
  const res = await fetch(`https://nominatim.openstreetmap.org/search?${query}`);
  const results = res.ok ? await res.json() : [];
  if (!results.length) throw new Error(`Could not find a location for '${place}'.`);
  return { name: results[0].display_name, coords: { lat: Number(results[0].lat), lng: Number(results[0].lon) } };
}

export async function fetchPlan(payload) {
  let body = payload;
  let { res, data } = await postPlan(body);
  // Each fallback runs at most once: geocoding first, then weather.
  if (res.status === 202 && data.need_geocode) {
    body = { ...body };
    for (const field of data.need_geocode.fields) {
      const { name, coords } = await geocodeInBrowser(body[field]);
      body[field] = name;
      body[`${field}_coords`] = coords;
    }
    ({ res, data } = await postPlan(body));
  }
  if (res.status === 202 && data.need_weather) {
    const weather = await fetchWeatherInBrowser(data.need_weather);
    ({ res, data } = await postPlan({ ...body, weather }));
  }
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status}). Is the backend running?`);
  }
  return data;
}

export const RISK_COLORS = {
  Low: '#16a34a',
  Moderate: '#ca8a04',
  High: '#ea580c',
  Severe: '#dc2626',
  'No Travel': '#7c3aed',
};

export function fmtDuration(hours) {
  const h = Math.floor(hours);
  const m = Math.round((hours - h) * 60);
  return m ? `${h}h ${m}m` : `${h}h`;
}

export function fmtDateTime(iso) {
  return new Date(iso).toLocaleString(undefined, {
    weekday: 'short', month: 'short', day: 'numeric',
    hour: 'numeric', minute: '2-digit',
  });
}

export function fmtTime(iso) {
  return new Date(iso).toLocaleString(undefined, {
    weekday: 'short', hour: 'numeric', minute: '2-digit',
  });
}
