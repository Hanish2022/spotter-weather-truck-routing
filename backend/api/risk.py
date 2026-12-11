"""Weather-risk classification, load rules, and route recommendation.

Pure functions with no I/O so the assessment's core logic is unit-testable
in isolation. Thresholds are taken verbatim from the Spotter spec.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class Risk(IntEnum):
    LOW = 0
    MODERATE = 1
    HIGH = 2
    SEVERE = 3
    NO_TRAVEL = 4

    @property
    def label(self) -> str:
        return {
            Risk.LOW: "Low",
            Risk.MODERATE: "Moderate",
            Risk.HIGH: "High",
            Risk.SEVERE: "Severe",
            Risk.NO_TRAVEL: "No Travel",
        }[self]


def wind_risk(wind_mph: float) -> Risk:
    if wind_mph >= 55:
        return Risk.NO_TRAVEL
    if wind_mph >= 45:
        return Risk.SEVERE
    if wind_mph >= 35:
        return Risk.HIGH
    if wind_mph >= 25:
        return Risk.MODERATE
    return Risk.LOW


def rain_risk(rain_in_per_hr: float) -> Risk:
    if rain_in_per_hr > 1.00:
        return Risk.NO_TRAVEL
    if rain_in_per_hr >= 0.50:
        return Risk.SEVERE
    if rain_in_per_hr >= 0.25:
        return Risk.HIGH
    if rain_in_per_hr >= 0.10:
        return Risk.MODERATE
    return Risk.LOW


def snow_risk(snow_in_per_hr: float) -> Risk:
    if snow_in_per_hr > 3.0:
        return Risk.NO_TRAVEL
    if snow_in_per_hr >= 2.0:
        return Risk.SEVERE
    if snow_in_per_hr >= 1.0:
        return Risk.HIGH
    if snow_in_per_hr >= 0.5:
        return Risk.MODERATE
    return Risk.LOW


def checkpoint_risk(
    wind_mph: float,
    rain_in_per_hr: float,
    snow_in_per_hr: float,
    load_lb: float,
) -> Risk:
    """Worst of wind/rain/snow, then the load rules from the spec.

    Load rules:
      * >=55 mph wind          -> No Travel for any load
        (already implied by wind_risk, kept explicit for clarity)
      * 45-54 mph + load >30,000 lb -> No Travel
      * 35-44 mph + load >40,000 lb -> Severe
    """
    risk = max(wind_risk(wind_mph), rain_risk(rain_in_per_hr), snow_risk(snow_in_per_hr))
    if wind_mph >= 55:
        return Risk.NO_TRAVEL
    if 45 <= wind_mph < 55 and load_lb > 30_000:
        return Risk.NO_TRAVEL
    if 35 <= wind_mph < 45 and load_lb > 40_000:
        risk = max(risk, Risk.SEVERE)
    return risk


# Class boundaries (Low/Moderate/High/Severe/No-Travel starts) per condition.
_BREAKS = {"wind": (0, 25, 35, 45, 55), "rain": (0, 0.10, 0.25, 0.50, 1.00), "snow": (0, 0.5, 1.0, 2.0, 3.0)}


def _scaled(value: float, breaks: tuple) -> float:
    """Piecewise-linear 0..1 where each risk class spans a quarter, so the
    heatmap's colour bands line up with the spec's classes."""
    for k in range(4):
        if value < breaks[k + 1]:
            return (k + (value - breaks[k]) / (breaks[k + 1] - breaks[k])) / 4
    return 1.0


def intensity(wind_mph: float, rain_in_per_hr: float, snow_in_per_hr: float, risk: Risk) -> float:
    """Continuous 0..1 severity for the heatmap, so weather variation shows
    even within the Low class (always < 0.25 while Low). Never below the
    (load-adjusted) class / 4."""
    raw = max(
        _scaled(wind_mph, _BREAKS["wind"]),
        _scaled(rain_in_per_hr, _BREAKS["rain"]),
        _scaled(snow_in_per_hr, _BREAKS["snow"]),
        int(risk) / 4,
    )
    return round(min(raw, 1.0), 3)  # 3 dp so e.g. 0.249 (still Low) never rounds into Moderate


@dataclass
class RouteSummary:
    no_travel_miles: float
    severe_miles: float
    high_miles: float
    average_risk: float  # distance-weighted mean of checkpoint risk scores
    duration_seconds: float
    low_miles: float = 0.0
    moderate_miles: float = 0.0

    def ranking_key(self) -> tuple:
        """Spec preference order: fewest Severe miles, fewest High miles,
        lowest average risk, shortest travel time.

        No-Travel miles are ranked *before* Severe miles: a mile the spec
        says not to drive at all must never be traded against merely severe
        miles. This is the one deliberate extension of the stated order.
        """
        return (
            self.no_travel_miles,
            self.severe_miles,
            self.high_miles,
            self.average_risk,
            self.duration_seconds,
        )


def summarise(checkpoints: list[dict], duration_seconds: float) -> RouteSummary:
    """Distance-weighted summary. Each checkpoint dict needs
    ``segment_miles`` (road miles it represents) and ``risk`` (Risk)."""
    miles = {r: 0.0 for r in Risk}
    weighted = 0.0
    total = 0.0
    for cp in checkpoints:
        seg = cp["segment_miles"]
        miles[cp["risk"]] += seg
        weighted += seg * int(cp["risk"])
        total += seg
    return RouteSummary(
        no_travel_miles=round(miles[Risk.NO_TRAVEL], 1),
        severe_miles=round(miles[Risk.SEVERE], 1),
        high_miles=round(miles[Risk.HIGH], 1),
        average_risk=round(weighted / total, 3) if total else 0.0,
        duration_seconds=duration_seconds,
        low_miles=round(miles[Risk.LOW], 1),
        moderate_miles=round(miles[Risk.MODERATE], 1),
    )


def recommend(summaries: list[RouteSummary]) -> int:
    """Index of the recommended route per the spec preference order."""
    return min(range(len(summaries)), key=lambda i: summaries[i].ranking_key())
