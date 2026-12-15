"""Tests for the coordinator's requests to ebusd at startup."""

import json
from unittest.mock import patch

import pytest
from homeassistant.components.mqtt.const import MQTT_CONNECTION_STATE
from homeassistant.helpers.dispatcher import async_dispatcher_send
from pytest_homeassistant.common import MockConfigEntry, async_fire_mqtt_message

from custom_components.ebusd_vaillant.const import CONF_PRIME_VALUES, DOMAIN, NON_ZONE_CIRCUITS
from custom_components.ebusd_vaillant.discovery import discovery_candidate_topics

MQTT_PREFIX = "ebusd"

# Messages nothing requested before discovery read every candidate,
# so their entities went missing after ebusd restarted.
ONLY_REQUESTED_BY_CANDIDATES = [
    "PrEnergySumHc",
    "PrEnergySumHwc",
    "YieldTotal",
    "SolarYieldTotal",
    "HwcSFMode",
]


def _publishes(mqtt_mock) -> list[tuple[str, str]]:
    result = []
    for c in mqtt_mock.async_publish.call_args_list:
        payload = c.args[1]
        result.append((c.args[0], payload.decode() if isinstance(payload, bytes) else payload))
    return result


async def _setup(hass, options: dict | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data={"mqtt_prefix": MQTT_PREFIX}, options=options or {})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def test_candidates_cover_all_discovered_messages():
    topics = discovery_candidate_topics(max_zones=2)
    for name in ONLY_REQUESTED_BY_CANDIDATES:
        assert name in topics
    assert "Z2OpMode" in topics
    assert "Z2Status" in topics and "Z2ActualRoomTempDesired" in topics
    assert "Z3Status" not in topics and "Z3ActualRoomTempDesired" not in topics
    assert "Z3OpMode" not in topics
    assert len(topics) == len(set(topics))


def test_controller_and_heat_generator_candidates():
    basv = discovery_candidate_topics(4, "BASV")
    assert "Z1DayTemp" not in basv and "Z3DayTemp" not in basv
    assert "Z1ManualTemp" in basv and "Z2ActualRoomTempDesired" in basv
    assert "Z1DayTemp" in discovery_candidate_topics(4, "700")
    assert "Z1DayTemp" in discovery_candidate_topics(4, "custom")
    for device in NON_ZONE_CIRCUITS:
        keys = discovery_candidate_topics(4, device)
        assert "Z1DayTemp" not in keys and "Z1OpMode" not in keys
        assert "RunDataStatuscode" in keys and "YieldHcMonth" in keys
        assert {"HwcOpMode", "Hc2MinFlowTempDesired", "Hc2Status", "Hc1CoolingEnabled"} <= set(keys)


