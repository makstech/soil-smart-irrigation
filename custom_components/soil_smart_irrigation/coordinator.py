"""Water-need calculation for a Soil Smart Irrigation zone."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AREA_M2,
    CONF_CROP_COEFFICIENT,
    CONF_CROP_PRESET,
    CONF_DOSING_TYPE,
    CONF_EFFICIENCY,
    CONF_ET0_SENSOR,
    CONF_ET_SOURCE,
    CONF_ET_TRIGGER_MM,
    CONF_FLOW_LPM,
    CONF_KC_CLIMATE_ADJUST,
    CONF_KC_END,
    CONF_KC_INI,
    CONF_KC_MID,
    CONF_L_DEV,
    CONF_L_INI,
    CONF_L_LATE,
    CONF_L_MID,
    CONF_MIN_INTERVAL_DAYS,
    CONF_MODE,
    CONF_MOISTURE_LOW,
    CONF_MOISTURE_TARGET,
    CONF_LITERS_PER_PLANT,
    CONF_PLANT_COUNT,
    CONF_PLANT_HEIGHT_M,
    CONF_PLANTING_DATE,
    CONF_RAIN_EFFECTIVENESS,
    CONF_RAIN_INTERCEPTION_MM,
    CONF_RAIN_SENSOR,
    CONF_RAIN_SKIP_MM,
    CONF_SOIL_SENSOR,
    CONF_TARGET_MM,
    CROP_KC_TABLE,
    CROP_STATIC,
    DEFAULT_CROP_COEFFICIENT,
    DEFAULT_EFFICIENCY,
    DEFAULT_ET_SOURCE,
    DEFAULT_ET_TRIGGER_MM,
    DEFAULT_KC_END,
    DEFAULT_KC_INI,
    DEFAULT_KC_MID,
    DEFAULT_L_DEV,
    DEFAULT_L_INI,
    DEFAULT_L_LATE,
    DEFAULT_L_MID,
    DEFAULT_MIN_INTERVAL_DAYS,
    DEFAULT_MOISTURE_LOW,
    DEFAULT_MOISTURE_TARGET,
    DEFAULT_PLANT_HEIGHT_M,
    DEFAULT_RAIN_EFFECTIVENESS,
    DEFAULT_RAIN_INTERCEPTION_MM,
    DEFAULT_RAIN_SKIP_MM,
    DOMAIN,
    DOSING_DEPTH,
    ET_SOURCE_SENSOR,
    MODE_ET,
    MODE_HYBRID,
    MODE_SENSOR,
    OPEN_METEO_URL,
    SENSOR_CORRECTION,
    STORAGE_VERSION,
)

_LOGGER = logging.getLogger(__name__)

type SoilConfigEntry = ConfigEntry["SoilIrrigationCoordinator"]


class SoilIrrigationCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Compute whether a zone needs water and how much."""

    def __init__(self, hass: HomeAssistant, entry: SoilConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.title}",
            update_interval=timedelta(minutes=10),
        )
        self.entry = entry
        self._store = Store[dict[str, Any]](
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self._deficit_mm = 0.0
        self._last_watered: datetime | None = None
        self._last_rain: float | None = None
        self._last_calc: datetime | None = None
        self._et0: float | None = None
        self._et0_series: dict[datetime, float] = {}
        self._rh_series: dict[datetime, float] = {}
        self._wind_series: dict[datetime, float] = {}
        self._open_meteo_at: datetime | None = None
        self._open_meteo_tried: datetime | None = None
        # Daily interception window: gross rain seen today and how much of the
        # resulting effective rain has already been credited to the deficit.
        self._rain_day: str | None = None
        self._rain_accum = 0.0
        self._rain_credited = 0.0
        # A settings save reloads the entry; skip the first sensor blend after (re)load
        # so saving settings doesn't jerk the deficit off-cadence.
        self._skip_correction_once = True

    def opt(self, key: str, default: Any = None) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key, default))

    @property
    def crop(self) -> str:
        return self.opt(CONF_CROP_PRESET) or CROP_STATIC

    async def async_load_state(self) -> None:
        data = await self._store.async_load() or {}
        self._deficit_mm = float(data.get("deficit_mm", 0.0))
        self._last_rain = data.get("last_rain")
        self._last_watered = _parse(data.get("last_watered"))
        self._last_calc = _parse(data.get("last_calc"))
        self._rain_day = data.get("rain_day")
        self._rain_accum = float(data.get("rain_accum", 0.0))
        self._rain_credited = float(data.get("rain_credited", 0.0))

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                "deficit_mm": self._deficit_mm,
                "last_rain": self._last_rain,
                "last_watered": _iso(self._last_watered),
                "last_calc": _iso(self._last_calc),
                "rain_day": self._rain_day,
                "rain_accum": self._rain_accum,
                "rain_credited": self._rain_credited,
            }
        )

    def _num(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state: State | None = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", ""):
            return None
        try:
            return float(state.state)
        except (ValueError, TypeError):
            return None

    async def async_mark_watered(self) -> None:
        self._last_watered = dt_util.utcnow()
        await self.async_reset_deficit()

    async def async_reset_deficit(self) -> None:
        self._deficit_mm = 0.0
        self._last_calc = dt_util.utcnow()  # drop ET0 still pending from an outage
        await self._async_save()
        await self.async_request_refresh()

    async def _async_update_data(self) -> dict[str, Any]:
        now = dt_util.utcnow()
        mode = self.opt(CONF_MODE, MODE_SENSOR)
        moisture = self._num(self.opt(CONF_SOIL_SENSOR))

        kc: float | None = None
        et_covered = True
        if mode in (MODE_ET, MODE_HYBRID):
            kc = await self._current_kc(now)
            accrued, et_covered = await self._async_et0_accrued(self._last_calc or now, now)
            self._deficit_mm += kc * accrued
            rain = self._num(self.opt(CONF_RAIN_SENSOR))
            if rain is not None:
                if self._last_rain is not None and rain > self._last_rain:
                    self._credit_rain(now, rain - self._last_rain)
                self._last_rain = rain
            self._deficit_mm = max(0.0, self._deficit_mm)

            if mode == MODE_HYBRID and not self._skip_correction_once:
                measured = self._sensor_deficit(moisture)
                if measured is not None:
                    self._deficit_mm += SENSOR_CORRECTION * (measured - self._deficit_mm)
                    self._deficit_mm = max(0.0, self._deficit_mm)

        self._skip_correction_once = False
        if et_covered:
            self._last_calc = now

        interval_ok = self._interval_ok(now)
        rain_skip = self._rain_skip()

        need_sensor = (
            moisture is not None
            and moisture <= float(self.opt(CONF_MOISTURE_LOW, DEFAULT_MOISTURE_LOW))
        )
        need_et = self._deficit_mm >= float(
            self.opt(CONF_ET_TRIGGER_MM, DEFAULT_ET_TRIGGER_MM)
        )

        # Hybrid deficit is already pulled toward the sensor, so it triggers on need_et too.
        base_need = need_sensor if mode == MODE_SENSOR else need_et

        needed = bool(base_need and interval_ok and not rain_skip)
        liters = self._required_liters(mode)

        result = {
            "needed": needed,
            "required_liters": round(liters, 1),
            "duration_min": self._duration(liters),
            "deficit_mm": round(self._deficit_mm, 2),
            "moisture": moisture,
            "et0": self._et0,
            "kc": round(kc, 3) if kc is not None else None,
            "days_since_planted": self._days_since_planted(now),
            "interval_ok": interval_ok,
            "rain_skipped": rain_skip,
            "last_watered": _iso(self._last_watered),
        }
        await self._async_save()
        return result

    async def _async_et0_accrued(
        self, start: datetime, end: datetime
    ) -> tuple[float, bool]:
        """ET0 (mm) over [start, end] and whether the interval was covered.

        Uncovered (the automatic series is missing or ends too early) means the
        caller must not advance its clock, or the missed hours are lost once the
        fetch recovers.
        """
        if self.opt(CONF_ET_SOURCE, DEFAULT_ET_SOURCE) == ET_SOURCE_SENSOR:
            et0 = self._num(self.opt(CONF_ET0_SENSOR))
            self._et0 = et0
            if et0 is None or end <= start:
                return 0.0, True
            return et0 * (end - start).total_seconds() / 86400, True

        await self._async_refresh_open_meteo(end)
        if not self._et0_series or max(self._et0_series) + timedelta(hours=1) < end:
            self._et0 = None
            return 0.0, False
        self._et0 = round(self._et0_between(end - timedelta(days=1), end), 2)
        return self._et0_between(start, end), True

    async def _async_refresh_open_meteo(self, now: datetime) -> None:
        if self._open_meteo_at and now - self._open_meteo_at < timedelta(hours=1):
            return
        if self._open_meteo_tried == now:  # already failed during this update
            return
        self._open_meteo_tried = now
        try:
            et0, rh, wind = await self._fetch_open_meteo()
        except (TimeoutError, aiohttp.ClientError, ValueError, KeyError, IndexError) as err:
            _LOGGER.debug("Open-Meteo hourly fetch failed: %s", err)
            return
        if et0:
            self._et0_series, self._rh_series, self._wind_series = et0, rh, wind
            self._open_meteo_at = now

    async def _fetch_open_meteo(
        self,
    ) -> tuple[dict[datetime, float], dict[datetime, float], dict[datetime, float]]:
        session = async_get_clientsession(self.hass)
        params = {
            "latitude": self.hass.config.latitude,
            "longitude": self.hass.config.longitude,
            "hourly": "et0_fao_evapotranspiration,relative_humidity_2m,wind_speed_10m",
            "wind_speed_unit": "ms",
            "past_days": 2,
            "forecast_days": 2,
        }
        async with asyncio.timeout(20):
            response = await session.get(OPEN_METEO_URL, params=params)
            payload = await response.json()
        hourly = payload.get("hourly") or {}
        times = hourly.get("time") or []
        et0_vals = hourly.get("et0_fao_evapotranspiration") or []
        rh_vals = hourly.get("relative_humidity_2m") or []
        wind_vals = hourly.get("wind_speed_10m") or []
        offset = timedelta(seconds=payload.get("utc_offset_seconds", 0))
        et0: dict[datetime, float] = {}
        rh: dict[datetime, float] = {}
        wind: dict[datetime, float] = {}
        for i, stamp in enumerate(times):
            at = (datetime.fromisoformat(stamp) - offset).replace(tzinfo=timezone.utc)
            # et0 is a preceding-hour sum (value at T covers [T-1h, T]); humidity and
            # wind are instantaneous at T.
            if i < len(et0_vals) and et0_vals[i] is not None:
                et0[at - timedelta(hours=1)] = float(et0_vals[i])
            if i < len(rh_vals) and rh_vals[i] is not None:
                rh[at] = float(rh_vals[i])
            if i < len(wind_vals) and wind_vals[i] is not None:
                wind[at] = float(wind_vals[i])
        return et0, rh, wind

    def _et0_between(self, start: datetime, end: datetime) -> float:
        """Integrate the hourly ET0 series over [start, end], in mm."""
        if not self._et0_series or end <= start:
            return 0.0
        total = 0.0
        for hour_start, et0 in self._et0_series.items():
            overlap = (
                min(end, hour_start + timedelta(hours=1)) - max(start, hour_start)
            ).total_seconds()
            if overlap > 0:
                total += et0 * overlap / 3600
        return total

    async def _current_kc(self, now: datetime) -> float:
        crop = self.crop
        flat = float(self.opt(CONF_CROP_COEFFICIENT, DEFAULT_CROP_COEFFICIENT))
        if crop == CROP_STATIC:
            return flat
        planting = _parse_date(self.opt(CONF_PLANTING_DATE))
        if planting is None:
            return flat
        spec = CROP_KC_TABLE.get(crop)
        if spec is not None:
            kc_ini, kc_mid, kc_end = spec["kc"]
            l_ini, l_dev, l_mid, l_late = spec["l"]
            height = spec["h"]
        else:
            kc_ini = float(self.opt(CONF_KC_INI, DEFAULT_KC_INI))
            kc_mid = float(self.opt(CONF_KC_MID, DEFAULT_KC_MID))
            kc_end = float(self.opt(CONF_KC_END, DEFAULT_KC_END))
            l_ini = float(self.opt(CONF_L_INI, DEFAULT_L_INI))
            l_dev = float(self.opt(CONF_L_DEV, DEFAULT_L_DEV))
            l_mid = float(self.opt(CONF_L_MID, DEFAULT_L_MID))
            l_late = float(self.opt(CONF_L_LATE, DEFAULT_L_LATE))
            height = float(self.opt(CONF_PLANT_HEIGHT_M, DEFAULT_PLANT_HEIGHT_M))
        if self.opt(CONF_KC_CLIMATE_ADJUST, False):
            rhmin, u2 = await self._async_climate_inputs(now)
            if rhmin is not None and u2 is not None:
                # FAO-56 Eq. 62/65: nudge mid/end Kc for local wind and humidity.
                adjust = (0.04 * (u2 - 2) - 0.004 * (rhmin - 45)) * (
                    min(10.0, max(0.1, height)) / 3
                ) ** 0.3
                kc_mid = max(0.0, kc_mid + adjust)
                if kc_end > 0.45:
                    kc_end += adjust
        day = (dt_util.as_local(now).date() - planting).days + 1
        return growth_stage_kc(day, l_ini, l_dev, l_mid, l_late, kc_ini, kc_mid, kc_end)

    async def _async_climate_inputs(
        self, now: datetime
    ) -> tuple[float | None, float | None]:
        """Mean daily-minimum humidity (%) and mean 2 m wind (m/s) from Open-Meteo."""
        await self._async_refresh_open_meteo(now)
        winds = self._wind_series.values()
        if not self._rh_series or not winds:
            return None, None
        # The series holds whole UTC days, so each one spans a full daily cycle.
        lows: dict[date, float] = {}
        for hour, value in self._rh_series.items():
            lows[hour.date()] = min(value, lows.get(hour.date(), value))
        rhmin = min(80.0, max(20.0, sum(lows.values()) / len(lows)))
        # 10 m -> 2 m via the FAO-56 wind profile factor (0.748).
        u2 = min(6.0, max(1.0, sum(winds) / len(winds) * 0.748))
        return rhmin, u2

    def _days_since_planted(self, now: datetime) -> int | None:
        if self.crop == CROP_STATIC:
            return None
        planting = _parse_date(self.opt(CONF_PLANTING_DATE))
        if planting is None:
            return None
        return max(0, (dt_util.as_local(now).date() - planting).days)

    def _credit_rain(self, now: datetime, delta: float) -> None:
        """Credit new rainfall against the deficit, per calendar day.

        The first ``rain_interception_mm`` of each day is written off to surface
        evaporation, and only ``rain_effectiveness`` of the rest reaches the root
        zone (mulch, deep roots and drip all shed gauge rainfall). rain-skip is
        left to use the raw gauge total.
        """
        today = dt_util.as_local(now).date().isoformat()
        if self._rain_day != today:
            self._rain_day = today
            self._rain_accum = 0.0
            self._rain_credited = 0.0
        self._rain_accum += delta
        interception = float(
            self.opt(CONF_RAIN_INTERCEPTION_MM, DEFAULT_RAIN_INTERCEPTION_MM)
        )
        effectiveness = float(
            self.opt(CONF_RAIN_EFFECTIVENESS, DEFAULT_RAIN_EFFECTIVENESS)
        ) / 100
        effective = max(0.0, self._rain_accum - interception) * effectiveness
        self._deficit_mm -= max(0.0, effective - self._rain_credited)
        self._rain_credited = effective

    def _sensor_deficit(self, moisture: float | None) -> float | None:
        """Turn a moisture reading into a deficit: 0 at target, trigger at low."""
        if moisture is None:
            return None
        low = float(self.opt(CONF_MOISTURE_LOW, DEFAULT_MOISTURE_LOW))
        target = float(self.opt(CONF_MOISTURE_TARGET, DEFAULT_MOISTURE_TARGET))
        trigger = float(self.opt(CONF_ET_TRIGGER_MM, DEFAULT_ET_TRIGGER_MM))
        if target <= low:
            return None
        frac = (target - moisture) / (target - low)
        return max(0.0, min(frac, 3.0)) * trigger

    def _interval_ok(self, now: datetime) -> bool:
        min_days = float(self.opt(CONF_MIN_INTERVAL_DAYS, DEFAULT_MIN_INTERVAL_DAYS))
        if self._last_watered is None:
            return True
        return (now - self._last_watered).total_seconds() / 86400 >= min_days

    def _rain_skip(self) -> bool:
        rain = self._num(self.opt(CONF_RAIN_SENSOR))
        if rain is None:
            return False
        return rain >= float(self.opt(CONF_RAIN_SKIP_MM, DEFAULT_RAIN_SKIP_MM))

    def _required_liters(self, mode: str) -> float:
        eff = float(self.opt(CONF_EFFICIENCY, DEFAULT_EFFICIENCY)) / 100 or 1.0
        if self.opt(CONF_DOSING_TYPE) == DOSING_DEPTH:
            mm = (
                self._deficit_mm
                if mode in (MODE_ET, MODE_HYBRID)
                else float(self.opt(CONF_TARGET_MM, 0.0))
            )
            area = float(self.opt(CONF_AREA_M2, 0.0))
            return mm * area / eff
        per_plant = float(self.opt(CONF_LITERS_PER_PLANT, 0.0))
        plants = float(self.opt(CONF_PLANT_COUNT, 1) or 1)
        return per_plant * plants / eff

    def _duration(self, liters: float) -> float:
        flow = float(self.opt(CONF_FLOW_LPM, 0.0))
        if flow <= 0:
            return 0.0
        return round(liters / flow, 1)


def _parse(value: str | None) -> datetime | None:
    return dt_util.parse_datetime(value) if value else None


def _parse_date(value: str | None) -> date | None:
    return dt_util.parse_date(value) if value else None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def growth_stage_kc(
    day: float,
    l_ini: float,
    l_dev: float,
    l_mid: float,
    l_late: float,
    kc_ini: float,
    kc_mid: float,
    kc_end: float,
) -> float:
    """FAO-56 single crop coefficient across the four growth stages (Eq. 66)."""
    day = max(1.0, day)
    dev_end = l_ini + l_dev
    mid_end = dev_end + l_mid
    if day <= l_ini:
        return kc_ini
    if day <= dev_end:
        return kc_ini + (day - l_ini) / l_dev * (kc_mid - kc_ini) if l_dev else kc_mid
    if day <= mid_end:
        return kc_mid
    if day <= mid_end + l_late:
        return kc_mid + (day - mid_end) / l_late * (kc_end - kc_mid) if l_late else kc_end
    return kc_end
