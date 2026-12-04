"""Configuration for the HausPanel notification rules."""

import math
import re

import voluptuous as vol
from homeassistant.helpers import config_validation as cv

DOMAIN = "hauspanel_companion"
MOBILE_PANEL = "/iphonepanel"
SOURCES_REVIEWED = "sources_reviewed"


def _unique(values):
    return list(dict.fromkeys(values))


def _path(value):
    value = cv.string(value)
    if (
        not value.startswith("/")
        or value.startswith("//")
        or re.search(r"[\\\s\x00-\x1f]", value)
    ):
        raise vol.Invalid("use a relative Home Assistant URL beginning with /")
    return value


def _number(low, high):
    def finite(value):
        if not math.isfinite(value):
            raise vol.Invalid("use a finite number")
        return value

    return vol.All(vol.Coerce(float), finite, vol.Range(min=low, max=high))


def _entities(*domains):
    return vol.All(cv.ensure_list, [cv.entity_domain(domains)], _unique)


def _states(value):
    normalized = [
        ("on" if state else "off")
        if isinstance(state, bool)
        else cv.string(state).casefold().strip()
        for state in value
    ]
    return _unique([state for state in normalized if state])


STATES = vol.All(cv.ensure_list, _states, vol.Length(min=1))
TARGETS = vol.All(
    cv.ensure_list,
    [vol.Match(r"^notify\.mobile_app_[a-z0-9_]+$")],
    _unique,
    vol.Length(min=1),
)
MODE = vol.In(("notify", "live", "both"))


def _rule(default_mode, fields):
    return vol.Schema(
        {
            vol.Optional("mode", default=default_mode): MODE,
            vol.Optional("name"): cv.string,
            vol.Optional("url"): _path,
            **fields,
        }
    )


def _groups(schema):
    def unique_entities(rules):
        if len({rule["entity"] for rule in rules}) != len(rules):
            raise vol.Invalid("configure each entity only once in this section")
        return rules

    return vol.All(cv.ensure_list, [schema], unique_entities)


FROST = _rule(
    "notify",
    {
        vol.Required("entity"): cv.entity_domain(("weather", "sensor")),
        vol.Optional("threshold_c", default=4): _number(-50, 20),
        vol.Optional("forecast_hours", default=12): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=48)
        ),
        vol.Optional("windows", default=list): _entities(
            "binary_sensor", "sensor", "cover"
        ),
    },
)

AIR = _rule(
    "notify",
    {
        vol.Required("name"): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional("co2", default=list): _entities("sensor"),
        vol.Optional("humidity", default=list): _entities("sensor"),
        vol.Optional("windows", default=list): _entities(
            "binary_sensor", "sensor", "cover"
        ),
        vol.Optional("co2_threshold", default=1400): _number(400, 10000),
        vol.Optional("humidity_threshold", default=70): _number(0, 100),
    },
)

CYCLES = _rule(
    "both",
    {
        vol.Required("entity"): cv.entity_id,
        vol.Optional(
            "active_states",
            default=lambda: [
                "run",
                "running",
                "starting",
                "ending",
                "active",
                "washing",
                "drying",
                "spinning",
                "rinsing",
                "paused",
                "user_paused",
                "pause",
                "interrupted",
            ],
        ): STATES,
        vol.Optional(
            "complete_states", default=lambda: ["finished", "clean", "anti_wrinkle"]
        ): STATES,
        vol.Optional("progress"): cv.entity_id,
        vol.Optional("end_time"): cv.entity_id,
    },
)

POWER = _rule(
    "both",
    {
        vol.Required("entity"): cv.entity_id,
        vol.Optional(
            "on_backup_states",
            default=lambda: ["ob", "on_battery", "on battery", "on"],
        ): STATES,
        vol.Optional(
            "mains_states", default=lambda: ["ol", "online", "on_line", "off"]
        ): STATES,
        vol.Optional("charge"): cv.entity_id,
        vol.Optional("low_charge_threshold"): _number(0, 100),
    },
)


