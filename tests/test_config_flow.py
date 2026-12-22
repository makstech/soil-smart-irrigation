"""Config flow, focused on the growth-stage branch."""

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType

from custom_components.soil_smart_irrigation.const import DOMAIN


async def _advance(hass, flow_id, user_input):
    return await hass.config_entries.flow.async_configure(flow_id, user_input)


@pytest.mark.parametrize(("et_source", "climate"), [("auto", True), ("sensor", False)])
async def test_growth_stage_flow(hass, et_source, climate):
    start = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    shaped = await _advance(
        hass,
        start["flow_id"],
        {"name": "Veg bed", "plant_type": "vegetables", "mode": "et", "dosing_type": "volume"},
    )
    assert shaped["step_id"] == "settings"

    unpicked = await _advance(hass, start["flow_id"], {"flow_lpm": 7, "advanced": {}})
    assert unpicked["errors"] == {"crop_preset": "crop_required"}

    settled = await _advance(
        hass,
        start["flow_id"],
        {"crop_preset": "tomato", "flow_lpm": 10, "advanced": {"et_source": et_source}},
    )
    assert settled["step_id"] == "growth"  # growth branch taken

    done = await _advance(hass, start["flow_id"], {"planting_date": "2026-05-01"})
    assert done["type"] == FlowResultType.CREATE_ENTRY
    assert done["data"]["crop_preset"] == "tomato"
    assert done["data"]["planting_date"] == "2026-05-01"
    assert done["data"]["kc_climate_adjust"] is climate


async def test_static_flow_skips_growth(hass):
    start = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await _advance(
        hass,
        start["flow_id"],
        {"name": "Veg", "plant_type": "vegetables", "mode": "et", "dosing_type": "volume"},
    )
    done = await _advance(
        hass, start["flow_id"], {"crop_preset": "static", "flow_lpm": 10, "advanced": {}}
    )
    assert done["type"] == FlowResultType.CREATE_ENTRY  # static crop -> no growth step
