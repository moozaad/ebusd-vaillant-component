"""Zone readbacks and passive heating / DHW time programs."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message

from custom_components.ebusd_vaillant.const import CONF_COOLING, COOLING_DISABLED, DOMAIN
from custom_components.ebusd_vaillant.time_program import DAY_KEYS, next_change, slot_at


@pytest.fixture
async def entry(hass, mqtt_mock):
    entry = MockConfigEntry(
        domain=DOMAIN, data={"mqtt_prefix": "ebusd"}, options={CONF_COOLING: COOLING_DISABLED}
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def send(hass, **messages):
    for name, value in messages.items():
        if not isinstance(value, dict):
            value = {"value": {"value": value}}
        async_fire_mqtt_message(hass, f"ebusd/basv/{name}", json.dumps(value))
    await hass.async_block_till_done()


def find(hass, domain, suffix):
    (state,) = [s for s in hass.states.async_all(domain) if s.entity_id.endswith(suffix)]
    return state


@pytest.mark.parametrize("legacy_first", [True, False])
@pytest.mark.parametrize("name", ["Z1ManualTemp", "z1HeatingRoomTempDesiredManualControlled"])
async def test_basv_manual_target_supersedes_day_temp(hass, entry, legacy_first, name):
    await send(hass, Z1RoomTemp=20, Z1OpMode="auto")
    if legacy_first:
        await send(hass, Z1DayTemp=17)
    await send(hass, **{name: 21})
    await send(hass, Z1DayTemp=18)
    assert find(hass, "climate", "zone_1").attributes["temperature"] == 21
    await send(hass, **{name: 22})
    assert find(hass, "climate", "zone_1").attributes["temperature"] == 22


def counts(*values):
    return {f"slotcount_{i}" if i else "slotcount": {"value": v} for i, v in enumerate(values)}


def slot(start, end, temp=None):
    return {"htm_1": {"value": end}, "htm": {"value": start}, "slottemp": {"value": temp}}


@pytest.mark.parametrize(
    ("month", "day", "hour", "fold", "start", "end", "state", "change"),
    [
        (3, 29, 0, 0, "01:30", "03:00", "inactive", "2026-03-29T02:00:00+01:00"),
        (3, 29, 0, 0, "01:15", "01:45", "inactive", "2026-04-05T01:15:00+01:00"),
        (3, 29, 0, 0, "00:00", "01:30", "active", "2026-03-29T02:00:00+01:00"),
        (10, 25, 1, 0, "01:30", "03:00", "inactive", "2026-10-25T01:30:00+01:00"),
        (10, 25, 1, 1, "01:30", "03:00", "inactive", "2026-10-25T01:30:00+00:00"),
        (10, 25, 1, 1, "00:30", "01:30", "active", "2026-10-25T01:30:00+00:00"),
        (10, 25, 1, 0, "01:10", "02:30", "active", "2026-10-25T01:00:00+00:00"),
    ],
)
def test_clock_changes(month, day, hour, fold, start, end, state, change):
    now = datetime(2026, month, day, hour, 15, tzinfo=ZoneInfo("Europe/London"), fold=fold)
    schedule = {d.lower(): [] for d in DAY_KEYS}
    schedule["sunday"] = [{"start": start, "end": end}]
    assert bool(slot_at(schedule, now)) == (state == "active")
    assert next_change(schedule, now).isoformat() == change


async def test_passive_basv_schedules(hass, entry, mqtt_mock):
    from homeassistant.helpers import entity_registry as er

    from .test_time_program import _settle

    await send(hass, Z1RoomTemp=19, Z1OpMode="auto", HwcTempDesired=50, HwcOpMode="auto")
    await send(
        hass,
        Z1Timer_Monday0=slot("06:00", "09:00", 20),
        HwcTimer_Timeframes=counts(1, 0, 0, 0, 0, 0, 0),
    )
    await send(
        hass, Z1Timer_Timeslots=counts(1, 0, 0, 0, 0, 0, 0), HwcTimer_Monday0=slot("12:00", "13:00")
    )
    await _settle(hass)
    reg = er.async_get(hass)
    zone = reg.async_get_entity_id("sensor", DOMAIN, "ebusd_basv_zone1_time_program")
    dhw = reg.async_get_entity_id("sensor", DOMAIN, "ebusd_basv_hwc_time_program")
    assert hass.states.get(zone).attributes["schedule"]["monday"][0]["temperature"] == 20
    assert hass.states.get(dhw).attributes["schedule"]["monday"][0]["start"] == "12:00"
    await send(hass, Z1Timer_Timeframes=counts(0, 0, 0, 0, 0, 0, 0))
    await _settle(hass)
    assert hass.states.get(zone).state == "inactive"
    await send(hass, Z1Timer_Timeframes=counts(1, 0, 0, 0, 0, 0, 0))
    await _settle(hass)
    assert hass.states.get(zone).state == "unknown"
    assert not any(
        "/basv/" in c.args[0] and "Timer_" in c.args[0]
        for c in mqtt_mock.async_publish.call_args_list
    )
    assert not hass.states.async_all("calendar")


async def test_live_timer_alias_precedes_retained_before_discovery(hass, entry):
    from homeassistant.helpers import entity_registry as er

    from .test_time_program import _settle

    await send(
        hass,
        Z1Timer_Timeslots=counts(1, 0, 0, 0, 0, 0, 0),
        Z1Timer_Monday0=slot("06:00", "08:00", 19),
    )
    async_fire_mqtt_message(
        hass, "ebusd/basv/Z1Timer_Timeframes", json.dumps(counts(*[0] * 7)), retain=True
    )
    await send(hass, Z1RoomTemp=19, Z1OpMode="auto")
    await _settle(hass)
    entity = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, "ebusd_basv_zone1_time_program"
    )
    assert hass.states.get(entity).attributes["schedule"]["monday"][0]["temperature"] == 19
    await send(hass, Z1Timer_Monday1=slot("12:00", "13:00", 20))
    await send(hass, Z1Timer_Timeslots=counts(1, 0, 0, 0, 0, 0, 0))
    await send(hass, Z1Timer_Timeframes=counts(2, 0, 0, 0, 0, 0, 0))
    await _settle(hass)
    assert hass.states.get(entity).state == "unknown"


@pytest.mark.parametrize(
    "bad", [slot("22:75", "24:00", 15), slot("21:00", "23:00", 15), slot("22:00", "23:00", "nan")]
)
def test_invalid_passive_period(bad):
    from custom_components.ebusd_vaillant.time_program import build_schedule, valid_broadcast

    totals = [2, 0, 0, 0, 0, 0, 0]
    schedule = build_schedule(totals, {"monday": [slot("07:00", "22:00", 19), bad]})
    assert not valid_broadcast(schedule, totals, True)


def test_passive_timer_arrays():
    from custom_components.ebusd_vaillant.time_program import parse_slot, parse_slot_counts

    assert parse_slot_counts([1, 0, 0, 0, 0, 0, 0]) == [1, 0, 0, 0, 0, 0, 0]
    assert parse_slot(["06:00", "08:00", 19]) == {
        "start": "06:00",
        "end": "08:00",
        "temperature": 19,
    }
