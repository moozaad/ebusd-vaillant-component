# MQTT Entity Mapping

This page documents every MQTT topic the component subscribes to and how it
maps to Home Assistant entities and controls.

## Topic structure

All topics follow the same pattern:

```
{prefix}/{device_id}/{message_name}       # read (subscribed)
{prefix}/{device_id}/{message_name}/set   # write (published)
```

The default prefix is `ebusd`. The `device_id` is the ebusd device identifier
(e.g. `700` for a boiler). Each message payload is JSON with
dot-notation fields, typically `value.value`.

## HVAC mode translation

Heating and cooling use separate ebusd topics. The heating mode comes from
`Z{n}OpMode` (or `z{n}OpModeHeating`), the cooling mode from
`Z{n}OpModeCooling`:

| ebusd heating value | HA HVAC mode |
|---|---|
| `auto` | `auto` |
| `day` | `heat` |
| `night` | `cool` |
| `heat` | `heat` |
| `cool` | `cool` |
| `off` | `off` |

| ebusd cooling value | Meaning | HA HVAC mode |
|---|---|---|
| `day` | Manual cooling | `cool` |
| `auto` | Scheduled cooling | `auto` |
| `off` | Cooling off | `off` |

Selecting **Heat** writes `day` to the heating topic. Selecting **Cool** writes
`day` to `Z{n}OpModeCooling`; **Auto** and **Off** write the same value to both
topics when they exist. Systems without a cooling topic do not offer `cool`.

For water heaters, the raw ebusd operation mode values (`auto`, `day`, `off`)
are passed through directly.  When `HwcSFMode` is available, an additional
`boost` mode is added to the operation list.

## Supported device names

Entity discovery works for any circuit that publishes the expected messages.
At startup the integration primes a list of common circuit names, including
`ctlv2`, `ctlv3`, `hmu`, `hmux0`, `hmu0`, `bai`, `bai00`, `700`, `720`,
`vr_70`, `vr_71`, `vwz` and `vwzio`. Additional circuit names are primed
automatically as soon as ebusd publishes any message for them.

ebusd only publishes a message after something requested it, so after ebusd
restarts it knows no values. For each circuit ebusd publishes messages for, the
integration therefore reads every message name listed on this page once. Messages
of discovered entities then get a poll priority, so ebusd keeps them current.

## Preset modes

The component exposes two preset modes on climate entities:

| Preset | HA constant | Mechanism |
|---|---|---|
| None | `PRESET_NONE` | No active override |
| Boost | `PRESET_BOOST` | Quick veto is active  -  set via target temperature change |
| Away | `PRESET_AWAY` | Holiday period is active  -  set via `async_set_preset_mode` |

Away mode sets a 7-day holiday period starting from today. Boost is triggered
automatically when a target temperature is set in `auto` mode (writes quick
veto temperature + 3-hour duration).

When available, `Z{n}Status` determines both the preset and the zone switches.
`veto` means Boost and `holidayaway` means Away. Other recognised states clear
both presets. Ventilation appears as `zone_status: ventilation` with heating
paused. Controllers without a recognised status retain date-based detection.
A cancelled veto can leave a future end time and its original duration.
The additional states `party`, `onedayaway`, `onedayathome` and `holidayathome`
remain visible as zone status. They do not activate the Boost or holiday switches.

With polling priming enabled, discovery requests each zone's status and
effective target once. Only topics that respond for a discovered zone get
polling priority. With priming disabled, these values depend on external
updates. Both readbacks leave the existing control topics unchanged.

## Heating zones (Z1-Z4)

Climate entities are created for each heating zone that has both a
`Z{n}OpMode` and a non-null `Z{n}RoomTemp` value. The zone index ranges from
1 to 4.

| MQTT message | Field | Access | HA control / attribute |
|---|---|---|---|
| `Z{n}OpMode` | `value.value` | read/write | HVAC mode (heating) |
| `Z{n}OpModeCooling` | `value.value` | read/write | HVAC mode `cool` (manual cooling) |
| `Z{n}RoomTemp` | `value.value` | read | Current temperature |
| `Z{n}RoomHumidity` / `z{n}RoomHumidity` | `value.value` | read | Room humidity sensor |
| `Z{n}DayTemp` | `value.value` | read/write | Target temperature (or low in range mode) |
| `Z{n}Status` | `value.value` | read | Current zone state, exposed as `zone_status` |
| `Z{n}ActualRoomTempDesired` | `value.value` | read | Effective heating target in degrees Celsius |
| `Z{n}NightTemp` | `value.value` | read/write | Target temperature low |
| `Z{n}CoolingTemp` | `value.value` | read/write | Target temperature high |
| `CoolingStartDate` | `day`/`month`/`year` | read/write | Cooling season start |
| `CoolingEndDate` | `day`/`month`/`year` | read/write | Cooling season end |
| `Z{n}HolidayStartPeriod` | `value.value` | read/write | Preset "away" start |
| `Z{n}HolidayEndPeriod` | `value.value` | read/write | Preset "away" end |
| `Z{n}QuickVetoTemp` | `value.value` | read/write | Boost target temperature |
| `Z{n}QuickVetoDuration` | `value.value` | read/write | Boost duration (hours); write `0` to cancel |
| `Z{n}QuickVetoEndDate` | `value.value` | read/write | Boost end date; write `01.01.2015` to cancel |
| `Z{n}QuickVetoEndTime` | `value.value` | read/write | Boost end time; write `00:00:00` to cancel |

