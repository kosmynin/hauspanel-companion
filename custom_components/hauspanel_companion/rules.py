"""Translate Home Assistant entities into dashboard-related phone alerts."""

import math
import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .messages import Messages

# Keep the bin categories and colors aligned with HausPanel's waste chip.
_WASTE_COLORS = (
    (
        re.compile(r"gelb|yellow|plastic|plastik|verpack|packag|wertstoff|pmd|lvp"),
        "#f6c945",
    ),
    (re.compile(r"papier|paper|pappe|cardboard|karton|blau|blue"), "#4ea5f5"),
    (
        re.compile(
            r"bio|organic|garden|gr(ü|ue)n|braun|brown|kompost|compost|food|gft"
        ),
        "#a2763f",
    ),
    (re.compile(r"glas|glass"), "#5cc879"),
    (re.compile(r"sperr|bulky|grobvuil|encombrant"), "#a985f5"),
    (
        re.compile(
            r"rest|residual|grau|grey|gray|schwarz|black|general|household|haus"
        ),
        "#8f9bab",
    ),
)


@dataclass(frozen=True)
class Notice:
    title: str
    message: str
    icon: str
    url: str
    mode: str
    signal: str = "active"
    progress: int | None = None
    end_time: int | None = None
    urgent: bool = False
    clear_push: bool = True
    icon_color: str | None = None


@dataclass
class Batch:
    active: dict[str, Notice] = field(default_factory=dict)
    completed: dict[str, str] = field(default_factory=dict)
    authoritative: bool = True
    unresolved: set[str] = field(default_factory=set)


def _text(value):
    if value is None:
        return ""
    value = str(value).strip()
    return (
        "" if value.casefold() in {"unknown", "unavailable", "none", "null"} else value
    )


def _number(value):
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (ValueError, TypeError):
        return None


def _percent(value):
    number = _number(value)
    return number if number is not None and 0 <= number <= 100 else None


def _local_time(value, now):
    try:
        parsed = dt_util.parse_datetime(_text(value))
    except ValueError:
        return None
    if parsed is None:
        return None
    return (
        parsed.astimezone(now.tzinfo)
        if parsed.tzinfo
        else parsed.replace(tzinfo=now.tzinfo)
    )


def _local_day(value, now):
    value = _text(value)
    if len(value) == 10:
        return dt_util.parse_date(value)
    parsed = _local_time(value, now)
    return parsed.date() if parsed else None


def _celsius(value, unit):
    number = _number(value)
    if number is not None and unit in {"°F", "F"}:
        return round((number - 32) * 5 / 9, 10)
    return number


def _bin_color(label):
    label = label.casefold()
    return next(
        (color for match, color in _WASTE_COLORS if match.search(label)), "#6cc7b2"
    )


