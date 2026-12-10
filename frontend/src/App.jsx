import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import MapView from './MapView.jsx';
import { fetchPlan, RISK_COLORS, fmtDuration, fmtDateTime, fmtTime } from './api.js';

const PRESETS = [
  { label: 'Chicago → St. Louis', origin: 'Chicago, IL', destination: 'St. Louis, MO' },
  { label: 'Denver → Kansas City', origin: 'Denver, CO', destination: 'Kansas City, MO' },
  { label: 'Minneapolis → Chicago', origin: 'Minneapolis, MN', destination: 'Chicago, IL' },
  { label: 'Seattle → Portland', origin: 'Seattle, WA', destination: 'Portland, OR' },
];

function defaultDeparture() {
  const d = new Date(Date.now() + 24 * 3600 * 1000);
  d.setHours(8, 0, 0, 0);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function whyRecommended(plan) {
  const best = plan.routes[plan.recommended_route_id];
  const s = best.summary;
  const parts = [];
  if (s.no_travel_miles > 0) parts.push(`${s.no_travel_miles} No-Travel mi (fewest available)`);
  parts.push(`${s.severe_miles} severe mi`);
  parts.push(`${s.high_miles} high-risk mi`);
  parts.push(`avg risk ${s.average_risk}`);
  parts.push(`${fmtDuration(best.duration_hours)} drive`);
  return `${best.label} wins on the spec order — fewest severe miles, then high miles, ` +
    `average risk, then time. Its numbers: ${parts.join(' · ')}.`;
}

export default function App() {
  const [origin, setOrigin] = useState('Chicago, IL');
  const [destination, setDestination] = useState('St. Louis, MO');
  const [departure, setDeparture] = useState(defaultDeparture);
  const [load, setLoad] = useState(35000);
  const [spacing, setSpacing] = useState(25);
  const [plan, setPlan] = useState(null);
  const [selectedId, setSelectedId] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [showHeat, setShowHeat] = useState(true);
  const [heatHour, setHeatHour] = useState(0);
  const [playing, setPlaying] = useState(false);
  const playRef = useRef(null);

  const runPlan = useCallback(async (overrides = {}) => {
    setLoading(true);
    setError('');
    setPlaying(false);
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
      setHeatHour(0);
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

  // Heatmap playback — pure client-side frame swaps.
  useEffect(() => {
    if (!playing) return undefined;
    playRef.current = setInterval(() => {
      setHeatHour((h) => {
        if (h >= 48) {
          setPlaying(false);
          return 48;
        }
        return h + 1;
      });
    }, 220);
    return () => clearInterval(playRef.current);
  }, [playing]);

  const selected = useMemo(
    () => plan?.routes.find((r) => r.id === selectedId) || plan?.routes[0],
    [plan, selectedId],
  );

  const heatTime = plan
    ? new Date(new Date(plan.heatmap.start).getTime() + heatHour * 3600 * 1000)
    : null;

  const applyPreset = (preset) => {
    setOrigin(preset.origin);
    setDestination(preset.destination);
    runPlan({ origin: preset.origin, destination: preset.destination });
  };

  return (
    <div className="app">
      <header className="header">
        <div>
          <h1>Weather-Aware Truck Routing</h1>
          <p>Pick the safest route for your load — weather sampled along the way, at the time you'll actually be there.</p>
        </div>
        <div className="legend">
          {Object.entries(RISK_COLORS).map(([label, color]) => (
            <span key={label}><i style={{ background: color }} />{label}</span>
          ))}
        </div>
      </header>

      <main className="layout">
        <section className="panel">
          <form
            className="form"
            onSubmit={(e) => { e.preventDefault(); runPlan(); }}
          >
            <label>Origin
              <input value={origin} onChange={(e) => setOrigin(e.target.value)} required placeholder="City, ST" />
            </label>
            <label>Destination
              <input value={destination} onChange={(e) => setDestination(e.target.value)} required placeholder="City, ST" />
            </label>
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

          {error && <div className="error" role="alert">{error}</div>}
          {loading && (
            <div className="loading">
              <div className="spinner" />
              Routing 3 options, sampling weather at every checkpoint…
            </div>
          )}

          {plan && !loading && (
            <>
              <div className="why">{whyRecommended(plan)}</div>
              <div className="cards">
                {plan.routes.map((route) => (
                  <button
                    key={route.id}
                    type="button"
                    className={`card ${route.id === selectedId ? 'selected' : ''}`}
                    onClick={() => setSelectedId(route.id)}
                  >
                    <div className="card-head">
                      <strong>{route.label}</strong>
                      {route.recommended && <span className="badge">Recommended</span>}
                      <span className="max-risk" style={{ background: RISK_COLORS[route.summary.max_risk] }}>
                        max {route.summary.max_risk}
                      </span>
                    </div>
                    <div className="card-stats">
                      <span>{route.distance_miles} mi</span>
                      <span>{fmtDuration(route.duration_hours)}</span>
                      <span>ETA {fmtTime(route.eta)}</span>
                    </div>
                    <div className="risk-bar" title="Miles by risk level">
                      {['no_travel_miles', 'severe_miles', 'high_miles'].map((key, i) => {
                        const pct = (route.summary[key] / route.distance_miles) * 100;
                        const colors = [RISK_COLORS['No Travel'], RISK_COLORS.Severe, RISK_COLORS.High];
                        return pct > 0 ? (
                          <i key={key} style={{ width: `${Math.max(pct, 1.5)}%`, background: colors[i] }} />
                        ) : null;
                      })}
                    </div>
                    <div className="card-sub">
                      {route.summary.no_travel_miles} no-travel · {route.summary.severe_miles} severe ·{' '}
                      {route.summary.high_miles} high mi · avg risk {route.summary.average_risk}
                    </div>
                    <div className="card-sub muted">{route.source} · {route.checkpoints.length} checkpoints</div>
                  </button>
                ))}
              </div>

              {selected && (
                <div className="table-wrap">
                  <h2>{selected.label} checkpoints</h2>
                  <table>
                    <thead>
                      <tr><th>Mile</th><th>ETA</th><th>Wind</th><th>Rain</th><th>Snow</th><th>Risk</th></tr>
                    </thead>
                    <tbody>
                      {selected.checkpoints.map((cp, i) => (
                        <tr key={i}>
                          <td>{cp.distance_miles}</td>
                          <td>{fmtTime(cp.eta)}</td>
                          <td>{cp.wind_mph} mph</td>
                          <td>{cp.rain_in_hr} in/h</td>
                          <td>{cp.snow_in_hr} in/h</td>
                          <td><span className="pill" style={{ background: RISK_COLORS[cp.risk] }}>{cp.risk}</span></td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          )}
        </section>

        <section className="map-col">
          <MapView
            plan={plan}
            selectedId={selectedId}
            onSelectRoute={setSelectedId}
            showHeat={showHeat}
            heatHour={heatHour}
          />
          <div className="heatbar">
            <label className="heat-toggle">
              <input type="checkbox" checked={showHeat} onChange={(e) => setShowHeat(e.target.checked)} />
              Weather heatmap
            </label>
            <button
              type="button" className="play" disabled={!plan || !showHeat}
              onClick={() => { if (heatHour >= 48) setHeatHour(0); setPlaying(!playing); }}
            >
              {playing ? 'Pause' : 'Play'}
            </button>
            <input
              type="range" min="0" max="48" step="1" value={heatHour}
              disabled={!plan || !showHeat}
              onChange={(e) => { setPlaying(false); setHeatHour(Number(e.target.value)); }}
              aria-label="Forecast hour"
            />
            <span className="heat-time">
              {heatTime ? `+${heatHour}h · ${fmtDateTime(heatTime.toISOString())}` : '0–48h forecast'}
            </span>
          </div>
          <p className="footnote">
            Routing: OSRM · Geocoding: Nominatim · Weather: Open-Meteo hourly forecast,
            converted to mph and in/hr. Checkpoint weather uses your estimated arrival
            hour at each point; risk follows the spec thresholds and load rules.
          </p>
        </section>
      </main>
    </div>
  );
}
