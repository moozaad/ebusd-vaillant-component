"""Zone readbacks and passive heating / DHW time programs."""

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message

from custom_components.ebusd_vaillant.const import CONF_COOLING, COOLING_DISABLED, DOMAIN
from custom_components.ebusd_vaillant.time_program import DAYS, evaluate, weekly_schedule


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


async def test_status_before_discovery_and_after_cancellation(hass, entry, mqtt_client_mock):
    await send(
        hass,
        Z1Status="auto",
        Z1ActualRoomTempDesired=19,
        Z1ManualTemp=20.5,
        Z1RoomTemp=19,
        Z1OpMode="auto",
        Z2RoomTemp=20,
        Z2OpMode="auto",
    )
    await send(hass, Z1QuickVetoDuration=3, Z2QuickVetoDuration=2.5)
    await send(
        hass,
        Z1QuickVetoEndDate="13.12.2099",
        Z1QuickVetoEndTime="14:59:00",
        Z1ManualTemp=20.5,
        Z1OpMode="auto",
        Z2Status="veto",
    )
    zone = find(hass, "climate", "zone_1")
    assert zone.attributes["temperature"] == 19
    assert zone.attributes["preset_mode"] == "none"
    assert find(hass, "switch", "zone_1_quick_veto").state == "off"
    assert find(hass, "switch", "zone_2_quick_veto").state == "on"
    assert find(hass, "climate", "zone_2").attributes["preset_mode"] == "boost"

    await send(hass, Z1Status="veto", Z1ActualRoomTempDesired=21.5)
    assert find(hass, "switch", "zone_1_quick_veto").state == "on"
    assert find(hass, "climate", "zone_1").attributes["temperature"] == 21.5
    await send(hass, Z1Status="holidayaway", Z1ActualRoomTempDesired=15)
    assert find(hass, "switch", "zone_1_away_mode").state == "on"
    assert find(hass, "switch", "zone_1_quick_veto").state == "off"
    assert find(hass, "climate", "zone_1").attributes["preset_mode"] == "away"
    await send(hass, Z1Status="ventilation", Z1ActualRoomTempDesired=0)
    zone = find(hass, "climate", "zone_1")
    assert zone.attributes["zone_status"] == "ventilation"
    assert zone.attributes["hvac_action"] == "idle"
    assert zone.attributes.get("temperature") is None
    assert zone.attributes["preset_mode"] == "none"
    assert find(hass, "switch", "zone_1_away_mode").state == "off"
    await send(hass, Z1Status="auto", Z1ActualRoomTempDesired=19, Z1ManualTemp=22)
    assert find(hass, "climate", "zone_1").attributes["temperature"] == 19
    assert not any(c.args[0].endswith("/set") for c in mqtt_client_mock.publish.call_args_list)


async def test_zone_status_observers(hass, entry):
    coordinator = hass.data[DOMAIN][entry.entry_id]
    seen = []
    cancel = coordinator.observe("basv", ("Z1Status",), lambda: seen.append(True))
    await send(
        hass,
        Z1StatusExtra="auto",
        Z1OpMode="auto",
        Z1RoomTemp=19,
        Z1QuickVetoDuration=3,
        Z1Timer_Timeslots=counts(*[0] * 7),
    )
    assert not seen
    await send(
        hass,
        Z1Status="off",
        Z1OpMode="auto",
        Z1QuickVetoEndDate="01.01.2099",
        Z1QuickVetoEndTime="12:00:00",
    )
    assert find(hass, "climate", "zone_1").attributes["hvac_action"] == "idle"
    cancel()
    cancel()
    for status in ("party", "onedayaway", "onedayathome", "holidayathome"):
        await send(hass, Z1Status=status)
        attrs = find(hass, "climate", "zone_1").attributes
        assert attrs["zone_status"] == status and attrs["preset_mode"] == "none"
        assert find(hass, "switch", "zone_1_quick_veto").state == "off"
    assert seen == [True]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not coordinator._observers


@pytest.mark.parametrize("legacy_first", [True, False])
async def test_basv_manual_target_supersedes_day_temp(hass, entry, legacy_first):
    await send(hass, Z1RoomTemp=20, Z1OpMode="manual")
    if legacy_first:
        await send(hass, Z1DayTemp=17)
    await send(hass, Z1ManualTemp=21)
    await send(hass, Z1DayTemp=18)
    assert find(hass, "climate", "zone_1").attributes["temperature"] == 21
    await send(hass, Z1ManualTemp=22)
    assert find(hass, "climate", "zone_1").attributes["temperature"] == 22


