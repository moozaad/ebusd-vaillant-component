"""Persistent MQTT listener that discovers ebusd entities as topics appear."""

from __future__ import annotations

import json
import logging
import re
from asyncio import CancelledError, Task
from collections.abc import Callable
from typing import Any

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import (
    _DISCOVERY_TOPICS_COOLING,
    _DISCOVERY_TOPICS_HC,
    _DISCOVERY_TOPICS_HWC,
    _DISCOVERY_TOPICS_PRESSURE,
    _DISCOVERY_TOPICS_SENSORS,
    _DISCOVERY_TOPICS_ZONE,
    _DISCOVERY_TOPICS_ZONE_COOLING,
    _DISCOVERY_TOPICS_ZONE_SENSORS,
    CONF_COOLING,
    CONF_MAX_ZONES,
    CONF_PRIME_VALUES,
    CONF_ZONES_WITH_TEMP_ONLY,
    DEFAULT_COOLING,
    DEFAULT_MANUFACTURER,
    DEFAULT_MAX_ZONES,
    DEFAULT_PRIME_VALUES,
    DEFAULT_ZONES_WITH_TEMP_ONLY,
    DISCOVERY_DEVICE_NAMES,
    META_DEVICE_NAMES,
    NON_ZONE_CIRCUITS,
)
from .discovery import (
    DiscoveredClimate,
    DiscoveredCoolTempLimit,
    DiscoveredFlowTempRange,
    DiscoveredSensor,
    DiscoveredWaterHeater,
    TopicConfig,
    _analyze,
    _get,
    _infer_field,
    discover_manufacturer,
    discovery_candidate_topics,
)
from .time_program import discard_removed_slots

_LOGGER = logging.getLogger(__name__)

DiscoveredEntity = DiscoveredClimate | DiscoveredWaterHeater | DiscoveredSensor


def _entity_sig(e: DiscoveredClimate | DiscoveredWaterHeater | DiscoveredSensor) -> tuple:
    """Return a signature tuple that changes when an entity gains new topic configuration."""
    if isinstance(e, DiscoveredClimate):
        return (
            e.name,
            e.timer is not None,
            e.zone_readbacks,
            e.has_quick_veto,
            e.target_temperature.read_topic if e.target_temperature else None,
            e.target_temperature_high.read_topic if e.target_temperature_high else None,
            e.target_temperature_low.read_topic if e.target_temperature_low else None,
            e.holiday_start_time is not None,
            e.holiday_end_time is not None,
            e.run_data_status is not None,
            e.hc_status is not None,
            e.mode_cooling is not None,
            e.cooling_start is not None,
            e.cooling_end is not None,
            e.cooling,
        )
    if isinstance(e, DiscoveredWaterHeater):
        return (
            e.name,
            e.timer is not None,
            e.holiday_start is not None,
            e.holiday_end is not None,
            e.holiday_start_time is not None,
            e.holiday_end_time is not None,
            e.sf_mode is not None,
        )
    return (e.name,)


Listener = Callable[[list[DiscoveredEntity]], None]