class Rules:
    """Evaluate configured sources with Home Assistant's local date and entity names."""

    def __init__(self, hass, config, catalogs):
        self.hass = hass
        self.config = config
        self.messages = Messages(hass, config, catalogs)
        self.entities = er.async_get(hass)
        self.devices = dr.async_get(hass)

    def state(self, entity_id):
        if (
            entity_id
            and (state := self.hass.states.get(entity_id))
            and _text(state.state)
        ):
            return state
        return None

    def value(self, entity_id):
        state = self.state(entity_id)
        return state.state if state else None

    def name(self, entity_id):
        state = self.hass.states.get(entity_id)
        return state.name if state else entity_id

    def notice(self, rule, title, message, icon, *, entity=None, **details):
        url = rule.get("url")
        if not url:
            url = self.config["dashboard_url"]
            if entity and url == "/iphonepanel":
                url = f"{url}?more-info-entity-id={entity}"
        return Notice(
            rule.get("name", title), message, icon, url, rule["mode"], **details
        )

    def evaluate(self, now, fetched):
        groups = {}
        if rule := self.config.get("waste"):
            groups["waste"] = self.waste(rule, now, fetched)
        if rule := self.config.get("frost"):
            groups["frost"] = self.frost(rule, now, fetched)
        if rule := self.config.get("batteries"):
            groups["batteries"] = self.batteries(rule)
        if rule := self.config.get("parcels"):
            groups["parcels"] = self.parcels(rule, now)
        if rule := self.config.get("weather_warnings"):
            for entity in rule["entities"]:
                groups[f"weather:{entity}"] = self.weather(rule, entity, now)
        for rule in self.config["air_quality"]:
            groups[f"air:{rule['name'].strip().casefold()}"] = self.air(rule)
        for group, evaluate in (
            ("alarms", self.alarm),
            ("cycles", self.cycle),
            ("power", self.power),
            ("media", self.media),
        ):
            for rule in self.config[group]:
                groups[f"{group}:{rule['entity']}"] = evaluate(rule, now)
        return groups

    def windows_open(self, ids):
        values = [self.value(entity) for entity in ids]
        if any(
            value in {"on", "open", "opening", "tilted", "ajar"} for value in values
        ):
            return True
        if any(value not in {"off", "closed", "closing"} for value in values):
            return None
        return False

    def air(self, rule):
        text = self.messages.text
        windows = self.windows_open(rule["windows"])
        if windows:
            return Batch()
        readings = []
        complete = True
        for key, parse in (("co2", _number), ("humidity", _percent)):
            values = [(parse(self.value(entity)), entity) for entity in rule[key]]
            complete = complete and all(value is not None for value, _ in values)
            if high := max((p for p in values if p[0] is not None), default=None):
                value, entity = high
                if value >= rule[f"{key}_threshold"]:
                    readings.append(
                        (text(f"air_{key}", value=self.messages.number(value)), entity)
                    )
        if not readings or windows is None:
            return Batch(
                authoritative=complete and (windows is not None or not readings)
            )
        details = " · ".join(label for label, _ in readings)
        notice = self.notice(
            rule,
            text("air_title"),
            text("air_ventilate", readings=details),
            "mdi:weather-windy",
            entity=readings[0][1],
        )
        return Batch({"room": notice})

    def frost(self, rule, now, fetched):
        text = self.messages.text
        entity = rule["entity"]
        windows = self.windows_open(rule["windows"])
        if rule["windows"] and windows is False:
            return Batch()
        if windows is None or not (state := self.state(entity)):
            return Batch(authoritative=False)
        threshold = rule["threshold_c"]
        if not entity.startswith("weather."):
            value = _celsius(state.state, state.attributes.get("unit_of_measurement"))
            if value is None:
                return Batch(authoritative=False)
            if value > threshold:
                return Batch()
            message = text("frost_temperature", temperature=self.messages.number(value))
        else:
            if entity not in fetched:
                return Batch(authoritative=False)
            unit = (
                state.attributes.get("temperature_unit")
                or self.hass.config.units.temperature_unit
            )
            until = now + timedelta(hours=rule["forecast_hours"])
            candidates = []
            for entry in fetched[entity]:
                at = _local_time(entry.get("datetime"), now)
                value = _celsius(entry.get("temperature"), unit)
                if at and now - timedelta(hours=1) <= at <= until and value is not None:
                    candidates.append((at, value))
            if not candidates:
                return Batch(authoritative=False)
            frost = min(
                (point for point in candidates if point[1] <= threshold), default=None
            )
            if not frost:
                return Batch()
            at, value = frost
            at = max(at, now)
            days_ahead = (at.date() - now.date()).days
            forecast_key = {0: "frost_today", 1: "frost_tomorrow"}.get(
                days_ahead, "frost_later"
            )
            message = text(
                forecast_key,
                temperature=self.messages.number(value),
                time=f"{at:%H:%M}",
                date=self.messages.date(at),
            )
        if rule["windows"]:
            message = text("frost_open_windows", forecast=message)
        return Batch(
            {
                "frost": self.notice(
                    rule,
                    text("frost_title"),
                    message,
                    "mdi:snowflake-alert",
                    entity=entity,
                )
            }
        )

    def batteries(self, rule):
        text = self.messages.text
        by_device = defaultdict(list)
        for entity in rule["entities"]:
            registry = self.entities.async_get(entity)
            by_device[
                registry.device_id if registry and registry.device_id else entity
            ].append(entity)
        active = {}
        unresolved = set()
        for device_id, ids in by_device.items():
            low_percentages = []
            low_binary = []
            for entity in ids:
                value = self.value(entity)
                if entity.startswith("binary_sensor."):
                    if value not in {"on", "off"}:
                        unresolved.add(device_id)
                    if value == "on":
                        low_binary.append(entity)
                else:
                    percent = _percent(value)
                    if percent is None:
                        unresolved.add(device_id)
                    if percent is not None and percent <= rule["threshold"]:
                        low_percentages.append((percent, entity))
            if low_percentages:
                level, entity = min(low_percentages)
                message = text("battery_remaining", level=self.messages.number(level))
            elif low_binary:
                entity = low_binary[0]
                message = text("battery_low")
            else:
                continue
            device = self.devices.async_get(device_id)
            title = (device.name_by_user or device.name) if device else None
            active[device_id] = self.notice(
                rule,
                title or self.name(entity),
                message,
                "mdi:battery-low",
                entity=entity,
            )
        return Batch(active, unresolved=unresolved)

    def waste(self, rule, now, fetched):
        text = self.messages.text
        title = text("waste_title")
        today = now.date()
        by_day = defaultdict(dict)
        complete = True

        def add(day, name):
            if not day or not 0 <= (day - today).days <= rule["days_ahead"]:
                return
            if (
                day == today
                and rule.get("pickup_cutoff")
                and now.time() >= rule["pickup_cutoff"]
            ):
                return
            name = _text(name) or title
            by_day[day][name.casefold()] = name

        for entity in rule["entities"]:
            if entity.startswith("calendar."):
                complete = complete and entity in fetched
                for event in fetched.get(entity, ()):
                    add(_local_day(event.get("start"), now), event.get("summary"))
                continue
            if not (state := self.state(entity)):
                complete = False
                continue
            attrs = state.attributes
            days = _number(attrs.get("daysTo", state.state))
            if days is not None and days.is_integer() and abs(days) <= 366:
                pickup_day = today + timedelta(days=int(days))
                types = attrs.get("types")
                upcoming = attrs.get("upcoming")
                names = []
                if isinstance(upcoming, (list, tuple)):
                    names = [
                        entry["type"]
                        for entry in upcoming
                        if isinstance(entry, Mapping)
                        and _local_day(entry.get("date"), now) == pickup_day
                        and entry.get("type")
                    ]
                names = names or (
                    types if isinstance(types, (list, tuple)) else [types]
                )
                for name in names or [None]:
                    add(pickup_day, name or self.name(entity))
            else:
                pickup_day = _local_day(
                    attrs.get("date") or attrs.get("next_date"), now
                )
                complete = complete and pickup_day is not None
                add(pickup_day, attrs.get("type") or self.name(entity))

        active = {}
        for day, labels in by_day.items():
            relative_day = {0: "today", 1: "tomorrow"}.get((day - today).days)
            when = text(relative_day) if relative_day else self.messages.date(day)
            names = sorted(labels.values(), key=str.casefold)
            colors = {_bin_color(name) for name in names}
            active[day.isoformat()] = self.notice(
                rule,
                title,
                text("waste_pickup", day=when, bins=", ".join(names)),
                "mdi:delete-outline",
                clear_push=False,
                icon_color=colors.pop() if len(colors) == 1 else "#c7cdd0",
            )
        return Batch(active, authoritative=complete)

    def nina_details(self, entity):
        entry = self.entities.async_get(entity)
        if not entry or entry.platform != "nina" or not entry.device_id:
            return {}
        details = {}
        for other in er.async_entries_for_device(self.entities, entry.device_id):
            key = other.translation_key
            if (
                key in {"headline", "severity", "expires"}
                and other.unique_id == f"{entry.unique_id}-{key}"
            ):
                details[key] = self.value(other.entity_id)
        return details

    def weather(self, rule, entity, now):
        text = self.messages.text
        if not (state := self.state(entity)):
            return Batch(authoritative=False)
        attrs = state.attributes
        warnings = []
        if entity.startswith("binary_sensor."):
            if state.state == "off":
                return Batch()
            if state.state != "on":
                return Batch(authoritative=False)
            details = self.nina_details(entity)
            severity = _text(attrs.get("severity")) or _text(details.get("severity"))
            level = {"minor": 1, "moderate": 2, "severe": 3, "extreme": 4}.get(
                severity.casefold(), 1
            )
            warnings.append(
                (
                    level,
                    _text(attrs.get("headline"))
                    or _text(details.get("headline"))
                    or state.name,
                    attrs.get("expires") or details.get("expires"),
                )
            )
        else:
            for index in range(1, 21):
                prefix = f"warning_{index}"
                raw = attrs.get(prefix)
                warning = raw if isinstance(raw, Mapping) else {}
                heading = _text(
                    attrs.get(f"{prefix}_headline")
                    or warning.get("headline")
                    or attrs.get(f"{prefix}_name")
                    or warning.get("event")
                )
                if heading:
                    level = (
                        _number(attrs.get(f"{prefix}_level", warning.get("level"))) or 1
                    )
                    warnings.append(
                        (
                            level,
                            heading,
                            attrs.get(f"{prefix}_end") or warning.get("end_time"),
                        )
                    )
            if not warnings and (level := _number(state.state)) and level > 0:
                warnings.append((level, state.name, None))
        current = sorted(
            {
                (level, heading)
                for level, heading, expiry in warnings
                if level >= rule["minimum_level"]
                and (not (end := _local_time(expiry, now)) or end > now)
            },
            reverse=True,
        )
        if not current:
            return Batch()
        level, headline = current[0]
        message = (
            text("weather_more", headline=headline, count=len(current) - 1)
            if len(current) > 1
            else headline
        )
        signal = repr(current)
        return Batch(
            {
                "warning": self.notice(
                    rule,
                    text("weather_title"),
                    message,
                    "mdi:weather-lightning-rainy",
                    entity=entity,
                    signal=signal,
                    urgent=level >= 3,
                )
            }
        )

    def alarm(self, rule, now):
        text = self.messages.text
        entity = rule["entity"]
        value = self.value(entity)
        if value is None:
            return Batch(authoritative=False)
        active = rule.get(
            "active_states",
            ["on"] if entity.startswith("binary_sensor.") else ["pending", "triggered"],
        )
        if value.casefold() not in active:
            return Batch()
        urgent = value in {"on", "triggered"}
        message = (
            text("alarm_triggered")
            if urgent
            else text("alarm_status", status=self.messages.state(value))
        )
        return Batch(
            {
                "alarm": self.notice(
                    rule,
                    text("alarm_title"),
                    message,
                    "mdi:shield-alert-outline",
                    signal=value,
                    urgent=urgent,
                )
            }
        )

    def cycle(self, rule, now):
        entity = rule["entity"]
        value = self.value(entity)
        if value is None:
            return Batch(authoritative=False)
        state = value.casefold()
        if state in rule["complete_states"]:
            return Batch(completed={"cycle": self.messages.text("cycle_complete")})
        if state not in rule["active_states"]:
            return Batch()
        progress = _percent(self.value(rule.get("progress")))
        end = _local_time(self.value(rule.get("end_time")), now)
        notice = self.notice(
            rule,
            self.name(entity),
            self.messages.state(value),
            "mdi:washing-machine",
            entity=entity,
            progress=round(progress) if progress is not None else None,
            end_time=int(end.timestamp()) if end and end > now else None,
        )
        return Batch({"cycle": notice})

    def power(self, rule, now):
        text = self.messages.text
        entity = rule["entity"]
        batch = Batch()
        value = self.value(entity)
        charge = _percent(self.value(rule.get("charge")))
        if (
            charge is not None
            and "low_charge_threshold" in rule
            and charge <= rule["low_charge_threshold"]
        ):
            batch.active["charge"] = self.notice(
                rule,
                self.name(entity),
                text("power_battery_low", charge=self.messages.number(charge)),
                "mdi:battery-alert-variant-outline",
                entity=entity,
            )
        if value and (
            value.casefold() in rule["on_backup_states"]
            or ("ob" in rule["on_backup_states"] and "ob" in value.casefold().split())
        ):
            message = (
                text("power_backup")
                if charge is None
                else text("power_backup_charge", charge=self.messages.number(charge))
            )
            batch.active["power"] = self.notice(
                rule,
                self.name(entity),
                message,
                "mdi:power-plug-off-outline",
                entity=entity,
                urgent=True,
                progress=round(charge) if charge is not None else None,
            )
        elif value and (
            value.casefold() in rule["mains_states"]
            or ("ol" in rule["mains_states"] and "ol" in value.casefold().split())
        ):
            batch.completed["power"] = text("power_restored")
        else:
            batch.unresolved.add("power")
        if "low_charge_threshold" in rule and charge is None:
            batch.unresolved.add("charge")
        return batch

    def parcels(self, rule, now):
        text = self.messages.text
        candidates = {}
        complete = True
        for entity in rule["entities"]:
            if not (state := self.state(entity)):
                complete = False
                continue
            attrs = state.attributes
            raw = attrs.get("parcels")
            if not isinstance(raw, (list, tuple)):
                raw = [
                    {
                        **attrs,
                        "status": state.state,
                        "barcode": attrs.get("number") or entity,
                    }
                ]
            for parcel in raw:
                if not isinstance(parcel, Mapping) or parcel.get("outgoing") is True:
                    continue
                code = _text(
                    parcel.get("barcode")
                    or parcel.get("number")
                    or parcel.get("tracking_number")
                )
                if not code:
                    continue
                status = (
                    "delivered"
                    if parcel.get("delivered") is True
                    else _text(parcel.get("status")).casefold()
                )
                status = {
                    "awaiting_pickup": "at_pickup_point",
                    "exception": "problem",
                }.get(status, status)
                carrier = _text(parcel.get("carrier") or parcel.get("carrier_name"))
                key = f"{carrier.casefold()}:{code}" if carrier else code
                if candidates.get(key, (None,))[0] != "delivered":
                    candidates[key] = (status, parcel, entity, carrier)
        batch = Batch(authoritative=complete)
        for key, (status, parcel, entity, carrier) in candidates.items():
            if status == "delivered":
                batch.completed[key] = text("parcel_delivered")
                continue
            if status not in {"out_for_delivery", "at_pickup_point", "problem"}:
                continue
            label = text(f"parcel_{status}")
            sender = _text(parcel.get("sender") or parcel.get("name")) or carrier
            eta_value = _text(parcel.get("planned_to") or parcel.get("eta_to"))
            eta = _local_time(eta_value, now) if len(eta_value) > 10 else None
            details = [label, sender]
            if eta and eta > now and status == "out_for_delivery":
                details.append(
                    text(
                        "parcel_eta", date=self.messages.date(eta), time=f"{eta:%H:%M}"
                    )
                )
            batch.active[key] = self.notice(
                rule,
                text("parcel_title"),
                " · ".join(filter(None, details)),
                "mdi:package-variant",
                entity=entity,
                signal=status,
                clear_push=False,
            )
        return batch

    def media(self, rule, now):
        entity = rule["entity"]
        if not (state := self.state(entity)):
            return Batch(authoritative=False)
        if state.state != "playing":
            return Batch()
        attrs = state.attributes
        message = " · ".join(
            filter(
                None,
                (_text(attrs.get("media_title")), _text(attrs.get("media_artist"))),
            )
        ) or self.messages.text("media_playing")
        return Batch(
            {
                "media": self.notice(
                    rule, state.name, message, "mdi:play-circle-outline", entity=entity
                )
            }
        )