async def test_readback_only_and_legacy_fallback(hass, entry, mqtt_client_mock):
    await send(
        hass,
        Z1RoomTemp=20,
        Z1OpMode="auto",
        Z1ActualRoomTempDesired=18,
        Z1QuickVetoTemp=21,
        Z2RoomTemp=21,
        Z2OpMode="auto",
        Z2DayTemp=20,
    )
    await send(
        hass,
        Z1QuickVetoEndDate="01.01.2099",
        Z1QuickVetoEndTime="12:00:00",
        Z2DayTemp=22,
        Z2ActualRoomTempDesired="nan",
    )
    attrs = find(hass, "climate", "zone_1").attributes
    assert "temperature" not in attrs
    assert attrs["effective_target_celsius"] == 18
    assert attrs["preset_mode"] == "boost"
    assert find(hass, "switch", "zone_1_quick_veto").state == "on"
    assert find(hass, "climate", "zone_2").attributes["temperature"] == 22
    await send(hass, Z1Status="auto", Z2ActualRoomTempDesired=18)
    assert find(hass, "switch", "zone_1_quick_veto").state == "off"
    zone = find(hass, "climate", "zone_2")
    assert zone.attributes["temperature"] == 18
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": zone.entity_id, "temperature": 21},
        blocking=True,
    )
    writes = {
        c.args[0] for c in mqtt_client_mock.publish.call_args_list if c.args[0].endswith("/set")
    }
    assert writes == {"ebusd/basv/Z2QuickVetoTemp/set", "ebusd/basv/Z2QuickVetoDuration/set"}


def counts(*values):
    return {f"slotcount_{i}" if i else "slotcount": {"value": v} for i, v in enumerate(values)}


def slot(start, end, temp=None):
    return {"htm_1": {"value": end}, "htm": {"value": start}, "slottemp": {"value": temp}}


async def test_passive_schedules_arrive_in_either_order(hass, entry, mqtt_client_mock):
    await send(hass, Z1RoomTemp=19, Z1OpMode="auto", HwcTempDesired=50, HwcOpMode="auto")
    await send(hass, Z2Timer_Timeslots=counts(*[1] * 7), Z2RoomTemp=20, Z2OpMode="auto")
    await send(
        hass,
        Z1Timer_Timeslots=counts(*[1] * 7),
        HwcTimer_Timeframes=counts(*[1] * 7),
        CcTimer_Timeslots=counts(*[0] * 7),
    )
    assert len(hass.states.async_all("sensor")) == 3
    assert find(hass, "sensor", "zone_1_time_program").state == "unknown"
    for day in DAYS:
        await send(
            hass,
            **{
                f"Z1Timer_{day}0": slot("07:00", "22:00", 19),
                f"Z2Timer_{day}0": slot("08:00", "22:00", 20),
                f"HwcTimer_{day}0": slot("02:00", "05:30"),
            },
        )
    for zone, target in ((1, 19), (2, 20)):
        sensor = find(hass, "sensor", f"zone_{zone}_time_program")
        assert sensor.attributes["schedule"]["sunday"][0]["temperature"] == target
        assert sensor.attributes["next_change"]
    water = find(hass, "sensor", "hot_water_time_program")
    assert water.attributes["schedule"]["monday"] == [{"start": "02:00", "end": "05:30"}]
    await send(hass, Z1Timer_Timeslots=counts(*[0] * 7), Z2Timer_Timeslots=counts(*[2] * 7))
    assert find(hass, "sensor", "zone_1_time_program").state == "inactive"
    assert find(hass, "sensor", "zone_2_time_program").state == "unknown"
    assert not any("Timer_" in c.args[0] for c in mqtt_client_mock.publish.call_args_list)


