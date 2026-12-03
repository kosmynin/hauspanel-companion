"""Home Assistant setup and rule configuration for HausPanel Companion."""

from datetime import time

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    NumberSelector,
    SelectSelector,
    TextSelector,
    TimeSelector,
)

from .config import CONFIG_SCHEMA, DOMAIN, MOBILE_PANEL, REPEATED_RULES, RULE_SCHEMAS

_USES_SYSTEM_LANGUAGE = "system"
_STATE_FIELDS = {"active_states", "complete_states", "on_backup_states", "mains_states"}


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


def _general_schema(hass):
    recipients = hass.services.async_services().get("notify", {})
    return vol.Schema(
        {
            vol.Required("recipients"): SelectSelector(
                {
                    "options": sorted(
                        f"notify.{service}"
                        for service in recipients
                        if service.startswith("mobile_app_")
                    ),
                    "multiple": True,
                    "custom_value": True,
                }
            ),
            vol.Required("language", default=_USES_SYSTEM_LANGUAGE): SelectSelector(
                {
                    "options": [_USES_SYSTEM_LANGUAGE, "en", "de"],
                    "translation_key": "language",
                }
            ),
            vol.Required("dashboard_url", default=MOBILE_PANEL): _TEXT,
        }
    )


def _general_settings(user_input):
    data = dict(user_input)
    if data["language"] == _USES_SYSTEM_LANGUAGE:
        data.pop("language")
    return data


def _options(settings):
    validated = CONFIG_SCHEMA({DOMAIN: settings})[DOMAIN]
    if waste := validated.get("waste"):
        if isinstance(cutoff := waste.get("pickup_cutoff"), time):
            waste["pickup_cutoff"] = cutoff.isoformat()
    return validated


def _form_errors(error, fields):
    field = next((part for part in reversed(error.path) if part in fields), None)
    return {field: "invalid_value"} if field in fields else {"base": "invalid_settings"}


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up one companion per Home Assistant instance."""

    async def async_step_user(self, user_input=None):
        if DOMAIN in self.hass.data:
            return self.async_abort(reason="yaml_configured")
        errors = {}
        schema = _general_schema(self.hass)
        if user_input is not None:
            try:
                settings = _options(_general_settings(user_input))
            except vol.Invalid as error:
                errors = _form_errors(error, schema.schema)
            else:
                await self.async_set_unique_id(DOMAIN)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="HausPanel Companion", data={}, options=settings
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return CompanionOptionsFlow()


class CompanionOptionsFlow(config_entries.OptionsFlowWithReload):
    """Edit delivery settings or individual rules and reload the companion on save."""

    async def async_step_init(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="init",
                data_schema=vol.Schema(
                    {
                        vol.Required("section"): SelectSelector(
                            {
                                "options": ["general", *RULE_SCHEMAS],
                                "translation_key": "sections",
                            }
                        ),
                    }
                ),
            )

        self.settings = dict(self.config_entry.options)
        self.section = user_input["section"]
        if self.section == "general":
            return await self.async_step_general()

        rules = self.settings.get(self.section)
        self.rules = (
            list(rules) if self.section in REPEATED_RULES else [rules] if rules else []
        )
        if not self.rules:
            return await self.async_step_add_rule()
        return await self.async_step_manage()

    async def async_step_manage(self, user_input=None):
        actions = ["edit_rule", "remove_rule"]
        if self.section in REPEATED_RULES:
            actions.insert(0, "add_rule")
        return self.async_show_menu(step_id="manage", menu_options=actions)

    async def async_step_general(self, user_input=None):
        errors = {}
        schema = _general_schema(self.hass)
        if user_input is not None:
            settings = {
                key: value for key, value in self.settings.items() if key != "language"
            }
            settings.update(_general_settings(user_input))
            try:
                options = _options(settings)
            except vol.Invalid as error:
                errors = _form_errors(error, schema.schema)
            else:
                return self._finish(options)
        return self.async_show_form(
            step_id="general",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input if user_input is not None else self.settings
            ),
            errors=errors,
        )

    async def async_step_add_rule(self, user_input=None):
        self.index = None
        return await self.async_step_rule()

    async def async_step_edit_rule(self, user_input=None):
        if len(self.rules) == 1:
            self.index = 0
        elif user_input is not None:
            self.index = int(user_input["rule"])
        else:
            return self.async_show_form(
                step_id="edit_rule", data_schema=self._rule_picker()
            )
        return await self.async_step_rule()

    async def async_step_remove_rule(self, user_input=None):
        if user_input is None:
            return self.async_show_form(
                step_id="remove_rule", data_schema=self._rule_picker()
            )
        rules = list(self.rules)
        del rules[int(user_input["rule"])]
        return self._finish(_options(self._with_rules(rules)))

    async def async_step_rule(self, user_input=None):
        fields = {**_RULE_FIELDS[self.section], "mode": _MODE, "url": _TEXT}
        fields.setdefault("name", _TEXT)
        markers = {
            marker.schema: marker for marker in RULE_SCHEMAS[self.section].schema
        }
        # Text inputs display state lists as comma-separated values.
        defaults = {
            key: marker.default()
            for key, marker in markers.items()
            if marker.default is not vol.UNDEFINED
        }
        # Copy validators into fresh markers so list defaults never enter text inputs.
        schema = vol.Schema(
            {
                (
                    vol.Required(key)
                    if isinstance(markers[key], vol.Required)
                    else vol.Optional(key)
                ): selector
                for key, selector in fields.items()
            }
        )
        errors = {}
        if user_input is not None:
            rule = {
                key: value
                for key, value in user_input.items()
                if value not in ("", None, [])
            }
            for key in _STATE_FIELDS & rule.keys():
                rule[key] = rule[key].split(",")
            rules = list(self.rules)
            if self.index is None:
                rules.append(rule)
            else:
                rules[self.index] = rule
            try:
                options = _options(self._with_rules(rules))
            except vol.Invalid as error:
                errors = _form_errors(error, fields)
            else:
                return self._finish(options)

        if self.index is not None:
            defaults.update(self.rules[self.index])
        for key in _STATE_FIELDS & defaults.keys():
            defaults[key] = ", ".join(defaults[key])
        return self.async_show_form(
            step_id="rule",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input if user_input is not None else defaults
            ),
            errors=errors,
        )

    def _rule_picker(self):
        choices = []
        for index, rule in enumerate(self.rules):
            source = rule.get("entity") or ", ".join(rule.get("entities", ()))
            name = rule.get("name") or source
            label = f"{name} · {source}" if source and source != name else name
            choices.append({"value": str(index), "label": label})
        marker = (
            vol.Required("rule", default="0")
            if len(choices) == 1
            else vol.Required("rule")
        )
        return vol.Schema({marker: SelectSelector({"options": choices})})

    def _with_rules(self, rules):
        settings = dict(self.settings)
        if self.section in REPEATED_RULES:
            settings[self.section] = rules
        elif rules:
            settings[self.section] = rules[0]
        else:
            settings.pop(self.section)
        return settings

    def _finish(self, options):
        if self.settings != self.config_entry.options:
            return self.async_abort(reason="options_changed")
        return self.async_create_entry(title="", data=options)
