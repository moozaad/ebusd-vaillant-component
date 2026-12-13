"""Sensor entities for ebusd Vaillant."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from homeassistant.components import mqtt
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_change
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import EbusdCoordinator
from .device import build_device_info
from .discovery import DiscoveredClimate, DiscoveredSensor, DiscoveredWaterHeater, _get
from .time_program import evaluate, weekly_schedule


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EbusdCoordinator = hass.data[DOMAIN][entry.entry_id]
    seen: set[str] = set()

    def _on_discover(entities: list) -> None:
        new = []
        for e in entities:
            if isinstance(e, DiscoveredSensor) and e.key not in seen:
                seen.add(e.key)
                new.append(EbusdSensor(hass, e))
            elif isinstance(e, (DiscoveredClimate, DiscoveredWaterHeater)) and e.timer:
                key = f"{e.key}_time_program"
                if key not in seen:
                    seen.add(key)
                    new.append(EbusdTimeProgramSensor(coordinator, e, e.timer))
        if new:
            async_add_entities(new)

    coordinator.add_listener(_on_discover)


class EbusdTimeProgramSensor(SensorEntity):
    """The programmed window, independent of overrides and equipment activity."""

    _attr_has_entity_name = True
    _attr_name = "Time Program"
    _attr_should_poll = False
    _attr_icon = "mdi:calendar-clock"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["active", "inactive"]

    def __init__(
        self,
        coordinator: EbusdCoordinator,
        config: DiscoveredClimate | DiscoveredWaterHeater,
        timer: str,
    ) -> None:
        self._coordinator = coordinator
        self._device = config.device_id
        self._attr_extra_state_attributes = {}
        self._prefix = timer.rsplit("_", 1)[0]
        self._attr_device_info = build_device_info(config)
        self._attr_unique_id = f"ebusd_{config.key}_time_program"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            self._coordinator.observe(
                self._device, (self._prefix + "_",), self._refresh, prefix=True
            )
        )
        self.async_on_remove(async_track_time_change(self.hass, self._tick, second=0))
        self._refresh()

    @callback
    def _refresh(self) -> None:
        messages = self._coordinator.mqtt_values.get(self._device, {})
        timer = self._prefix + "_Timeslots"
        if timer not in messages:
            timer = self._prefix + "_Timeframes"
        self._schedule = weekly_schedule(messages, timer)
        self._tick(dt_util.now())

    @callback
    def _tick(self, now: datetime) -> None:
        state, slot, change = evaluate(self._schedule, now)
        attrs = {"schedule": self._schedule, "current_slot": slot, "next_change": change}
        if state != self._attr_native_value or attrs != self._attr_extra_state_attributes:
            self._attr_native_value = state
            self._attr_extra_state_attributes = attrs
            self.async_write_ha_state()


class _EbusdNumericSensor(SensorEntity):
    """Base class: subscribes to one MQTT topic and exposes a float value."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, read_topic: str, field: str) -> None:
        self.hass = hass
        self._read_topic = read_topic
        self._field = field
        self._attr_native_value: float | None = None
        self._unsubscribe: Any = None

    async def async_added_to_hass(self) -> None:
        @callback
        def _handle(msg: mqtt.ReceiveMessage) -> None:
            try:
                payload = json.loads(msg.payload)
            except json.JSONDecodeError, ValueError:
                payload = msg.payload
            value = _get(payload, self._field)
            if value is not None:
                try:
                    self._attr_native_value = float(value)
                    self.async_write_ha_state()
                except TypeError, ValueError:
                    pass

        self._unsubscribe = await mqtt.async_subscribe(self.hass, self._read_topic, _handle)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsubscribe:
            self._unsubscribe()


class EbusdSensor(_EbusdNumericSensor):
    """Generic numeric sensor for ebusd Vaillant (energy, power, COP, pressure)."""

    def __init__(self, hass: HomeAssistant, config: DiscoveredSensor) -> None:
        super().__init__(hass, config.topic.read_topic, config.topic.field)
        self._attr_name = config.name
        self._attr_unique_id = f"{config.unique_id_prefix}_{config.key}"
        self._attr_device_class = (
            SensorDeviceClass(config.device_class) if config.device_class else None
        )
        self._attr_state_class = SensorStateClass(config.state_class)
        self._attr_native_unit_of_measurement = config.unit
        self._attr_device_info = build_device_info(config)
