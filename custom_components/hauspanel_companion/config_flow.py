"""Home Assistant setup and rule configuration for HausPanel Companion."""

from datetime import time

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    EntitySelector,
    NumberSelector,
    ObjectSelector,
    SelectSelector,
    TextSelector,
    TimeSelector,
)

from .config import (
    CONFIG_SCHEMA,
    DOMAIN,
    MOBILE_PANEL,
    REPEATED_RULES,
    RULE_SCHEMAS,
    SOURCES_REVIEWED,
)
from .discovery import discover_rules

_USES_SYSTEM_LANGUAGE = "system"
_STATE_FIELDS = {"active_states", "complete_states", "on_backup_states", "mains_states"}
_AIR_SOURCE_FIELDS = {"co2", "humidity"}
_BULK_CATEGORIES = [key for key in RULE_SCHEMAS if key != "air_quality"]
_BULK_CHOICES = ["all", "co2", "humidity", *_BULK_CATEGORIES]


def _entity(*domains, multiple=False):
    return EntitySelector(
        {"filter": {"domain": list(domains)}, "multiple": multiple}
        if domains
        else {"multiple": multiple}
    )


def _number(minimum, maximum, step=1):
    return NumberSelector({"min": minimum, "max": maximum, "step": step, "mode": "box"})


_TEXT = TextSelector()
_WINDOWS = _entity("binary_sensor", "sensor", "cover", multiple=True)
_SENSORS = _entity("sensor", multiple=True)
_BINARY_OR_SENSOR = _entity("sensor", "binary_sensor", multiple=True)
_MODE = SelectSelector(
    {"options": ["notify", "live", "both"], "translation_key": "delivery"}
)
_RULE_FIELDS = {
    "waste": {
        "entities": _entity("calendar", "sensor", multiple=True),
        "days_ahead": _number(0, 30),
        "pickup_cutoff": TimeSelector(),
    },
    "weather_warnings": {"entities": _BINARY_OR_SENSOR, "minimum_level": _number(1, 4)},
    "frost": {
        "entity": _entity("weather", "sensor"),
        "threshold_c": _number(-50, 20, 0.1),
        "forecast_hours": _number(1, 48),
        "windows": _WINDOWS,
    },
    "air_quality": {
        "name": _TEXT,
        "co2": _SENSORS,
        "humidity": _SENSORS,
        "windows": _WINDOWS,
        "co2_threshold": _number(400, 10000),
        "humidity_threshold": _number(0, 100, 0.1),
    },
    "batteries": {"entities": _BINARY_OR_SENSOR, "threshold": _number(0, 100, 0.1)},
    "alarms": {
        "entity": _entity("alarm_control_panel", "binary_sensor"),
        "active_states": _TEXT,
    },
    "cycles": {
        "entity": _entity(),
        "active_states": _TEXT,
        "complete_states": _TEXT,
        "progress": _entity(),
        "end_time": _entity(),
    },
    "power": {
        "entity": _entity(),
        "on_backup_states": _TEXT,
        "mains_states": _TEXT,
        "charge": _entity(),
        "low_charge_threshold": _number(0, 100, 0.1),
    },
    "parcels": {"entities": _SENSORS},
    "media": {"entity": _entity("media_player")},
}


def _phones(hass):
    return sorted(
        f"notify.{service}"
        for service in hass.services.async_services().get("notify", {})
        if service.startswith("mobile_app_")
    )


def _source_field(rule_type):
    return "entities" if "entities" in _RULE_FIELDS[rule_type] else "entity"


def _rule_defaults(rule_type):
    return {
        marker.schema: marker.default()
        for marker in RULE_SCHEMAS[rule_type].schema
        if marker.default is not vol.UNDEFINED
    }


def _rule_values(rule_type, rule):
    values = {**_rule_defaults(rule_type), **rule}
    for key in _STATE_FIELDS & values.keys():
        values[key] = ", ".join(values[key])
    return values


def _form_values(settings):
    values = {
        "language": settings.get("language", _USES_SYSTEM_LANGUAGE),
        "dashboard_url": settings.get("dashboard_url", MOBILE_PANEL),
    }
    if "recipients" in settings:
        values["recipients"] = settings["recipients"]
    for rule_type in RULE_SCHEMAS:
        if rule_type in REPEATED_RULES:
            values[rule_type] = {
                "rules": [
                    _rule_values(rule_type, rule)
                    for rule in settings.get(rule_type, [])
                ]
            }
        else:
            values[rule_type] = _rule_values(rule_type, settings.get(rule_type, {}))
    return values


