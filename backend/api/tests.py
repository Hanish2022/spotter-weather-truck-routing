"""Unit tests for the spec's risk thresholds, load rules, and the route
recommendation preference order. Run: python manage.py test"""
from datetime import datetime, timezone

from django.test import SimpleTestCase

from . import services
from .risk import (Risk, checkpoint_risk, intensity, rain_risk, recommend, snow_risk,
                   summarise, wind_risk)


class ThresholdTests(SimpleTestCase):
    def test_wind_boundaries(self):
        cases = [(0, Risk.LOW), (24.9, Risk.LOW), (25, Risk.MODERATE),
                 (34.9, Risk.MODERATE), (35, Risk.HIGH), (44.9, Risk.HIGH),
                 (45, Risk.SEVERE), (54.9, Risk.SEVERE), (55, Risk.NO_TRAVEL),
                 (80, Risk.NO_TRAVEL)]
        for mph, expected in cases:
            self.assertEqual(wind_risk(mph), expected, f"wind {mph}")

    def test_rain_boundaries(self):
        cases = [(0, Risk.LOW), (0.09, Risk.LOW), (0.10, Risk.MODERATE),
                 (0.24, Risk.MODERATE), (0.25, Risk.HIGH), (0.49, Risk.HIGH),
                 (0.50, Risk.SEVERE), (1.00, Risk.SEVERE), (1.01, Risk.NO_TRAVEL)]
        for rate, expected in cases:
            self.assertEqual(rain_risk(rate), expected, f"rain {rate}")

    def test_snow_boundaries(self):
        cases = [(0, Risk.LOW), (0.4, Risk.LOW), (0.5, Risk.MODERATE),
                 (0.9, Risk.MODERATE), (1.0, Risk.HIGH), (1.9, Risk.HIGH),
                 (2.0, Risk.SEVERE), (3.0, Risk.SEVERE), (3.1, Risk.NO_TRAVEL)]
        for rate, expected in cases:
            self.assertEqual(snow_risk(rate), expected, f"snow {rate}")


class CheckpointRiskTests(SimpleTestCase):
    def test_worst_condition_wins(self):
        # Calm wind, moderate rain, high snow -> High.
        self.assertEqual(checkpoint_risk(5, 0.15, 1.5, 10_000), Risk.HIGH)

    def test_no_travel_wind_any_load(self):
        self.assertEqual(checkpoint_risk(55, 0, 0, 0), Risk.NO_TRAVEL)
        self.assertEqual(checkpoint_risk(70, 0, 0, 45_000), Risk.NO_TRAVEL)

    def test_heavy_load_severe_wind_becomes_no_travel(self):
        self.assertEqual(checkpoint_risk(45, 0, 0, 30_001), Risk.NO_TRAVEL)
        self.assertEqual(checkpoint_risk(54, 0, 0, 35_000), Risk.NO_TRAVEL)
        # Exactly 30,000 lb is not ">30,000" -> stays Severe.
        self.assertEqual(checkpoint_risk(45, 0, 0, 30_000), Risk.SEVERE)
        self.assertEqual(checkpoint_risk(45, 0, 0, 20_000), Risk.SEVERE)

    def test_very_heavy_load_high_wind_becomes_severe(self):
        self.assertEqual(checkpoint_risk(35, 0, 0, 40_001), Risk.SEVERE)
        self.assertEqual(checkpoint_risk(44, 0, 0, 45_000), Risk.SEVERE)
        self.assertEqual(checkpoint_risk(35, 0, 0, 40_000), Risk.HIGH)

    def test_load_rules_do_not_downgrade_worse_weather(self):
        # Snow already No Travel; load rule must not soften it.
        self.assertEqual(checkpoint_risk(40, 0, 3.5, 45_000), Risk.NO_TRAVEL)


def _summary(no_travel=0, severe=0, high=0, avg=0.0, duration=3600):
    from .risk import RouteSummary
    return RouteSummary(no_travel, severe, high, avg, duration)


class RecommendationTests(SimpleTestCase):
    def test_fewest_severe_miles_wins_first(self):
        a = _summary(severe=50, high=0, avg=1.0, duration=3600)
        b = _summary(severe=25, high=200, avg=2.5, duration=7200)
        self.assertEqual(recommend([a, b]), 1)

    def test_no_travel_miles_rank_worse_than_severe(self):
        a = _summary(no_travel=10, severe=0)
        b = _summary(no_travel=0, severe=100)
        self.assertEqual(recommend([a, b]), 1)

    def test_then_high_miles_then_average_then_time(self):
        a = _summary(high=50, avg=0.5, duration=3600)
        b = _summary(high=25, avg=2.0, duration=7200)
        self.assertEqual(recommend([a, b]), 1)
        c = _summary(high=25, avg=1.0, duration=7200)
        d = _summary(high=25, avg=2.0, duration=3600)
        self.assertEqual(recommend([c, d]), 0)
        e = _summary(high=25, avg=1.0, duration=7200)
        f = _summary(high=25, avg=1.0, duration=3600)
        self.assertEqual(recommend([e, f]), 1)