### Cooling

Cooling is offered for a zone when the system reports it (`Hc{n}CoolingEnabled`,
`ActiveCoolingEnabled`, a positive `YieldCooling`, `SetMode.releasecooling` or a
`cool_*` status code). The option `cooling` can force it on or off. Without
cooling, a zone exposes a single target temperature and no `cool` HVAC mode.

The controller's **manual cooling for several days** feature is exposed with:

| Service | Effect |
|---|---|
| `ebusd_vaillant.set_cooling_for_days` | Writes today as `CoolingStartDate` and today + duration as `CoolingEndDate`, then selects manual cooling (`Z{n}OpModeCooling = day`) |
| `ebusd_vaillant.cancel_cooling_for_days` | Writes past dates (`1;1;19`) and `Z{n}OpModeCooling = off` |

`CoolingStartDate` / `CoolingEndDate` are also available as date entities. When
ebusd publishes them as structured messages, writes use a JSON object with
`day`, `month` and `year` (two-digit year).

### Temperature control strategies

Depending on which temperature messages are available, the climate entity
adapts:

| Available messages | HA feature | Behavior |
|---|---|---|
| `Z{n}DayTemp` only | Target temperature | Set temp :material-arrow-right: writes `Z{n}QuickVetoTemp` + 3h duration (boost) |
| `Z{n}DayTemp` + `Z{n}NightTemp` | Target temperature range | High = `DayTemp`, low = `NightTemp`; low change triggers boost |
| `Z{n}DayTemp` + `Z{n}CoolingTemp` | Target temperature range | High = `CoolingTemp`, low = `DayTemp`; low change triggers boost |

For a single target the effective value takes precedence over the stored day
or manual target. Off and ventilation suppress the paused target. If the
controller exposes only readback or uses a range, the effective temperature is
available as `effective_target_celsius` without enabling extra writes.

## Read-only time programs

The schedule sensor follows the weekly layout proposed in
[Signalkraft PR 18](https://github.com/signalkraft/ebusd-vaillant-component/pull/18).
Each discovered zone and hot water device gets a sensor when its count message
arrives. The sensor uses the existing MQTT cache. It never requests or writes
schedule messages.

| Topic suffix for `Z{n}Timer` or `HwcTimer` | Fields |
|---|---|
| `_Timeslots` or `_Timeframes` | `slotcount` through `slotcount_6`, Monday first |
| `_Monday0` through `_Sunday2` | `htm`, `htm_1`, plus `slottemp` for heating |

`active` means a scheduled window includes the current local time. Overrides
and compressor operation are independent. Attributes include `schedule`,
`current_slot` and `next_change` with a timezone offset. An empty day has zero
slots. A day with missing or invalid data is unknown and stops prediction.
If the decoder publishes only slot 0, days with multiple slots remain unknown.
With all three periods available the sensor follows gaps between windows.
Reducing the count discards removed periods. If the count increases again,
the sensor waits for those periods to be published again.
The latest live count message takes precedence over a retained alias.
Even a repeated count clears periods outside the advertised range.

Windows follow the Home Assistant local clock. A window skipped entirely by
the spring clock change never starts. If it spans the jump it can start or end
at the jump. A repeated hour can enter a window twice. The next change includes
its UTC offset so the two occurrences are distinguishable.

Some configurations use the same unnumbered weekday topic for a legacy B524
writer and others for an indexed B555 writer. Their payloads differ. This
component does not provide a schedule editor or assume either writer.

## Water heater

A water heater entity is created when both `HwcOpMode` and `HwcTempDesired`
are present.

| MQTT message | Field | Access | HA control / attribute |
|---|---|---|---|
| `HwcOpMode` | `value.value` | read/write | Operation mode (`auto`, `day`, `off`) |
| `HwcTempDesired` | `value.value` | read/write | Target temperature |
| `HwcStorageTemp` | `value.value` | read | Current temperature |
| `HwcStorageTempBottom` | `value.value` | read | Current temperature (fallback) |
| `HwcStorageTempTop` | `value.value` | read | Current temperature (fallback) |
| `HwcSFMode` | `value.value` | read/write | Boost operation mode (`auto`, `load`) |
| `HwcHolidayStartPeriod` | `value.value` | read/write | Away mode start |
| `HwcHolidayEndPeriod` | `value.value` | read/write | Away mode end |

Current temperature is read from the first available message in the order:
`HwcStorageTemp` → `HwcStorageTempBottom` → `HwcStorageTempTop`.

### Boost operation

When `HwcSFMode` is present, an additional `boost` operation mode is added to
the water heater's operation list, and a dedicated **Hot Water Boost** switch
entity is created.

| Control | Mechanism |
|---|---|
| Operation mode `boost` / Switch turn on | Writes `load` to `HwcSFMode/set` |
| Operation mode `auto`/`day`/`off` / Switch turn off | Writes `auto` to `HwcSFMode/set` |
| State display | Shows `boost` when `HwcSFMode` is `load`, falls back to actual `HwcOpMode` value otherwise |

The underlying `HwcOpMode` is not changed when boost is activated; the water
heater continues to show its normal operation mode once boost is turned off.

## Pressure sensor

A pressure sensor entity is created when `WaterPressure` is present.

| MQTT message | Field | Access | HA control / attribute |
|---|---|---|---|
| `WaterPressure` | `value.value` | read | Native value (unit: bar) |