async def test_three_periods_with_gaps_and_reduced_counts(hass, entry, mqtt_client_mock):
    await send(
        hass,
        Z1RoomTemp=19,
        Z1OpMode="auto",
        Z2RoomTemp=20,
        Z2OpMode="auto",
        HwcTempDesired=50,
        HwcOpMode="auto",
    )
    for prefix, suffix in (("Z1", "zone_1"), ("Z2", "zone_2"), ("Hwc", "hot_water")):
        timer = f"{prefix}Timer_"
        periods = [
            slot("06:00", "09:00", 19.5),
            slot("12:00", "14:00", 21),
            slot("17:00", "22:00", 20.5),
        ]
        if prefix == "Hwc":
            for period in periods:
                period.pop("slottemp")
        await send(
            hass,
            **{
                timer + "Monday2": periods[2],
                timer + "Monday0": periods[0],
                timer + "Timeslots": counts(3, 0, 0, 0, 0, 0, 0),
            },
        )
        entity = find(hass, "sensor", suffix + "_time_program").entity_id
        assert hass.states.get(entity).attributes["schedule"]["monday"] is None
        await send(hass, **{timer + "Monday1": periods[1]})
        schedule = hass.states.get(entity).attributes["schedule"]
        assert len(schedule["monday"]) == 3
        now = datetime(2026, 12, 14, 14, tzinfo=ZoneInfo("Europe/London"))
        assert evaluate(schedule, now) == ("inactive", None, "2026-12-14T17:00:00+00:00")
        state, current, change = evaluate(schedule, now.replace(hour=17))
        assert state == "active" and change == "2026-12-14T22:00:00+00:00"
        assert current.get("temperature") == (None if prefix == "Hwc" else 20.5)
        await send(hass, **{timer + "Timeslots": counts(1, 0, 0, 0, 0, 0, 0)})
        assert hass.states.get(entity).attributes["schedule"]["monday"] == schedule["monday"][:1]
        await send(hass, **{timer + "Timeslots": counts(3, 0, 0, 0, 0, 0, 0)})
        assert hass.states.get(entity).attributes["schedule"]["monday"] is None
        await send(hass, **{timer + "Monday1": periods[1], timer + "Monday2": periods[2]})
        assert hass.states.get(entity).attributes["schedule"] == schedule
    assert not any("Timer_" in c.args[0] for c in mqtt_client_mock.publish.call_args_list)


async def test_timer_alias_and_repeated_count(hass, entry):
    await send(hass, Z1RoomTemp=19, Z1OpMode="auto", Z1Timer_Timeslots=counts(*[0] * 7))

    def monday():
        return find(hass, "sensor", "zone_1_time_program").attributes["schedule"]["monday"]

    one = counts(1, 0, 0, 0, 0, 0, 0)
    await send(hass, Z1Timer_Timeframes=one, Z1Timer_Monday0=slot("06:00", "08:00", 19))
    assert len(monday()) == 1
    async_fire_mqtt_message(
        hass, "ebusd/basv/Z1Timer_Timeslots", json.dumps(counts(*[0] * 7)), retain=True
    )
    await hass.async_block_till_done()
    assert len(monday()) == 1
    await send(hass, Z1Timer_Monday1=slot("12:00", "14:00", 21))
    await send(hass, Z1Timer_Timeframes=one)
    await send(hass, Z1Timer_Timeframes=counts(2, 0, 0, 0, 0, 0, 0))
    assert monday() is None
    await send(hass, Z1Timer_Monday1=slot("12:00", "14:00", 21))
    assert len(monday()) == 2
    await send(hass, Z1Timer_Timeslots=counts(*[0] * 7))
    assert monday() == []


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
    schedule = {d.lower(): [] for d in DAYS}
    schedule["sunday"] = [{"start": start, "end": end}]
    actual, _, boundary = evaluate(schedule, now)
    assert (actual, boundary) == (state, change)
    assert datetime.fromisoformat(boundary).timestamp() > now.timestamp()


def test_schedule_boundaries_and_missing_data():
    now = datetime(2026, 12, 13, 22, 0, tzinfo=ZoneInfo("Europe/London"))
    msgs = {
        "Z1Timer_Timeframes": counts(0, 0, 0, 0, 0, 0, 2),
        "Z1Timer_Sunday0": slot("07:00", "22:00", 19),
        "Z1Timer_Sunday1": slot("22:00", "24:00", 15),
    }
    schedule = weekly_schedule(msgs, "Z1Timer_Timeframes")
    assert evaluate(schedule, now) == (
        "active",
        {"start": "22:00", "end": "24:00", "temperature": 15},
        "2026-12-14T00:00:00+00:00",
    )
    assert evaluate(schedule, now.replace(hour=6))[2] == "2026-12-13T07:00:00+00:00"
    for bad in [
        None,
        slot("22:75", "24:00", 15),
        slot("21:00", "23:00", 15),
        slot("22:00", "23:00", "nan"),
    ]:
        msgs["Z1Timer_Sunday1"] = bad
        assert evaluate(weekly_schedule(msgs, "Z1Timer_Timeframes"), now) == (None, None, None)