async def test_startup_then_basv_discovery(hass, mqtt_mock):
    entry = await _setup(hass)
    initial = _publishes(mqtt_mock)
    assert ("ebusd/hmu/PowerConsumptionHmu/get", "?1") in initial
    assert ("ebusd/700/Z1RoomTemp/get", "?1") in initial
    assert ("ebusd/720/Z3RoomTemp/get", "?1") in initial
    assert ("ebusd/vr_71/Hc2MinFlowTempDesired/get", "?1") in initial
    assert ("ebusd/700/Hc4MinCoolTempDesired/get", "?1") in initial
    assert ("ebusd/700/Z4OpModeCooling/get", "?1") in initial
    assert not any("DayTemp" in t or "/hmu/Z" in t for t, _ in initial)
    assert len(initial) <= 490
    mqtt_mock.async_publish.reset_mock()
    for name, value in (("Z1RoomTemp", 19), ("Z1OpMode", "auto"), ("Z1DayTemp", 20)):
        async_fire_mqtt_message(hass, f"ebusd/basv/{name}", json.dumps({"value": {"value": value}}))
        await hass.async_block_till_done(wait_background_tasks=True)
    calls = _publishes(mqtt_mock)
    assert not any("DayTemp" in topic for topic, _ in calls)
    assert calls.count(("ebusd/basv/Z1ManualTemp/get", "")) == 1
    async_fire_mqtt_message(hass, "ebusd/basv/Z1ManualTemp", '{"value":{"value":21}}')
    await hass.async_block_till_done(wait_background_tasks=True)
    calls = _publishes(mqtt_mock)
    assert ("ebusd/basv/Z1ManualTemp/get", "?1") in calls
    assert not any("DayTemp" in topic for topic, _ in calls)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_mid_sweep_response_stops_blind_probes(hass, mqtt_mock):
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator._primed_topics.clear()
    sent = []

    async def respond(_, topic, payload):
        sent.append((topic, payload))
        if topic.startswith("ebusd/hmu/") and payload == "?1":
            async_fire_mqtt_message(hass, "ebusd/HMU/Example", "{}")
            await hass.async_block_till_done(wait_background_tasks=True)

    with patch("custom_components.ebusd_vaillant.coordinator.mqtt.async_publish", respond):
        await coordinator._discovery_prime(coordinator._primed_topics)
        async_fire_mqtt_message(hass, "ebusd/hmu/Example", "{}")
        await hass.async_block_till_done(wait_background_tasks=True)
    assert len([t for t, p in sent if t.lower().startswith("ebusd/hmu/") and p == "?1"]) == 1
    assert ("ebusd/HMU/HwcOpMode/get", "") in sent
    assert ("ebusd/hmu/HwcOpMode/get", "") not in sent
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("enabled", [True, False])
async def test_zone_readbacks_primed_only_after_discovery(hass, mqtt_mock, enabled):
    entry = await _setup(hass, {CONF_PRIME_VALUES: enabled})
    for name, value in (
        ("Z1RoomTemp", 20),
        ("Z1OpMode", "auto"),
        ("Z1Status", "auto"),
        ("Z1ActualRoomTempDesired", 19),
    ):
        async_fire_mqtt_message(hass, f"ebusd/basv/{name}", json.dumps({"value": {"value": value}}))
        await hass.async_block_till_done(wait_background_tasks=True)
        if name == "Z1OpMode":
            assert ("ebusd/basv/Z1Status/get", "?1") not in _publishes(mqtt_mock)
    calls = _publishes(mqtt_mock)
    for key in ("Z1Status", "Z1ActualRoomTempDesired"):
        assert (("ebusd/basv/" + key + "/get", "") in calls) == enabled
        assert (("ebusd/basv/" + key + "/get", "?1") in calls) == enabled
    assert not any("Timer_" in topic or topic.endswith("/set") for topic, _ in calls)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_first_message_reads_every_candidate_once(hass, mqtt_mock):
    entry = await _setup(hass)
    mqtt_mock.async_publish.reset_mock()

    for _ in range(2):
        async_fire_mqtt_message(
            hass, f"{MQTT_PREFIX}/ctlv2/WaterPressure", json.dumps({"value": {"value": 1.6}})
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    reads = [t for t, p in _publishes(mqtt_mock) if p == "" and t.startswith("ebusd/ctlv2/")]
    for name in ONLY_REQUESTED_BY_CANDIDATES:
        assert f"{MQTT_PREFIX}/ctlv2/{name}/get" in reads
    assert len(reads) == len(set(reads))

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("device", ["global", "broadcast", "scan.08", "Scan.15"])
async def test_meta_devices_are_not_read(hass, mqtt_mock, device):
    entry = await _setup(hass)
    mqtt_mock.async_publish.reset_mock()

    async_fire_mqtt_message(hass, f"{MQTT_PREFIX}/{device}/foo", json.dumps({"value": 1}))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert not _publishes(mqtt_mock)

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_no_reads_when_priming_disabled(hass, mqtt_mock):
    entry = await _setup(hass, {CONF_PRIME_VALUES: False})
    mqtt_mock.async_publish.reset_mock()

    async_fire_mqtt_message(
        hass, f"{MQTT_PREFIX}/basv/WaterPressure", json.dumps({"value": {"value": 1.6}})
    )
    await hass.async_block_till_done(wait_background_tasks=True)

    for value in ("false", "true"):
        async_fire_mqtt_message(hass, "ebusd/global/running", value)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not _publishes(mqtt_mock)

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_prime_once_across_discovery_and_reconnect(hass, mqtt_mock):
    entry = await _setup(hass)
    for key, value in (
        ("Z1RoomTemp", 19),
        ("Z1OpMode", "auto"),
        ("Z1ManualTemp", 20),
        ("Z2RoomTemp", 21),
        ("Z2OpMode", "auto"),
    ):
        async_fire_mqtt_message(hass, f"ebusd/basv/{key}", json.dumps({"value": {"value": value}}))
        await hass.async_block_till_done(wait_background_tasks=True)
    priorities = [topic for topic, payload in _publishes(mqtt_mock) if payload == "?1"]
    assert len(priorities) == len(set(priorities))
    target = ("ebusd/basv/Z1ManualTemp/get", "?1")
    assert target in _publishes(mqtt_mock)
    mqtt_mock.async_publish.reset_mock()
    async_fire_mqtt_message(hass, "ebusd/global/running", "true")
    async_fire_mqtt_message(hass, "ebusd/extra/Unknown/list", "1")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not _publishes(mqtt_mock)
    async_fire_mqtt_message(hass, "ebusd/global/running", "false")
    await hass.async_block_till_done(wait_background_tasks=True)
    for connected in (False, True):
        async_dispatcher_send(hass, MQTT_CONNECTION_STATE, connected)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not _publishes(mqtt_mock)
    for value in ("true", "true"):
        async_fire_mqtt_message(hass, "ebusd/global/running", value)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _publishes(mqtt_mock).count(target) == 1
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_priority_reservation_and_retry(hass, mqtt_mock):
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    topic = "ebusd/basv/Z1ManualTemp"

    async def overlapping_request(*args):
        await coordinator._prime_topic(topic)
        raise RuntimeError("failed publish")

    with patch(
        "custom_components.ebusd_vaillant.coordinator.mqtt.async_publish", overlapping_request
    ):
        assert not await coordinator._prime_topic(topic)
    await coordinator._prime_topic(topic)
    assert _publishes(mqtt_mock).count((topic + "/get", "?1")) == 1
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_mqtt_reconnect_before_discovery(hass, mqtt_mock):
    entry = await _setup(hass)
    initial = _publishes(mqtt_mock)
    mqtt_mock.async_publish.reset_mock()
    for connected in (False, True, True):
        async_dispatcher_send(hass, MQTT_CONNECTION_STATE, connected)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert _publishes(mqtt_mock) == initial
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_reconnect_after_partial_discovery(hass, mqtt_mock):
    with patch(
        "custom_components.ebusd_vaillant.coordinator.mqtt.is_connected", return_value=False
    ):
        entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    assert not _publishes(mqtt_mock)
    async_fire_mqtt_message(hass, "ebusd/basv/Z1RoomTemp", '{"value":{"value":19}}')
    await hass.async_block_till_done(wait_background_tasks=True)
    mqtt_mock.async_publish.reset_mock()
    coordinator._connection_changed(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert ("ebusd/720/Z3RoomTemp/get", "?1") in _publishes(mqtt_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    mqtt_mock.async_publish.reset_mock()
    coordinator._connection_changed(False)
    coordinator._connection_changed(True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not _publishes(mqtt_mock)


async def test_late_failure_keeps_new_reservation(hass, mqtt_mock):
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    topic = "ebusd/basv/Z1ManualTemp"

    async def reconnect(_, requested, payload):
        if requested != topic + "/get":
            return
        coordinator._connection_changed(False)
        coordinator._connection_changed(True)
        coordinator._primed_topics.add(topic)
        raise RuntimeError("old connection")

    with patch("custom_components.ebusd_vaillant.coordinator.mqtt.async_publish", reconnect):
        assert not await coordinator._prime_topic(topic)
    assert topic in coordinator._primed_topics
    await hass.async_block_till_done(wait_background_tasks=True)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_partial_failure_does_not_abort_discovery(hass, mqtt_mock):
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator._primed_topics.clear()
    sent = []

    async def publish(_, topic, payload):
        sent.append(topic)
        if len(sent) == 1:
            raise RuntimeError("publish failed")

    with patch("custom_components.ebusd_vaillant.coordinator.mqtt.async_publish", publish):
        await coordinator._discovery_prime(coordinator._primed_topics)
        assert len(sent) > 1
        assert not coordinator._discovery_done
        before = len(sent)
        await coordinator._discovery_prime(coordinator._primed_topics)
        assert sent[before:] == [sent[0]]
        assert coordinator._discovery_done
    await hass.config_entries.async_unload(entry.entry_id)


async def test_old_sweep_cannot_finish_replacement(hass, mqtt_mock):
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    coordinator._primed_topics.clear()
    coordinator._discovery_done = False
    old = coordinator._primed_topics
    calls = []

    async def publish(_, topic, payload):
        calls.append(topic)
        if coordinator._primed_topics is old:
            coordinator._connection_changed(False)
            coordinator._connection_changed(True)
        elif topic == calls[0]:
            raise RuntimeError("replacement sweep missed first topic")

    with patch("custom_components.ebusd_vaillant.coordinator.mqtt.async_publish", publish):
        await coordinator._discovery_prime(coordinator._primed_topics)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert calls.count(calls[0]) == 2
    assert len(calls) == len(set(calls)) + 1
    assert not coordinator._discovery_done
    assert not coordinator._bg_tasks
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("stale_first", [True, False])
async def test_superseded_sweep_cannot_start_on_new_connection(hass, mqtt_mock, stale_first):
    entry = await _setup(hass)
    coordinator = hass.data[DOMAIN][entry.entry_id]
    mqtt_mock.async_publish.reset_mock()
    pending = []
    with patch.object(coordinator, "_schedule_task", lambda coro, _: pending.append(coro)):
        for connected in (False, True, False, True):
            coordinator._connection_changed(connected)
    stale, current = pending
    coordinator._discovery_done = False
    for sweep in (stale, current) if stale_first else (current, stale):
        mqtt_mock.async_publish.reset_mock()
        before = coordinator._discovery_done
        await sweep
        if sweep is stale:
            assert not _publishes(mqtt_mock)
            assert coordinator._discovery_done == before
        else:
            assert _publishes(mqtt_mock)
            assert coordinator._discovery_done
    await hass.config_entries.async_unload(entry.entry_id)
