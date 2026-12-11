import { useCallback, useEffect, useRef, useState } from 'react';
import MapView from './MapView.jsx';
import { fetchPlan, RISK_COLORS, fmtDuration, fmtTime } from './api.js';

const PRESETS = [
  { label: 'Chicago → St. Louis', origin: 'Chicago, IL', destination: 'St. Louis, MO' },
  { label: 'Denver → Kansas City', origin: 'Denver, CO', destination: 'Kansas City, MO' },
  { label: 'Minneapolis → Chicago', origin: 'Minneapolis, MN', destination: 'Chicago, IL' },
  { label: 'Seattle → Portland', origin: 'Seattle, WA', destination: 'Portland, OR' },
];

// Recommendation order (backend ranks No-Travel miles ahead of the spec's list).
const CRITERIA = [
  { name: 'no-travel mi', get: (r) => r.summary.no_travel_miles, show: String },
  { name: 'severe mi', get: (r) => r.summary.severe_miles, show: String },
  { name: 'high mi', get: (r) => r.summary.high_miles, show: String },
  { name: 'avg risk', get: (r) => r.summary.average_risk, show: (v) => v.toFixed(2) },
  { name: 'drive time', get: (r) => r.duration_hours, show: fmtDuration },
];

function defaultDeparture() {
  const d = new Date(Date.now() + 24 * 3600 * 1000);
  d.setHours(8, 0, 0, 0);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

// Walk the criteria in order, comparing the winner with the routes still tied
// with it, e.g. "0 severe mi vs 25 on Route B; +1h 10m vs fastest".
function whyRecommended(plan) {
  const best = plan.routes.find((r) => r.recommended) || plan.routes[0];
  let rivals = plan.routes.filter((r) => r !== best);
  if (!rivals.length) return `${best.label} is the only route found for this trip.`;

  const tied = [];
  const wins = [];
  for (const c of CRITERIA) {
    if (!rivals.length) break;
    const v = c.get(best);
    const beaten = rivals.filter((r) => c.get(r) > v);
    if (beaten.length) {
      wins.push(`${c.show(v)} ${c.name} vs ${beaten.map((r) => `${c.show(c.get(r))} on ${r.label}`).join(', ')}`);
    } else {
      tied.push(`${c.show(v)} ${c.name}`);
    }
    rivals = rivals.filter((r) => c.get(r) === v);
  }

  const parts = [];
  if (tied.length) parts.push(`ties at ${tied.join(', ')}`);
  parts.push(...wins);
  const fastest = plan.routes.reduce((a, r) => (r.duration_hours < a.duration_hours ? r : a));
  const extra = best.duration_hours - fastest.duration_hours;
  if (extra > 0.01) parts.push(`+${fmtDuration(extra)} vs fastest (${fastest.label})`);
  return `${best.label}: ${parts.join('; ')}.`;
}

// Miles per risk band; older payloads lack low/moderate, so lump the remainder.
function riskBands(route) {
  const s = route.summary;
  const lower = s.low_miles == null
    ? [['Low–Moderate', RISK_COLORS.Low,
      Math.max(0, route.distance_miles - s.high_miles - s.severe_miles - s.no_travel_miles)]]
    : [['Low', RISK_COLORS.Low, s.low_miles], ['Moderate', RISK_COLORS.Moderate, s.moderate_miles]];
  return [
    ...lower,
    ['High', RISK_COLORS.High, s.high_miles],
    ['Severe', RISK_COLORS.Severe, s.severe_miles],
    ['No Travel', RISK_COLORS['No Travel'], s.no_travel_miles],
  ];
}

// Tinted pill classes (styles.css) keyed by risk class, e.g. "No Travel" -> "risk-no-travel".
const riskPill = (risk) => `pill risk-${String(risk).toLowerCase().replace(/\s+/g, '-')}`;

function Recommendation({ plan }) {
  const best = plan.routes.find((r) => r.recommended) || plan.routes[0];
  return (
    <div className="hero">
      <div className="hero-kicker">Recommended route</div>
      <div className="hero-title">
        {best.label}
        <span className={riskPill(best.summary.max_risk)}>max {best.summary.max_risk}</span>
      </div>
      <div className="hero-stats">
        <div><b>{fmtDuration(best.duration_hours)}</b><span>drive</span></div>
        <div><b>{Math.round(best.distance_miles)} mi</b><span>distance</span></div>
        <div><b>{fmtTime(best.eta)}</b><span>arrive</span></div>
      </div>
      <p className="hero-why">{whyRecommended(plan)}</p>
    </div>
  );
}

function RouteCard({ route, selected, onSelect }) {
  const bands = riskBands(route);
  const total = bands.reduce((sum, [, , mi]) => sum + mi, 0) || 1;
  const nonZero = bands.filter(([, , mi]) => mi > 0);
  const breakdown = nonZero.map(([name, , mi]) => `${Math.round(mi)} ${name.toLowerCase()}`).join(' · ');
  return (
    <button
      type="button" aria-pressed={selected}
      className={`card ${selected ? 'selected' : ''}`}
      onClick={() => onSelect(route.id)}
    >
      <div className="card-head">
        <strong>{route.label}</strong>
        {route.recommended && <span className="badge">★ Recommended</span>}
        <span className={`${riskPill(route.summary.max_risk)} max-risk`}>
          max {route.summary.max_risk}
        </span>
      </div>
      <div className="card-stats">
        <span>{route.distance_miles} mi</span>
        <span>{fmtDuration(route.duration_hours)}</span>
        <span>ETA {fmtTime(route.eta)}</span>
      </div>
      <div className="risk-bar" role="img" aria-label={`Miles by risk: ${breakdown}`}>
        {nonZero.map(([name, color, mi]) => (
          <i key={name} title={`${name}: ${mi} mi`} style={{ width: `${(mi / total) * 100}%`, background: color }} />
        ))}
      </div>
      <div className="card-sub">{breakdown} mi · avg risk {route.summary.average_risk.toFixed(2)}</div>
      <div className="card-sub muted">{route.source} · {route.checkpoints.length} checkpoints</div>
    </button>
  );
}

function CheckpointTable({ route, activeIndex, onFocus }) {
  return (
    <div className="table-wrap">
      <h2>{route.label} checkpoints <span className="muted">· click a row to show it on the map</span></h2>
      <div className="table-scroll">
        <table>
          <thead>
            <tr><th>Mile</th><th>ETA</th><th>Wind mph</th><th>Rain in/h</th><th>Snow in/h</th><th>Risk</th></tr>
          </thead>
          <tbody>
            {route.checkpoints.map((cp, i) => (
              <tr key={i} className={i === activeIndex ? 'active' : ''} onClick={() => onFocus(i)}>
                <td><button type="button" className="row-link" aria-label={`Show mile ${cp.distance_miles} on map`}>{cp.distance_miles}</button></td>
                <td>{fmtTime(cp.eta)}</td>
                <td>{cp.wind_mph}</td>
                <td>{cp.rain_in_hr}</td>
                <td>{cp.snow_in_hr}</td>
                <td><span className={riskPill(cp.risk)}>{cp.risk}</span></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function App() {
  const [origin, setOrigin] = useState('Chicago, IL');
  const [destination, setDestination] = useState('St. Louis, MO');
  const [departure, setDeparture] = useState(defaultDeparture);
  const [load, setLoad] = useState(35000);
  const [spacing, setSpacing] = useState(25);
  const [plan, setPlan] = useState(null);
  const [selectedId, setSelectedId] = useState(0);
  const [focus, setFocus] = useState(null); // { index } of a checkpoint to fly to
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const runPlan = useCallback(async (overrides = {}) => {
    setLoading(true);
    setError('');
    try {
      const data = await fetchPlan({
        origin, destination,
        departure: new Date(departure).toISOString(),
        load_lb: Number(load),
        spacing_miles: Number(spacing),
        ...overrides,
      });
      setPlan(data);
      setSelectedId(data.recommended_route_id);
      setFocus(null);
    } catch (err) {
      setError(err.message);
    } finally {
      setLoading(false);
    }
  }, [origin, destination, departure, load, spacing]);

  // Demo-ready: plan the default corridor on first load.
  const booted = useRef(false);
  useEffect(() => {
    if (!booted.current) {
      booted.current = true;
      runPlan();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const selectRoute = useCallback((id) => {
    setSelectedId(id);
    setFocus(null);
  }, []);

  const selected = plan && (plan.routes.find((r) => r.id === selectedId) || plan.routes[0]);

  const applyPreset = (preset) => {
    setOrigin(preset.origin);
    setDestination(preset.destination);
    runPlan({ origin: preset.origin, destination: preset.destination });
  };

  return (
    <div className="app">
      <header className="header">
        <div className="brand">
          <span className="logo" aria-hidden="true">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
              <path d="M2 6.5h11v9.5H2z" /><path d="M13 9.5h4.5l3.5 3.5v3H13z" />
              <circle cx="6.5" cy="17.5" r="1.8" fill="currentColor" /><circle cx="17" cy="17.5" r="1.8" fill="currentColor" />
            </svg>
          </span>
          <div>
            <h1>Weather-Aware Truck Routing</h1>
            <p>Safest route for your load, using the forecast at the hour you reach each checkpoint.</p>
          </div>
        </div>
        <a className="contact" href="mailto:hanishbansal12@gmail.com">Built by Hanish Bansal · hanishbansal12@gmail.com</a>
        <div className="legend" aria-label="Route risk legend">
          {Object.entries(RISK_COLORS).map(([label, color]) => (
            <span key={label}><i style={{ background: color }} />{label}</span>
          ))}
        </div>
      </header>

      <main className="layout">
        <section className="panel" aria-busy={loading}>
          <form className="form" onSubmit={(e) => { e.preventDefault(); runPlan(); }}>
            <div className="od">
              <label>Origin
                <input value={origin} onChange={(e) => setOrigin(e.target.value)} required placeholder="City, ST" />
              </label>
              <label>Destination
                <input value={destination} onChange={(e) => setDestination(e.target.value)} required placeholder="City, ST" />
              </label>
              <button
                type="button" className="swap" title="Swap origin and destination" aria-label="Swap origin and destination"
                onClick={() => { setOrigin(destination); setDestination(origin); }}
              >⇅</button>
            </div>
            <div className="form-row">
              <label>Departure
                <input type="datetime-local" value={departure} onChange={(e) => setDeparture(e.target.value)} required />
              </label>
              <label>Load (lb)
                <input type="number" min="0" max="100000" step="500" value={load} onChange={(e) => setLoad(e.target.value)} required />
              </label>
              <label>Checkpoints
                <select value={spacing} onChange={(e) => setSpacing(e.target.value)}>
                  <option value={10}>every 10 mi</option>
                  <option value={25}>every 25 mi</option>
                  <option value={50}>every 50 mi</option>
                </select>
              </label>
            </div>
            <button className="primary" type="submit" disabled={loading}>
              {loading ? 'Planning routes & weather…' : 'Plan safest route'}
            </button>
            <div className="presets">
              {PRESETS.map((p) => (
                <button key={p.label} type="button" className="chip" disabled={loading} onClick={() => applyPreset(p)}>
                  {p.label}
                </button>
              ))}
            </div>
          </form>

          {error && <div className="alert error" role="alert">{error}</div>}

          {!plan && loading && (
            <div className="cards" aria-hidden="true">
              {[0, 1, 2].map((i) => <div key={i} className="card skeleton" />)}
            </div>
          )}

          {plan && (
            <div className={loading ? 'results stale' : 'results'}>
              {plan.warnings?.length > 0 && (
                <div className="alert warning" role="alert">
                  {plan.warnings.map((w) => <div key={w}>{w}</div>)}
                </div>
              )}
              <Recommendation plan={plan} />
              <h2 className="section-title">Compare routes</h2>
              <div className="cards">
                {plan.routes.map((route) => (
                  <RouteCard key={route.id} route={route} selected={route.id === selected.id} onSelect={selectRoute} />
                ))}
              </div>
              <CheckpointTable
                route={selected}
                activeIndex={focus?.index}
                onFocus={(index) => setFocus({ index })}
              />
            </div>
          )}
          <p className="footnote">
            Routing: OSRM · Geocoding: Nominatim · Weather: Open-Meteo hourly forecast.
            Each checkpoint uses the forecast for your arrival hour; risk follows the
            spec thresholds and load rules.
          </p>
        </section>

        <section className="map-col">
          <MapView
            plan={plan}
            selectedId={selectedId}
            onSelectRoute={selectRoute}
            focus={focus}
            loading={loading}
          />
        </section>
      </main>
    </div>
  );
}