REPEATED_RULES = {"air_quality", "alarms", "cycles", "power", "media"}

RULE_SCHEMAS = {
    "waste": _rule(
        "notify",
        {
            vol.Required("entities"): vol.All(
                _entities("calendar", "sensor"), vol.Length(min=1)
            ),
            vol.Optional("days_ahead", default=1): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=30)
            ),
            vol.Optional("pickup_cutoff"): cv.time,
        },
    ),
    "weather_warnings": _rule(
        "both",
        {
            vol.Required("entities"): vol.All(
                _entities("sensor", "binary_sensor"), vol.Length(min=1)
            ),
            vol.Optional("minimum_level", default=1): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=4)
            ),
        },
    ),
    "frost": FROST,
    "air_quality": AIR,
    "batteries": _rule(
        "notify",
        {
            vol.Required("entities"): vol.All(
                _entities("sensor", "binary_sensor"), vol.Length(min=1)
            ),
            vol.Optional("threshold", default=20): _number(0, 100),
        },
    ),
    "alarms": _rule(
        "both",
        {
            vol.Required("entity"): cv.entity_domain(
                ("alarm_control_panel", "binary_sensor")
            ),
            vol.Optional("active_states"): STATES,
        },
    ),
    "cycles": CYCLES,
    "power": POWER,
    "parcels": _rule(
        "both",
        {
            vol.Required("entities"): vol.All(_entities("sensor"), vol.Length(min=1)),
        },
    ),
    "media": _rule(
        "live", {vol.Required("entity"): cv.entity_domain(("media_player",))}
    ),
}


def _rule_fields():
    for section, schema in RULE_SCHEMAS.items():
        if section == "air_quality":
            yield vol.Optional(section, default=list), vol.All(cv.ensure_list, [schema])
        elif section in REPEATED_RULES:
            yield vol.Optional(section, default=list), _groups(schema)
        else:
            yield vol.Optional(section), schema


def _validate(config):
    air_names = set()
    for index, rule in enumerate(config["air_quality"]):
        name = rule["name"].casefold().strip()
        if not name or name in air_names:
            raise vol.Invalid(
                "each air_quality rule needs a unique room name",
                path=["air_quality", index, "name"],
            )
        if not (rule["co2"] or rule["humidity"]):
            raise vol.Invalid(
                "each air_quality rule needs a co2 or humidity entity",
                path=["air_quality", index, "co2"],
            )
        air_names.add(name)
    for group, active, terminal in (
        ("cycles", "active_states", "complete_states"),
        ("power", "on_backup_states", "mains_states"),
    ):
        for index, rule in enumerate(config[group]):
            if set(rule[active]) & set(rule[terminal]):
                raise vol.Invalid(
                    f"{group} active and terminal states cannot overlap",
                    path=[group, index, active],
                )
            if (
                group == "power"
                and "low_charge_threshold" in rule
                and "charge" not in rule
            ):
                raise vol.Invalid(
                    "low_charge_threshold requires a charge entity",
                    path=[group, index, "charge"],
                )
    return config


CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN): vol.All(
            vol.Schema(
                {
                    vol.Required("recipients"): TARGETS,
                    vol.Optional("language"): vol.All(
                        cv.string, str.strip, vol.Length(min=1)
                    ),
                    vol.Optional("dashboard_url", default=MOBILE_PANEL): _path,
                    **dict(_rule_fields()),
                }
            ),
            _validate,
        ),
    },
    extra=vol.ALLOW_EXTRA,
)


def entity_ids(config):
    """Return the state sources configured for the companion."""
    ids = set()
    for group in RULE_SCHEMAS:
        rules = config.get(group, [])
        for rule in rules if isinstance(rules, list) else [rules]:
            for key in ("entities", "windows", "co2", "humidity"):
                ids.update(rule.get(key, ()))
            for key in ("entity", "progress", "end_time", "charge"):
                if key in rule:
                    ids.add(rule[key])
    return ids