class SummariseTests(SimpleTestCase):
    def test_distance_weighted_summary(self):
        checkpoints = [
            {"segment_miles": 25, "risk": Risk.LOW},
            {"segment_miles": 25, "risk": Risk.SEVERE},
            {"segment_miles": 10, "risk": Risk.HIGH},
            {"segment_miles": 0, "risk": Risk.NO_TRAVEL},  # destination point
        ]
        s = summarise(checkpoints, 7200)
        self.assertEqual(s.severe_miles, 25)
        self.assertEqual(s.high_miles, 10)
        self.assertEqual(s.no_travel_miles, 0)
        self.assertEqual((s.low_miles, s.moderate_miles), (25, 0))
        self.assertAlmostEqual(s.average_risk, (0 + 75 + 20) / 60, places=3)


T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
# Straight line along the equator: 1 degree of longitude ~= 69.09 miles.
LINE = [(0.0, 0.0), (0.0, 0.25), (0.0, 0.5), (0.0, 0.75), (0.0, 1.0)]
LINE_MILES = services._haversine_miles(LINE[0], LINE[-1])


class MidpointWeightingTests(SimpleTestCase):
    def test_each_checkpoint_gets_half_of_each_neighbouring_gap(self):
        cps = services.sample_checkpoints(LINE, 25, T0, 3600, LINE_MILES)
        self.assertEqual([cp["distance_miles"] for cp in cps], [0, 25, 50, round(LINE_MILES, 1)])
        tail = LINE_MILES - 50
        expected = [12.5, 25, (25 + tail) / 2, tail / 2]
        for cp, w in zip(cps, expected):
            self.assertAlmostEqual(cp["segment_miles"], w, places=1)
        self.assertAlmostEqual(sum(cp["segment_miles"] for cp in cps), LINE_MILES, places=1)


