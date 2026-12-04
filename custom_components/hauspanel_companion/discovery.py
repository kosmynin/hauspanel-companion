"""Suggest ready-to-use rules from Home Assistant's enabled entities."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from homeassistant.components.weather.const import WeatherEntityFeature
from homeassistant.core import State
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

_WASTE = re.compile(
    r"(?:^|_)(?:waste|garbage|rubbish|trash|recycling|abfall|muell|müll|biotonne|restmuell|wertstoff)(?:_|$)"
)
_OUTDOOR = re.compile(
    r"(?:^|_)(?:outside|outdoor|outdoors|garten|garden|aussen|außen|balkon|balcony|terrasse|patio)(?:_|$)"
)
_APPLIANCE_STATE = re.compile(
    r"(?:washer|washing_machine|dryer|dishwasher|laundry|waschmaschine|trockner|geschirrsp[uü]ler)"
    r"(?:_.*)?_(?:operation_state|machine_state|job_state|program_state|status)$"
)
_POWER_STATUS = re.compile(r"(?:^|_)(?:ups|nut)(?:_.*)?_status_data$")
_ON_BACKUP = re.compile(
    r"(?:^|_)(?:(?:ups|battery)(?:_on_battery|_backup_mode)|(?:grid|mains)_(?:outage|off))(?:_|$)"
)
_PARCEL_AGGREGATOR = {"parcel_aggregator", "paket_aggregator"}


@dataclass(frozen=True)
class _Source:
    state: State
    entry: er.RegistryEntry | None
    area: str | None

    @property
    def id(self):
        return self.state.entity_id

    @property
    def platform(self):
        return self.entry.platform if self.entry else None

    @property
    def device_id(self):
        return self.entry.device_id if self.entry else None

    @property
    def device_class(self):
        return self.state.attributes.get("device_class") or (
            self.entry.device_class or self.entry.original_device_class
            if self.entry
            else None
        )

    @property
    def unit(self):
        return self.state.attributes.get("unit_of_measurement") or (
            self.entry.unit_of_measurement if self.entry else None
        )


def _sources(hass):
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    # Hidden entities still publish state. Disabled entities have no live readings.
    for state in sorted(hass.states.async_all(), key=lambda state: state.entity_id):
        entry = entities.async_get(state.entity_id)
        area = None
        if entry:
            if entry.disabled_by:
                continue
            device = devices.async_get(entry.device_id) if entry.device_id else None
            area_id = entry.area_id or (device.area_id if device else None)
            area = areas.async_get_area(area_id) if area_id else None
        yield _Source(state, entry, area.name if area else None)


def _outdoors(source):
    name = f"{source.id.split('.', 1)[1]}_{source.area or ''}".casefold()
    return _OUTDOOR.search(re.sub(r"[ -]+", "_", name))


def _only(candidates):
    """Use a candidate only if its purpose is unambiguous."""
    return candidates[0] if len(candidates) == 1 else None


def _frost(weather, sensors):
    hourly = [
        source.id
        for source in weather
        if (source.state.attributes.get("supported_features") or 0)
        & WeatherEntityFeature.FORECAST_HOURLY
    ]
    if "weather.home" in hourly:
        return "weather.home"
    return _only(hourly) or _only(
        [
            source.id
            for source in sensors
            if source.device_class == "temperature" and _outdoors(source)
        ]
    )


def _air_quality(sensors, binary_sensors):
    rooms = defaultdict(lambda: {"co2": [], "humidity": [], "windows": []})
    unassigned = []
    for source in sensors:
        if _outdoors(source):
            continue
        if source.device_class == "carbon_dioxide" and source.unit == "ppm":
            if source.area:
                rooms[source.area]["co2"].append(source.id)
            else:
                unassigned.append(source)
        elif source.area and source.device_class == "humidity" and source.unit == "%":
            rooms[source.area]["humidity"].append(source.id)
    for source in binary_sensors:
        if source.area in rooms and source.device_class == "window":
            rooms[source.area]["windows"].append(source.id)

    names = Counter(name.casefold().strip() for name in rooms)
    names.update(source.state.name.casefold().strip() for source in unassigned)
    return [{"name": name, **settings} for name, settings in sorted(rooms.items())] + [
        {
            "name": source.state.name
            if names[source.state.name.casefold().strip()] == 1
            else source.id,
            "co2": [source.id],
        }
        for source in unassigned
    ]


def _related(source, sensors, state_suffixes, related_suffixes):
    candidates = [s for s in sensors if s.id.endswith(related_suffixes)]
    if source.device_id:
        matches = [s.id for s in candidates if s.device_id == source.device_id]
        if matches:
            return _only(matches)
    suffix = next(
        (suffix for suffix in state_suffixes if source.id.endswith(suffix)), None
    )
    if not suffix:
        return None
    prefix = source.id.removeprefix(source.state.domain + ".").removesuffix(suffix)
    return _only(
        [
            s.id
            for s in candidates
            if any(s.id == f"sensor.{prefix}{ending}" for ending in related_suffixes)
        ]
    )


def _cycles(sensors):
    suffixes = (
        "_operation_state",
        "_machine_state",
        "_job_state",
        "_program_state",
        "_status",
    )
    for source in sensors:
        if not _APPLIANCE_STATE.search(source.id.split(".", 1)[1]):
            continue
        rule = {"entity": source.id}
        if progress := _related(
            source, sensors, suffixes, ("_progress", "_program_progress")
        ):
            rule["progress"] = progress
        if end := _related(
            source, sensors, suffixes, ("_finish_time", "_end_time", "_completion_time")
        ):
            rule["end_time"] = end
        yield rule


def _power(sensors, binary_sensors):
    statuses = [
        source
        for source in sensors
        if _POWER_STATUS.search(source.id.split(".", 1)[1])
        or (source.platform == "nut" and source.id.endswith("_status_data"))
    ]
    devices = {source.device_id for source in statuses if source.device_id}
    statuses.extend(
        source
        for source in binary_sensors
        if source.device_id not in devices
        and _ON_BACKUP.search(source.id.split(".", 1)[1])
    )
    for source in statuses:
        rule = {"entity": source.id}
        if charge := _related(
            source,
            sensors,
            ("_status_data", "_on_battery", "_backup_mode"),
            ("_battery_charge", "_battery_level", "_charge"),
        ):
            rule.update(charge=charge, low_charge_threshold=20)
        yield rule


def discover_rules(hass):
    """Return editable suggestions, leaving ambiguous sources unconfigured."""
    domains = defaultdict(list)
    for source in _sources(hass):
        domains[source.state.domain].append(source)
    sensors, binary = domains["sensor"], domains["binary_sensor"]

    waste = [
        s.id
        for s in sensors
        if "daysTo" in s.state.attributes
        or (
            s.platform == "waste_collection_schedule"
            and {"date", "next_date"} & s.state.attributes.keys()
        )
    ] or [s.id for s in domains["calendar"] if _WASTE.search(s.id.split(".", 1)[1])]
    warnings = [
        s.id
        for s in sensors
        if s.id.endswith(("_current_warning_level", "_advance_warning_level"))
        and (s.platform == "dwd_weather_warnings" or s.id.startswith("sensor.dwd_"))
    ] + [
        s.id
        for s in binary
        if s.platform == "nina"
        or re.fullmatch(r"binary_sensor\.nina_warning_\d+", s.id)
    ]
    batteries = [
        s.id for s in sensors if s.device_class == "battery" and s.unit == "%"
    ] + [s.id for s in binary if s.device_class == "battery"]
    parcels = [
        s.id
        for s in sensors
        if (
            s.platform in _PARCEL_AGGREGATOR
            or s.id.startswith("sensor.parcel_aggregator_")
        )
        and s.id.endswith(("_incoming", "_delivered"))
    ] or [
        s.id
        for s in sensors
        if s.platform == "paket_tracker" and "number" in s.state.attributes
    ]
    settings = {
        key: {"entities": sources}
        for key, sources in (
            ("waste", waste),
            ("weather_warnings", warnings),
            ("batteries", batteries),
            ("parcels", parcels),
        )
        if sources
    }
    if frost := _frost(domains["weather"], sensors):
        settings["frost"] = {"entity": frost}
    settings.update(
        air_quality=_air_quality(sensors, binary),
        alarms=[{"entity": s.id} for s in domains["alarm_control_panel"]]
        + [
            {"entity": s.id}
            for s in binary
            if s.device_class in {"smoke", "gas", "carbon_monoxide"}
        ],
        cycles=list(_cycles(sensors)),
        power=list(_power(sensors, binary)),
        media=[
            {"entity": s.id}
            for s in domains["media_player"]
            if s.platform != "group" and not s.state.attributes.get("group_members")
        ],
    )
    return settings
