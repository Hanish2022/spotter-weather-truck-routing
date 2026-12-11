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
  { name: 'no-travel mi', label: 'No-Travel miles', get: (r) => r.summary.no_travel_miles, show: String },
  { name: 'severe mi', label: 'Severe miles', get: (r) => r.summary.severe_miles, show: String },
  { name: 'high mi', label: 'High miles', get: (r) => r.summary.high_miles, show: String },
  { name: 'avg risk', label: 'Avg risk (0–4)', get: (r) => r.summary.average_risk, show: (v) => v.toFixed(2) },
  { name: 'drive time', label: 'Drive time', get: (r) => r.duration_hours, show: fmtDuration },
];

// Index of the criterion that settled the recommendation: the first one where
// the winner strictly beats every route still tied with it.
function decidingCriterion(plan) {
  const best = plan.routes.find((r) => r.recommended) || plan.routes[0];
  let rivals = plan.routes.filter((r) => r !== best);
  for (let i = 0; i < CRITERIA.length && rivals.length; i += 1) {
    const v = CRITERIA[i].get(best);
    if (rivals.every((r) => CRITERIA[i].get(r) > v)) return i;
    rivals = rivals.filter((r) => CRITERIA[i].get(r) === v);
  }
  return -1;
}

function DecisionTable({ plan, onSelect }) {
  const decided = decidingCriterion(plan);
  return (
    <div className="decision">
      <table>
        <caption>Spec ranking, checked top to bottom</caption>
        <thead>
          <tr>
            <th scope="col">Criterion</th>
            {plan.routes.map((r) => (
              <th key={r.id} scope="col" className={r.recommended ? 'win' : ''}>
                <button type="button" className="col-link" onClick={() => onSelect(r.id)}>
                  {r.label.replace(/^Route\s+/, '')}{r.recommended ? ' ★' : ''}
                </button>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {CRITERIA.map((c, i) => {
            const best = Math.min(...plan.routes.map(c.get));
            return (
              <tr key={c.name} className={i === decided ? 'decided' : i > decided && decided >= 0 ? 'after' : ''}>
                <th scope="row">
                  {i === decided && (
                    <svg className="decided-check" viewBox="0 0 24 24" aria-label="Deciding criterion">
                      <path d="M5 12.5l4.5 4.5L19 7.5" />
                    </svg>
                  )}
                  {c.label}
                </th>
                {plan.routes.map((r) => (
                  <td key={r.id} className={`${r.recommended ? 'win' : ''} ${c.get(r) === best ? 'best' : ''}`}>
                    {c.show(c.get(r))}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
      <div className="decision-foot">{decisionSummary(plan, decided)}</div>
    </div>
  );
}

// One line under the table, e.g. "Decided by drive time · ties on every risk criterion".
function decisionSummary(plan, decided) {
  if (plan.routes.length < 2) return 'Only one route found for this trip.';
  if (decided < 0) return 'Routes tie on every criterion; the first is shown.';
  const by = CRITERIA[decided].label.replace(/ \(.*\)$/, '').toLowerCase();
  const ties = decided === 0 ? '' : decided >= 3 ? ' · ties on every risk criterion' : ` · ties on ${CRITERIA.slice(0, decided).map((c) => c.label.toLowerCase()).join(', ')}`;
  return `✓ Decided by ${by}${ties}`;
}

function defaultDeparture() {
  const d = new Date(Date.now() + 24 * 3600 * 1000);
  d.setHours(8, 0, 0, 0);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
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

function Recommendation({ plan, onSelect }) {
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
      <DecisionTable plan={plan} onSelect={onSelect} />
    </div>
  );
}

function RiskStrip({ route }) {
  return (
    <div className="risk-strip" role="img"
      aria-label={`Risk along ${route.label}: ${route.checkpoints.map((cp) => cp.risk).join(', ')}`}>
      <div className="risk-strip-cells">
        {route.checkpoints.map((cp, i) => (
          <i key={i} className={`risk-bg-${cp.risk.toLowerCase().replace(/\s+/g, '-')}`}
            title={`Mile ${cp.distance_miles} · ${fmtTime(cp.eta)} · ${cp.risk}`} />
        ))}
      </div>
      <div className="risk-strip-axis"><span>Depart {fmtTime(route.checkpoints[0].eta)}</span><span>Arrive {fmtTime(route.eta)}</span></div>
    </div>
  );
}

function RouteCard({ route, selected, onSelect, onHover }) {
  const bands = riskBands(route);
  const nonZero = bands.filter(([, , mi]) => mi > 0);
  const breakdown = nonZero.map(([name, , mi]) => `${Math.round(mi)} ${name.toLowerCase()}`).join(' · ');
  return (
    <button
      type="button" aria-pressed={selected}
      className={`card ${selected ? 'selected' : ''}`}
      onClick={() => onSelect(route.id)}
      onMouseEnter={() => onHover(route.id)} onMouseLeave={() => onHover(null)}
      onFocus={() => onHover(route.id)} onBlur={() => onHover(null)}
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
      <RiskStrip route={route} />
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
            <tr>
              <th>Mile</th><th>ETA</th>
              <th><span className="th-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M3 8h11a3 3 0 1 0-3-3M3 12h16a3 3 0 1 1-3 3M3 16h8" /></svg></span>Wind mph</th>
              <th><span className="th-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M12 3s6 6.5 6 11a6 6 0 0 1-12 0c0-4.5 6-11 6-11z" /></svg></span>Rain in/h</th>
              <th><span className="th-icon" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M12 2v20M4 6l16 12M20 6 4 18" /></svg></span>Snow in/h</th>
              <th>Risk</th>
            </tr>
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
  const [trip, setTrip] = useState(null); // origin/destination as typed, for the navbar
  const [selectedId, setSelectedId] = useState(0);
  const [focus, setFocus] = useState(null); // { index } of a checkpoint to fly to
  const [hoverId, setHoverId] = useState(null); // route card under the pointer
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const runPlan = useCallback(async (overrides = {}) => {
    setLoading(true);
    setError('');
    try {
      const request = {
        origin, destination,
        departure: new Date(departure).toISOString(),
        load_lb: Number(load),
        spacing_miles: Number(spacing),
        ...overrides,
      };
      const data = await fetchPlan(request);
      setPlan(data);
      setTrip({ origin: request.origin, destination: request.destination });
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
          <h1>Weather-Aware Truck Routing</h1>
          <span className="live-badge"><i aria-hidden="true" />Live forecast</span>
        </div>

        {plan && trip && (
          <div className="trip-summary" title="Current trip">
            <strong>{trip.origin}</strong>
            <svg viewBox="0 0 24 24" aria-label="to"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
            <strong>{trip.destination}</strong>
            <span className="sep" aria-hidden="true" />
            <span>{fmtTime(plan.departure)}</span>
            <span className="sep" aria-hidden="true" />
            <span>{Number(plan.load_lb).toLocaleString()} lb</span>
          </div>
        )}

        <div className="nav-right">
          <div className="legend" aria-label="Route risk legend">
            {Object.entries(RISK_COLORS).map(([label, color]) => (
              <span key={label}><i style={{ background: color }} />{label}</span>
            ))}
          </div>
          <span className="nav-divider" aria-hidden="true" />
          <a className="nav-btn icon-only" href="https://github.com/Hanish2022/spotter-weather-truck-routing"
            target="_blank" rel="noreferrer" title="Source on GitHub" aria-label="Source code on GitHub">
            <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
              <path d="M12 2a10 10 0 0 0-3.16 19.49c.5.09.68-.22.68-.48v-1.7c-2.78.6-3.37-1.34-3.37-1.34-.45-1.16-1.11-1.47-1.11-1.47-.91-.62.07-.61.07-.61 1 .07 1.53 1.03 1.53 1.03.9 1.53 2.35 1.09 2.92.83.09-.65.35-1.09.64-1.34-2.22-.25-4.56-1.11-4.56-4.95 0-1.09.39-1.99 1.03-2.69-.1-.25-.45-1.27.1-2.65 0 0 .84-.27 2.75 1.02a9.6 9.6 0 0 1 5 0c1.91-1.29 2.75-1.02 2.75-1.02.55 1.38.2 2.4.1 2.65.64.7 1.03 1.6 1.03 2.69 0 3.85-2.34 4.7-4.57 4.94.36.31.68.92.68 1.85v2.75c0 .27.18.58.69.48A10 10 0 0 0 12 2z" />
            </svg>
          </a>
          <a className="nav-btn" href="mailto:hanishbansal12@gmail.com" title="Built by Hanish Bansal">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <rect x="3" y="5" width="18" height="14" rx="2" /><path d="m3 7 9 6 9-6" />
            </svg>
            <span>hanishbansal12@gmail.com</span>
          </a>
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
              >
                <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2"
                  strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M7 4v16M3 8l4-4 4 4M17 20V4M13 16l4 4 4-4" />
                </svg>
              </button>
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
              <Recommendation plan={plan} onSelect={selectRoute} />
              <h2 className="section-title">Compare routes</h2>
              <div className="cards">
                {plan.routes.map((route) => (
                  <RouteCard key={route.id} route={route} selected={route.id === selected.id} onSelect={selectRoute} onHover={setHoverId} />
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
            hoverId={hoverId}
            onSelectRoute={selectRoute}
            focus={focus}
            loading={loading}
          />
        </section>
      </main>
    </div>
  );
}