class EbusdCoordinator:
    """Subscribes to ebusd/# and notifies listeners whenever new entities are discovered."""

    def __init__(
        self, hass: HomeAssistant, prefix: str, display_name: str, entry: ConfigEntry
    ) -> None:
        self._hass = hass
        self._prefix = prefix
        self._display_name = display_name
        self._entry = entry
        self._by_device: dict[str, dict[str, Any]] = {}
        self._listeners: list[Listener] = []
        self._observers: list[Callable[[str, str], None]] = []
        self._live_timers: set[tuple[str, str]] = set()
        self._known_entity_sigs: frozenset[tuple] = frozenset()
        self._unsub: Callable | None = None
        self._bg_tasks: set[Task] = set()
        self._stopping: bool = False
        self._candidates_read_devices: set[str] = set()
        self._primed_topics: set[str] = set()
        self._mqtt_connected = False
        self._running = True
        self._discovery_done = False

    async def async_start(self) -> None:
        self._unsub = await mqtt.async_subscribe(
            self._hass, f"{self._prefix}/#", self._handle_message
        )
        _LOGGER.debug("ebusd coordinator: listening on %s/#", self._prefix)
        if self._entry.options.get(CONF_PRIME_VALUES, DEFAULT_PRIME_VALUES):
            self._entry.async_on_unload(
                mqtt.async_subscribe_connection_status(self._hass, self._connection_changed)
            )
            self._connection_changed(mqtt.is_connected(self._hass))

    def _discovery_topics(self, device: str, max_zones: int) -> list[str]:
        """Return the minimal discovery topics for one ebusd device."""
        patterns = [*_DISCOVERY_TOPICS_HWC, *_DISCOVERY_TOPICS_PRESSURE, *_DISCOVERY_TOPICS_SENSORS]
        patterns.extend(_DISCOVERY_TOPICS_COOLING)
        for n in range(1, max_zones + 1):
            patterns.extend(key.format(n=n) for key in _DISCOVERY_TOPICS_HC)
            if device.lower() not in NON_ZONE_CIRCUITS:
                for group in (
                    _DISCOVERY_TOPICS_ZONE,
                    _DISCOVERY_TOPICS_ZONE_SENSORS,
                    _DISCOVERY_TOPICS_ZONE_COOLING,
                ):
                    patterns.extend(key.format(n=n) for key in group)
        return [f"{self._prefix}/{device}/{name}" for name in patterns]

    async def _read_candidates(self, device: str) -> None:
        """Ask ebusd once for every message discovery can use on *device*.

        Empty payloads leave poll priorities unchanged. Discovered entities
        get their priority from _prime_values() afterwards.
        """
        max_zones = self._entry.options.get(CONF_MAX_ZONES, DEFAULT_MAX_ZONES)
        topics = discovery_candidate_topics(max_zones, device)
        _LOGGER.debug("Reading %d discovery candidates for %s", len(topics), device)
        for name in topics:
            if self._stopping:
                return
            await mqtt.async_publish(self._hass, f"{self._prefix}/{device}/{name}/get", "")

    async def _discovery_prime(self, primed: set[str]) -> None:
        """Probe common names first. Expand discovery when a circuit responds."""
        max_zones = self._entry.options.get(CONF_MAX_ZONES, DEFAULT_MAX_ZONES)
        if primed is not self._primed_topics or not self._online:
            return
        self._discovery_done = False
        complete = True
        for device in DISCOVERY_DEVICE_NAMES:
            for topic in self._discovery_topics(device, max_zones):
                if primed is not self._primed_topics or not self._online:
                    return
                # A response during this loop starts the candidate sweep.
                if device in self._candidates_read_devices:
                    break
                if not await self._prime_topic(topic):
                    complete = False
        if primed is self._primed_topics:
            self._discovery_done = complete and self._online

    def async_stop(self) -> None:
        self._stopping = True
        if self._unsub:
            self._unsub()
            self._unsub = None
        for task in self._bg_tasks:
            task.cancel()
        self._bg_tasks.clear()

    def _schedule_task(self, coro, name: str) -> None:
        task = self._hass.async_create_background_task(coro, name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    @property
    def manufacturer(self) -> str:
        """Return the discovered manufacturer name, or the default fallback."""
        return discover_manufacturer(self._by_device) or DEFAULT_MANUFACTURER

    @property
    def mqtt_values(self) -> dict[str, dict[str, Any]]:
        return dict(self._by_device)

    def get_current_value(self, topic_cfg: TopicConfig) -> Any:
        """Return the cached value for a topic config, or None if not yet received."""
        parts = topic_cfg.read_topic.split("/")
        if len(parts) < 3:
            return None
        device, msg = parts[1], parts[2]
        payload = self._by_device.get(device, {}).get(msg)
        return _get(payload, topic_cfg.field)

    def observe(
        self,
        device: str,
        names: tuple[str, ...],
        notify: Callable[[], None],
        *,
        prefix: bool = False,
    ) -> Callable[[], None]:
        """Watch exact message names, or a timer family when explicitly requested."""

        def observe_message(source: str, name: str) -> None:
            if source == device and (name.startswith(names) if prefix else name in names):
                notify()

        def unsubscribe() -> None:
            if observe_message in self._observers:
                self._observers.remove(observe_message)

        self._observers.append(observe_message)
        return unsubscribe

    def zone_value(self, config: DiscoveredClimate, field: str) -> Any:
        payload = self._by_device.get(config.device_id, {}).get(f"Z{config.zone}{field}")
        return _get(payload, _infer_field(payload))

    def zone_status(self, config: DiscoveredClimate) -> str | None:
        """Only recognised zone states override legacy date-based detection."""
        value = str(self.zone_value(config, "Status")).lower()
        if value in {
            "auto",
            "veto",
            "ventilation",
            "holidayaway",
            "load",
            "off",
            "party",
            "onedayaway",
            "onedayathome",
            "holidayathome",
        }:
            return value
        return None

    def _entities(self) -> list[DiscoveredEntity]:
        return _analyze(
            self._by_device,
            self._prefix,
            self._display_name,
            max_zones=self._entry.options.get(CONF_MAX_ZONES, DEFAULT_MAX_ZONES),
            zones_with_temp_only=self._entry.options.get(
                CONF_ZONES_WITH_TEMP_ONLY, DEFAULT_ZONES_WITH_TEMP_ONLY
            ),
            cooling_mode=self._entry.options.get(CONF_COOLING, DEFAULT_COOLING),
        )

    def add_listener(self, listener: Listener) -> None:
        """Register a listener. Fires immediately with current state, then on each new discovery."""
        self._listeners.append(listener)
        entities = self._entities()
        if entities:
            listener(entities)
            if self._entry.options.get(CONF_PRIME_VALUES, DEFAULT_PRIME_VALUES):
                self._schedule_task(
                    self._prime_values(entities, self._primed_topics), "ebusd prime values"
                )

    def _collect_read_topics(self, entities: list[DiscoveredEntity]) -> set[str]:
        """Collect all unique read topics from discovered entities."""
        topics: set[str] = set()
        for entity in entities:
            if isinstance(entity, DiscoveredSensor):
                topics.add(entity.topic.read_topic)
                continue
            if isinstance(entity, DiscoveredWaterHeater):
                topic_attrs = [
                    entity.mode,
                    entity.target_temperature,
                    entity.current_temperature,
                    entity.sf_mode,
                    entity.holiday_start,
                    entity.holiday_end,
                    entity.holiday_start_time,
                    entity.holiday_end_time,
                ]
            elif isinstance(entity, DiscoveredFlowTempRange):
                topic_attrs = [
                    entity.min_flow_temp,
                    entity.max_flow_temp,
                    entity.current_flow_temp,
                    entity.run_data_status,
                ]
            elif isinstance(entity, DiscoveredCoolTempLimit):
                topic_attrs = [
                    entity.cool_temp,
                    entity.run_data_status,
                ]
            else:  # DiscoveredClimate
                topics.update(entity.zone_readbacks)
                topic_attrs = [
                    entity.mode,
                    entity.current_temperature,
                    entity.target_temperature,
                    entity.target_temperature_high,
                    entity.target_temperature_low,
                    entity.holiday_start,
                    entity.holiday_end,
                    entity.holiday_start_time,
                    entity.holiday_end_time,
                    entity.quick_veto_temp,
                    entity.quick_veto_duration,
                    entity.quick_veto_end_date,
                    entity.quick_veto_end_time,
                    entity.run_data_status,
                    entity.hc_status,
                    entity.mode_cooling,
                    entity.cooling_start,
                    entity.cooling_end,
                ]
            for cfg in topic_attrs:
                if cfg is not None:
                    topics.add(cfg.read_topic)
        return topics

    @property
    def _online(self) -> bool:
        return self._mqtt_connected and self._running and not self._stopping

    @callback
    def _connection_changed(self, connected: bool, *, daemon: bool = False) -> None:
        was_online = self._online
        if daemon:
            self._running = connected
        else:
            self._mqtt_connected = connected
        if not was_online and self._online:
            self._primed_topics = set()
            entities = self._entities()
            if entities:
                self._schedule_task(
                    self._prime_values(entities, self._primed_topics), "ebusd prime values"
                )
            if not entities or not self._discovery_done:
                self._schedule_task(
                    self._discovery_prime(self._primed_topics), "ebusd discovery prime"
                )

    async def _prime_topic(self, topic: str) -> bool:
        # Hold this connection's set across the await. A late failure must
        # release only its own reservation, even if we already reconnected.
        primed = self._primed_topics
        if topic in primed:
            return True
        primed.add(topic)
        try:
            await mqtt.async_publish(self._hass, f"{topic}/get", "?1")
        except CancelledError:
            primed.discard(topic)
            raise
        except Exception:
            _LOGGER.warning("Failed to prime %s", topic, exc_info=True)
            primed.discard(topic)
            return False
        return True

    async def _prime_values(self, entities: list[DiscoveredEntity], primed: set[str]) -> None:
        for topic in self._collect_read_topics(entities):
            if primed is not self._primed_topics or not self._online:
                return
            if re.fullmatch(r"basv/Z[0-9]+DayTemp", topic.removeprefix(self._prefix + "/"), re.I):
                continue
            await self._prime_topic(topic)

    @callback
    def _handle_message(self, msg: mqtt.ReceiveMessage) -> None:
        parts = msg.topic.split("/")
        if len(parts) < 3:
            return
        device, msg_name = parts[1], parts[2]
        if msg.topic == f"{self._prefix}/global/running":
            if msg.payload in ("true", "false") and self._entry.options.get(
                CONF_PRIME_VALUES, DEFAULT_PRIME_VALUES
            ):
                self._connection_changed(msg.payload == "true", daemon=True)
            return
        if msg.topic.endswith(("/get", "/set", "/list")) or device.lower() == "global":
            return

        # ebusd may use a circuit name we did not anticipate (e.g. "700").
        # Prime that device once as soon as anything appears for it.
        prime = (
            self._entry.options.get(CONF_PRIME_VALUES, DEFAULT_PRIME_VALUES)
            and device.lower() not in META_DEVICE_NAMES
            and not device.lower().startswith("scan.")
        )
        circuit = device.lower()
        if prime and circuit not in self._candidates_read_devices:
            # Match aliases case-insensitively but publish to the observed topic.
            self._candidates_read_devices.add(circuit)
            self._schedule_task(self._read_candidates(device), f"ebusd read candidates {device}")

        try:
            payload = json.loads(msg.payload)
        except json.JSONDecodeError, ValueError:
            payload = msg.payload

        device_msgs = self._by_device.setdefault(device, {})
        unchanged = msg_name in device_msgs and device_msgs[msg_name] == payload
        if msg_name.endswith(("Timer_Timeslots", "Timer_Timeframes")):
            # Live counts supersede retained aliases. A repeated count still
            # invalidates any out-of-range slots received since the last sweep.
            timer, suffix = msg_name.rsplit("_", 1)
            if msg.retain and (device, timer) in self._live_timers:
                return
            if not msg.retain:
                self._live_timers.add((device, timer))
            other = "Timeframes" if suffix == "Timeslots" else "Timeslots"
            device_msgs.pop(f"{timer}_{other}", None)
            discard_removed_slots(device_msgs, msg_name, payload)
        if unchanged:
            return
        device_msgs[msg_name] = payload
        for observe_message in tuple(self._observers):
            observe_message(device, msg_name)
        entities = self._entities()
        new_sigs = frozenset(_entity_sig(e) for e in entities)
        if new_sigs == self._known_entity_sigs:
            return  # no change in entity set or config  -  skip listener calls
        self._known_entity_sigs = new_sigs
        _LOGGER.debug("Discovered entities: %s", sorted(e.name for e in entities))
        for listener in self._listeners:
            listener(entities)
        if self._entry.options.get(CONF_PRIME_VALUES, DEFAULT_PRIME_VALUES):
            self._schedule_task(
                self._prime_values(entities, self._primed_topics), "ebusd prime values"
            )