def _rule_schema(rule_type):
    fields = {**_RULE_FIELDS[rule_type], "mode": _MODE, "url": _TEXT}
    fields.setdefault("name", _TEXT)
    if rule_type not in REPEATED_RULES:
        # A blank source switches the category off, regardless of its defaults.
        return vol.Schema(
            {vol.Optional(key): selector for key, selector in fields.items()}
        )
    label = "name" if rule_type == "air_quality" else "entity"
    return vol.Schema(
        {
            vol.Optional("rules"): ObjectSelector(
                {
                    "multiple": True,
                    "label_field": label,
                    "translation_key": "rule",
                    **(
                        {"description_field": "co2"}
                        if rule_type == "air_quality"
                        else {}
                    ),
                    "fields": {
                        key: {"selector": selector, "required": key == label}
                        for key, selector in fields.items()
                    },
                }
            ),
        }
    )


def _form_schema(phones, values, show_bulk, expanded):
    fields = {
        vol.Required("recipients"): SelectSelector(
            {
                "options": sorted(set(phones) | set(values.get("recipients", []))),
                "multiple": True,
                "custom_value": True,
            }
        ),
        vol.Required("language", default=_USES_SYSTEM_LANGUAGE): SelectSelector(
            {
                "options": list(
                    dict.fromkeys(
                        [_USES_SYSTEM_LANGUAGE, "en", "de", values["language"]]
                    )
                ),
                "translation_key": "language",
            }
        ),
        vol.Required("dashboard_url", default=MOBILE_PANEL): _TEXT,
    }
    if show_bulk:
        fields[vol.Optional("bulk_sources", default=list)] = SelectSelector(
            {
                "options": _BULK_CHOICES,
                "multiple": True,
                "translation_key": "bulk_sources",
            }
        )
    fields.update(
        {
            vol.Optional(rule_type): section(
                _rule_schema(rule_type), {"collapsed": rule_type not in expanded}
            )
            for rule_type in RULE_SCHEMAS
        }
    )
    return vol.Schema(fields)


def _clean_rule(rule):
    values = {key: value for key, value in rule.items() if value not in ("", None, [])}
    for key in _STATE_FIELDS & values.keys():
        values[key] = values[key].split(",")
    return values


def _options(user_input):
    settings = {key: user_input[key] for key in ("recipients", "dashboard_url")}
    if user_input["language"] != _USES_SYSTEM_LANGUAGE:
        settings["language"] = user_input["language"]
    for rule_type in RULE_SCHEMAS:
        group = user_input.get(rule_type, {})
        if rule_type in REPEATED_RULES:
            rules = group.get("rules", [])
            if not isinstance(rules, list):
                raise vol.Invalid("use a list of rules", path=[rule_type])
            settings[rule_type] = [_clean_rule(rule) for rule in rules]
        elif group.get(_source_field(rule_type)):
            settings[rule_type] = _clean_rule(group)

    validated = CONFIG_SCHEMA({DOMAIN: settings})[DOMAIN]
    if (waste := validated.get("waste")) and isinstance(
        cutoff := waste.get("pickup_cutoff"), time
    ):
        waste["pickup_cutoff"] = cutoff.isoformat()
    return {**validated, SOURCES_REVIEWED: True}


def _form_errors(error):
    path = [part for part in error.path if part != DOMAIN]
    if path and path[0] in RULE_SCHEMAS:
        return {path[0]: "invalid_rule"}
    if path and path[0] == "recipients":
        return {"recipients": "invalid_recipients"}
    if path and path[0] == "dashboard_url":
        return {"dashboard_url": "invalid_path"}
    return {"base": "invalid_settings"}


def _show_settings(flow, step_id, values, errors=None, *, expand=()):
    expanded = set(expand) | (errors or {}).keys()
    schema = _form_schema(_phones(flow.hass), values, step_id == "init", expanded)
    return flow.async_show_form(
        step_id=step_id,
        data_schema=flow.add_suggested_values_to_schema(schema, values),
        errors=errors,
    )


def _prefill_empty_sections(values, suggestions):
    draft = dict(values)
    for rule_type in RULE_SCHEMAS:
        field = "rules" if rule_type in REPEATED_RULES else _source_field(rule_type)
        existing = values[rule_type]
        detected = suggestions[rule_type]
        if not existing.get(field) and detected.get(field):
            draft[rule_type] = {**detected, **existing, field: detected[field]}
    return draft


