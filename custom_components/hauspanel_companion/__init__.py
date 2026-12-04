"""Send Home Assistant Companion notifications from HausPanel-related entities."""

import asyncio
import logging
from datetime import datetime, time, timedelta

from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
)
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .config import CONFIG_SCHEMA as CONFIG_SCHEMA
from .config import DOMAIN, SOURCES_REVIEWED, entity_ids
from .delivery import Delivery
from .messages import load_catalogs
from .rules import Rules

_LOGGER = logging.getLogger(__name__)
_REFRESH_INTERVAL = timedelta(minutes=15)
_CACHE_TTL = _REFRESH_INTERVAL * 2


async def async_setup(hass, config):
    """Set up an existing YAML configuration, if present."""
    if DOMAIN in config:
        await _async_start(hass, config[DOMAIN])
    return True


async def async_setup_entry(hass, entry):
    """Start the companion using options configured through Home Assistant."""
    if DOMAIN in hass.data:
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="yaml_configured"
        )
    settings = dict(entry.options)
    settings.pop(SOURCES_REVIEWED, None)
    settings = CONFIG_SCHEMA({DOMAIN: settings})[DOMAIN]
    entry.runtime_data = await _async_start(hass, settings)
    return True


async def async_unload_entry(hass, entry):
    """Stop listening and flush delivery state before an options reload."""
    await entry.runtime_data.stop()
    hass.data.pop(DOMAIN)
    return True


async def _async_start(hass, settings):
    store = Store(hass, 1, f"{DOMAIN}.delivery")
    runtime = Runtime(
        hass,
        settings,
        Delivery(hass, store, settings["recipients"], await store.async_load()),
        await hass.async_add_executor_job(load_catalogs),
    )
    hass.data[DOMAIN] = runtime
    runtime.unsub.append(async_at_started(hass, runtime.start))
    return runtime


class Runtime:
    """Watch configured inputs, refresh remote data and serialize delivery."""

    def __init__(self, hass, config, delivery, catalogs):
        self.hass = hass
        self.config = config
        self.delivery = delivery
        self.rules = Rules(hass, config, catalogs)
        self.sources = entity_ids(config)
        self.calendars = [
            entity
            for entity in config.get("waste", {}).get("entities", ())
            if entity.startswith("calendar.")
        ]
        self.weather = config.get("frost", {}).get("entity", "")
        self.cache = {}
        self.unsub = []
        self.refresh_task = None
        self.delivery_task = None
        self.scheduled = None
        self.pending = False
        self.stopped = False

    @callback
    def start(self, _hass):
        self.unsub.extend(
            [
                self.hass.bus.async_listen(
                    EVENT_STATE_CHANGED, self.state_changed, event_filter=self.relevant
                ),
                self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self.schedule),
                self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self.stop),
                async_track_time_interval(
                    self.hass, self.schedule, timedelta(minutes=1)
                ),
            ]
        )
        if self.calendars or self.weather.startswith("weather."):
            self.unsub.append(
                async_track_time_interval(self.hass, self.refresh, _REFRESH_INTERVAL)
            )
            self.refresh()
        self.schedule()

    @callback
    def relevant(self, data):
        return data["entity_id"] in self.sources

    @callback
    def state_changed(self, event):
        if event.data["entity_id"] in self.calendars:
            self.refresh()
        self.schedule()

    async def stop(self, _event=None):
        if self.stopped:
            return
        self.stopped = True
        self.pending = False
        for unsubscribe in self.unsub:
            unsubscribe()
        self.unsub.clear()
        if self.scheduled:
            self.scheduled()
            self.scheduled = None
        if self.refresh_task:
            self.refresh_task.cancel()
        tasks = [task for task in (self.refresh_task, self.delivery_task) if task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.delivery.store.async_save(self.delivery.sent)

    @callback
    def schedule(self, _now=None):
        if self.stopped:
            return
        self.pending = True
        if self.scheduled is None and (
            self.delivery_task is None or self.delivery_task.done()
        ):
            self.scheduled = async_call_later(self.hass, 2, self.deliver)

    @callback
    def deliver(self, _now):
        self.scheduled = None
        if self.stopped:
            return
        self.delivery_task = self.hass.async_create_task(
            self.async_deliver(), f"{DOMAIN} delivery"
        )

    async def async_deliver(self):
        while self.pending:
            self.pending = False
            now = dt_util.now()
            cached = {
                entity: entries
                for entity, (fetched, entries) in self.cache.items()
                if now - fetched <= _CACHE_TTL
                and (entity not in self.calendars or fetched.date() == now.date())
            }
            groups = self.rules.evaluate(now, cached)
            await self.delivery.reconcile(int(now.timestamp()), groups)

    @callback
    def refresh(self, _now=None):
        if self.stopped:
            return
        if self.refresh_task is None or self.refresh_task.done():
            self.refresh_task = self.hass.async_create_task(
                self.async_refresh(), f"{DOMAIN} sources"
            )

    async def async_refresh(self):
        now = dt_util.now()
        sources = []
        if self.calendars:
            start = datetime.combine(now.date(), time.min, now.tzinfo)
            end = datetime.combine(
                now.date() + timedelta(days=self.config["waste"]["days_ahead"] + 1),
                time.min,
                now.tzinfo,
            )
            sources.extend(
                self.fetch(
                    entity,
                    "get_events",
                    {
                        "start_date_time": start.isoformat(),
                        "end_date_time": end.isoformat(),
                    },
                    "events",
                    now,
                )
                for entity in self.calendars
            )
        if self.weather.startswith("weather."):
            sources.append(
                self.fetch(
                    self.weather, "get_forecasts", {"type": "hourly"}, "forecast", now
                )
            )
        await asyncio.gather(*sources)
        self.schedule()

    async def fetch(self, entity, action, data, result_key, now):
        try:
            async with asyncio.timeout(30):
                result = await self.hass.services.async_call(
                    entity.split(".", 1)[0],
                    action,
                    {**data, "entity_id": entity},
                    blocking=True,
                    return_response=True,
                )
        except (HomeAssistantError, TimeoutError) as error:
            _LOGGER.debug("Could not refresh %s: %s", entity, error)
            return
        rows = (result or {}).get(entity, {}).get(result_key)
        if isinstance(rows, list):
            self.cache[entity] = (now, [row for row in rows if isinstance(row, dict)])
