"""Load and format text sent to phones."""

import json
from pathlib import Path


def load_catalogs():
    """Read bundled message catalogs once, outside the event loop."""
    return {
        path.stem.casefold(): json.loads(path.read_text(encoding="utf-8"))
        for path in Path(__file__).with_name("locale").glob("*.json")
    }


class Messages:
    """Use the integration override or Home Assistant's current system language."""

    def __init__(self, hass, config, catalogs):
        self.hass = hass
        self.override = config.get("language")
        self.catalogs = catalogs

    def text(self, key, *, fallback=None, **values):
        language = (
            (self.override or self.hass.config.language).casefold().replace("_", "-")
        )
        template = (
            self.catalogs.get(language, {}).get(key)
            or self.catalogs.get(language.split("-", 1)[0], {}).get(key)
            or self.catalogs["en"].get(key)
        )
        if template is None:
            if fallback is not None:
                return fallback
            raise KeyError(key)
        return template.format(**values)

    def number(self, value):
        return f"{value:g}".replace(".", self.text("decimal_separator"))

    def date(self, value):
        return value.strftime(self.text("date_format"))

    def state(self, value):
        state = value.casefold()
        state = {"run": "running", "user_paused": "paused", "pause": "paused"}.get(
            state, state
        )
        return self.text(
            f"state_{state}", fallback=value.replace("_", " ").capitalize()
        )
