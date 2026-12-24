"""Sensor platform — growth-stage sensors are scoped to growth-stage zones."""

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.soil_smart_irrigation.const import DOMAIN
from custom_components.soil_smart_irrigation.coordinator import SoilIrrigationCoordinator
from custom_components.soil_smart_irrigation.sensor import _applicable


def _coord(hass, **data):
    entry = MockConfigEntry(domain=DOMAIN, data=data)
    entry.add_to_hass(hass)
    return SoilIrrigationCoordinator(hass, entry)


async def test_growth_sensors_only_in_growth_stage(hass):
    static = {d.key for d in _applicable(_coord(hass, crop_preset="static"))}
    assert "kc" not in static and "days_since_planted" not in static

    growth = {d.key for d in _applicable(_coord(hass, crop_preset="tomato"))}
    assert {"kc", "days_since_planted"} <= growth