def _add_air_sources(rules, detected, fields):
    rules = [dict(rule) for rule in rules]
    selected = {
        field: {entity for rule in rules for entity in rule.get(field, ())}
        for field in fields
    }
    by_room = {rule["name"].strip().casefold(): rule for rule in rules}
    for suggestion in detected:
        additions = {
            field: [
                entity
                for entity in suggestion.get(field, ())
                if entity not in selected[field]
            ]
            for field in fields
        }
        if not any(additions.values()):
            continue
        room = suggestion["name"].strip().casefold()
        rule = by_room.get(room)
        if rule is None:
            matches = [
                existing
                for existing in rules
                if any(
                    set(existing.get(field, ())).intersection(suggestion.get(field, ()))
                    for field in _AIR_SOURCE_FIELDS
                )
            ]
            if len(matches) == 1:
                rule = matches[0]
        if rule is None:
            rule = _rule_values(
                "air_quality",
                {
                    key: value
                    for key, value in suggestion.items()
                    if key not in _AIR_SOURCE_FIELDS
                },
            )
            rules.append(rule)
            by_room[room] = rule
        for field, entities in additions.items():
            if entities:
                rule[field] = [*rule.get(field, ()), *entities]
                selected[field].update(entities)
    return rules


def _bulk_add_sources(values, detected, categories, air_fields):
    draft = dict(values)
    for rule_type in categories:
        if not (sources := detected.get(rule_type)):
            continue
        group = values.get(rule_type, {})
        if rule_type in REPEATED_RULES:
            rules = group.get("rules", [])
            configured = {rule["entity"] for rule in rules}
            draft[rule_type] = {
                "rules": [
                    *rules,
                    *(
                        _rule_values(rule_type, rule)
                        for rule in sources
                        if rule["entity"] not in configured
                    ),
                ]
            }
        elif "entities" in sources:
            entities = list(
                dict.fromkeys([*group.get("entities", []), *sources["entities"]])
            )
            draft[rule_type] = {
                **_rule_values(rule_type, {}),
                **group,
                "entities": entities,
            }
        elif not group.get("entity"):
            draft[rule_type] = {
                **_rule_values(rule_type, sources),
                **group,
                "entity": sources["entity"],
            }
    if air_fields and detected["air_quality"]:
        rules = values.get("air_quality", {}).get("rules", [])
        draft["air_quality"] = {
            "rules": _add_air_sources(rules, detected["air_quality"], air_fields)
        }
    return draft


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up one companion per Home Assistant instance."""

    async def async_step_user(self, user_input=None):
        if DOMAIN in self.hass.data:
            return self.async_abort(reason="yaml_configured")
        if user_input is None:
            settings = discover_rules(self.hass)
            phones = _phones(self.hass)
            settings["recipients"] = phones if len(phones) == 1 else []
            return _show_settings(self, "user", _form_values(settings))
        try:
            settings = _options(user_input)
        except vol.Invalid as error:
            return _show_settings(self, "user", user_input, _form_errors(error))

        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="HausPanel Companion", data={}, options=settings
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return CompanionOptionsFlow()


class CompanionOptionsFlow(config_entries.OptionsFlowWithReload):
    """Edit all delivery settings and rules together and reload on save."""

    async def async_step_init(self, user_input=None):
        if user_input is None:
            self.original_options = self.config_entry.options
            values = _form_values(self.original_options)
            if not self.original_options.get(SOURCES_REVIEWED):
                defaults = _form_values(discover_rules(self.hass))
                prefilled = _prefill_empty_sections(values, defaults)
                expanded = [
                    key for key in RULE_SCHEMAS if values[key] != prefilled[key]
                ]
                return _show_settings(self, "init", prefilled, expand=expanded[:2])
            return _show_settings(self, "init", values)
        if choices := user_input.get("bulk_sources"):
            air_fields = _AIR_SOURCE_FIELDS.intersection(choices)
            detected = discover_rules(self.hass, all_air_sensors=air_fields)
            categories = set(choices).intersection(_BULK_CATEGORIES)
            if "all" in choices:
                categories.update(_BULK_CATEGORIES)
                air_fields = _AIR_SOURCE_FIELDS
            values = {
                key: value for key, value in user_input.items() if key != "bulk_sources"
            }
            draft = _bulk_add_sources(values, detected, categories, air_fields)
            expanded = [
                key for key in RULE_SCHEMAS if draft.get(key) != values.get(key)
            ]
            errors = None if expanded else {"base": "no_new_sources"}
            return _show_settings(self, "review", draft, errors, expand=expanded[:2])
        return self._save("init", user_input)

    async def async_step_review(self, user_input):
        return self._save("review", user_input)

    def _save(self, step_id, user_input):
        if self.original_options != self.config_entry.options:
            return self.async_abort(reason="options_changed")
        try:
            settings = _options(user_input)
        except vol.Invalid as error:
            return _show_settings(self, step_id, user_input, _form_errors(error))
        return self.async_create_entry(title="", data=settings)