class AnnotationEtaTests(SimpleTestCase):
    def _route(self, legs, n_coords, duration):
        return {
            "duration": duration,
            "geometry": {"coordinates": [[lng, lat] for lat, lng in LINE[:n_coords]]},
            "legs": [{"annotation": {"duration": d}} for d in legs],
        }

    def test_legs_concatenate_into_cumulative_vertex_seconds(self):
        route = self._route([[100, 200], [300, 400]], 5, 1000)
        self.assertEqual(services.vertex_seconds(route), [0, 100, 300, 600, 1000])

    def test_mismatched_lengths_fall_back(self):
        self.assertIsNone(services.vertex_seconds(self._route([[100, 200]], 5, 300)))

    def test_eta_interpolated_from_segment_durations(self):
        secs = [0, 100, 300, 600, 1000]  # uneven speeds per quarter of the line
        quarter = LINE_MILES / 4
        cps = services.sample_checkpoints(LINE, 10, T0, 1000, LINE_MILES, secs)
        for cp in cps:
            d = cp["distance_miles"]
            i = min(int(d // quarter), 3)
            frac = (d - i * quarter) / quarter
            expected = secs[i] + frac * (secs[i + 1] - secs[i])
            self.assertAlmostEqual((cp["eta"] - T0).total_seconds(), expected, delta=2)
        self.assertEqual((cps[-1]["eta"] - T0).total_seconds(), 1000)


class WeatherAtTests(SimpleTestCase):
    BY_HOUR = {"2026-01-01T12:00": (1, 0, 0), "2026-01-01T13:00": (2, 0, 0),
               "2026-01-01T14:00": (3, 0, 0)}

    def test_uses_bucket_containing_eta(self):
        at = lambda h, m: services.weather_at(self.BY_HOUR, T0.replace(hour=h, minute=m))
        self.assertEqual(at(12, 0)[0], 1)   # exact hour keeps its own bucket
        self.assertEqual(at(12, 1)[0], 2)   # 12:01 falls in the 12:00-13:00 bucket
        self.assertEqual(at(12, 59)[0], 2)
        self.assertEqual(at(13, 30)[0], 3)
        self.assertEqual(at(18, 0)[0], 3)   # clamped to forecast range


class IntensityTests(SimpleTestCase):
    def test_continuous_and_clamped(self):
        self.assertEqual(intensity(0, 0, 0, Risk.LOW), 0)
        self.assertEqual(intensity(11, 0, 0, Risk.LOW), 0.11)
        self.assertEqual(intensity(5, 0.3, 0.6, Risk.HIGH), 0.55)  # rain 0.3 is 1/5 into High
        self.assertEqual(intensity(5, 0, 0.9, Risk.MODERATE), 0.45)
        self.assertLess(intensity(24.9, 0.09, 0.49, Risk.LOW), 0.25)  # Low stays in the Low band
        self.assertEqual(intensity(80, 0, 0, Risk.NO_TRAVEL), 1.0)

    def test_load_escalation_raises_floor(self):
        risk = checkpoint_risk(36, 0, 0, 45_000)  # Severe via load rule
        self.assertEqual(intensity(36, 0, 0, risk), 0.75)


class WeatherCacheTests(SimpleTestCase):
    def test_points_in_same_cell_share_one_upstream_location(self):
        from datetime import datetime, timezone
        from unittest import mock

        from . import services

        services._WEATHER_CACHE.clear()
        hourly = {"time": ["2026-01-01T00:00"], "wind_speed_10m": [30],
                  "rain": [0.1], "showers": [0.05], "snowfall": [0]}
        resp = mock.Mock(status_code=200)
        resp.json.return_value = [{"hourly": hourly}]
        t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with mock.patch.object(services.requests, "get", return_value=resp) as get:
            out = services.fetch_hourly_weather([(41.01, -87.02), (41.04, -87.03)], t, t)
            services.fetch_hourly_weather([(41.0, -87.0)], t, t)  # cached
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.kwargs["params"]["latitude"], "41.0")
        self.assertEqual(out[0], out[1])
        self.assertAlmostEqual(out[0]["2026-01-01T00:00"][1], 0.15)


class ClientWeatherFallbackTests(SimpleTestCase):
    HOURLY = {"time": ["2026-01-01T00:00"], "wind_speed_10m": [30],
              "rain": [0.1], "showers": [0.05], "snowfall": [0]}

    def setUp(self):
        from . import services
        self.services = services
        services._WEATHER_CACHE.clear()

    def test_429_asks_client_for_every_cell(self):
        from datetime import datetime, timezone
        from unittest import mock

        import requests

        resp = mock.Mock(status_code=429)
        resp.raise_for_status.side_effect = requests.HTTPError(response=resp)
        t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        with mock.patch.object(self.services.requests, "get", return_value=resp):
            with self.assertRaises(self.services.WeatherNeeded) as ctx:
                self.services.fetch_hourly_weather([(41.01, -87.02), (42.0, -88.0)], t, t)
        self.assertEqual(ctx.exception.cells, [[41.0, -87.0], [42.0, -88.0]])
        self.assertEqual(ctx.exception.params["start_date"], "2026-01-01")

    def test_client_weather_is_used_without_upstream_call(self):
        from datetime import datetime, timezone
        from unittest import mock

        t = datetime(2026, 1, 1, tzinfo=timezone.utc)
        client = [{"lat": 41.0, "lng": -87.0, "hourly": self.HOURLY},
                  {"lat": 10.0, "lng": 10.0, "hourly": self.HOURLY}]  # not requested: ignored
        with mock.patch.object(self.services.requests, "get") as get:
            out = self.services.fetch_hourly_weather([(41.01, -87.02)], t, t, client_weather=client)
        get.assert_not_called()
        self.assertAlmostEqual(out[0]["2026-01-01T00:00"][1], 0.15)
        self.assertNotIn(((10.0, 10.0), "2026-01-01", "2026-01-01"), self.services._WEATHER_CACHE)

    def test_malformed_client_weather_rejected(self):
        bad = [dict(self.HOURLY, rain=["x"]), dict(self.HOURLY, time=["nope"]),
               dict(self.HOURLY, wind_speed_10m=[1, 2]), dict(self.HOURLY, snowfall=[float("inf")])]
        for hourly in bad:
            with self.assertRaises(ValueError):
                self.services.parse_hourly(hourly)


class GeocodeFallbackTests(SimpleTestCase):
    def test_blocked_geocoder_asks_browser_for_coords(self):
        import json
        from unittest import mock

        from django.test import Client

        from . import services

        services.geocode.cache_clear()
        blocked = mock.Mock(status_code=200)
        blocked.json.side_effect = ValueError("Expecting value")  # HTML block page
        body = {"origin": "Chicago, IL", "destination": "St. Louis, MO",
                "destination_coords": {"lat": 38.63, "lng": -90.2},
                "departure": "2026-01-01T00:00:00Z", "load_lb": 1000, "spacing_miles": 25}
        with mock.patch.object(services.requests, "get", return_value=blocked):
            resp = Client().post("/api/plan", json.dumps(body), content_type="application/json")
        self.assertEqual(resp.status_code, 202)
        self.assertEqual(resp.json(), {"need_geocode": {"fields": ["origin"]}})

    def test_client_coords_validated(self):
        import json

        from django.test import Client

        body = {"origin": "a", "origin_coords": {"lat": 123, "lng": 0},
                "destination": "b", "destination_coords": {"lat": 1, "lng": 1},
                "departure": "2026-01-01T00:00:00Z", "spacing_miles": 25}
        resp = Client().post("/api/plan", json.dumps(body), content_type="application/json")
        self.assertEqual(resp.status_code, 400)
