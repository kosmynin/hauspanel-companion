"""Exercise the rule lifecycle against Home Assistant Core's state and service APIs."""

from datetime import datetime
from pathlib import Path
from string import Formatter
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from zoneinfo import ZoneInfo

from homeassistant import bootstrap, config_entries, data_entry_flow, loader
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.data_entry_flow import FlowManagerIndexView
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util

from custom_components.hauspanel_companion.config import (
    CONFIG_SCHEMA,
    DOMAIN,
    SOURCES_REVIEWED,
)
from custom_components.hauspanel_companion.delivery import Delivery
from custom_components.hauspanel_companion.messages import load_catalogs
from custom_components.hauspanel_companion.rules import Rules

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 3, 10, tzinfo=ZoneInfo("Europe/Berlin"))


class CompanionTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.hass.config_entries = config_entries.ConfigEntries(self.hass, {})
        loader.async_setup(self.hass)
        Path(directory.name, "custom_components").symlink_to(
            ROOT / "custom_components", target_is_directory=True
        )
        self.addAsyncCleanup(self.hass.async_stop, force=True)
        self.assertTrue(await bootstrap.async_load_base_functionality(self.hass))
        self.config = CONFIG_SCHEMA(
            {DOMAIN: yaml_util.load_yaml(ROOT / "hauspanel_companion.example.yaml")}
        )[DOMAIN]
        self.catalogs = await self.hass.async_add_executor_job(load_catalogs)
        self.calls = []

        @callback
        def capture(call):
            self.calls.append(dict(call.data))

        self.hass.services.async_register("notify", "mobile_app_your_phone", capture)

    def set(self, entity, value, **attributes):
        self.hass.states.async_set(entity, str(value), attributes)

    async def test_translation_catalogs_use_matching_placeholders(self):
        english = self.catalogs["en"]
        german = self.catalogs["de"]
        self.assertEqual(english.keys(), german.keys())
        formatter = Formatter()
        for key in english:
            self.assertEqual(
                {field for _, field, _, _ in formatter.parse(english[key]) if field},
                {field for _, field, _, _ in formatter.parse(german[key]) if field},
                key,
            )

    async def test_message_language_follows_home_assistant_with_override_and_fallback(
        self,
    ):
        self.set("weather.home", "cloudy", temperature_unit="°C")
        self.set("sensor.washer_operation_state", "rinsing")
        now = NOW.replace(hour=21)
        data = {
            "weather.home": [{"datetime": "2026-12-04T05:00:00Z", "temperature": 3.5}],
            "calendar.waste_collection": [
                {"start": "2026-12-04", "summary": "Biotonne"}
            ],
        }
        rules = Rules(self.hass, self.config, self.catalogs)
        self.assertEqual(
            rules.evaluate(now, data)["frost"].active["frost"].title, "Frost warning"
        )

        await self.hass.config.async_update(language="de")
        german = rules.evaluate(now, data)
        self.assertEqual(
            german["frost"].active["frost"].message,
            "3,5 °C morgen um 06:00 Uhr erwartet",
        )
        self.assertEqual(
            german["waste"].active["2026-12-04"].message, "Morgen · Biotonne"
        )
        self.assertEqual(
            german["cycles:sensor.washer_operation_state"].active["cycle"].message,
            "Spült",
        )

        await self.hass.config.async_update(language="fr")
        self.assertEqual(
            rules.evaluate(now, data)["frost"].active["frost"].message,
            "3.5 °C forecast tomorrow at 06:00",
        )
        override = Rules(self.hass, {**self.config, "language": "de-CH"}, self.catalogs)
        self.assertEqual(
            override.evaluate(now, data)["frost"].active["frost"].title, "Frostwarnung"
        )

    async def test_thresholds_use_hauspanel_values(self):
        self.set("sensor.living_room_co2", 1400)
        self.set("sensor.living_room_humidity", 70)
        self.set("binary_sensor.living_room_window", "off")
        self.set("sensor.front_door_battery", 20)
        self.set("binary_sensor.hall_detector_battery_low", "on")
        self.set("weather.home", "cloudy", temperature_unit="°F")
        self.set(
            "sensor.dwd_current_warning_level",
            3,
            warning_1_headline="Storm",
            warning_1_level=3,
        )
        self.set("alarm_control_panel.home", "triggered")
        self.set("sensor.ups_status_data", "OB DISCHRG LB")
        self.set("sensor.ups_battery_charge", 20)
        fetched = {
            "weather.home": [
                {"datetime": "2026-12-03T11:00:00+01:00", "temperature": 39.2}
            ],
            "calendar.waste_collection": [{"start": "2026-12-04", "summary": "Paper"}],
        }
        rules = Rules(self.hass, self.config, self.catalogs)
        groups = rules.evaluate(NOW, fetched)
        self.assertIn("CO₂ 1400", groups["air:living room"].active["room"].message)
        self.assertIn("Humidity 70", groups["air:living room"].active["room"].message)
        self.assertEqual(len(groups["batteries"].active), 2)
        self.assertEqual(
            groups["frost"].active["frost"].message, "4 °C forecast at 11:00"
        )
        self.assertIn("Tomorrow", groups["waste"].active["2026-12-04"].message)
        self.assertTrue(
            groups["weather:sensor.dwd_current_warning_level"].active["warning"].urgent
        )
        self.assertTrue(
            groups["alarms:alarm_control_panel.home"].active["alarm"].urgent
        )
        self.assertEqual(
            groups["power:sensor.ups_status_data"].active["power"].progress, 20
        )
        self.assertIn("charge", groups["power:sensor.ups_status_data"].active)

        self.set("binary_sensor.living_room_window", "tilted")
        self.set("sensor.ups_status_data", "OL CHRG")
        groups = rules.evaluate(NOW, fetched)
        self.assertFalse(groups["air:living room"].active)
        self.assertTrue(groups["frost"].active)
        self.assertEqual(
            groups["power:sensor.ups_status_data"].completed["power"],
            "Mains power restored",
        )

    async def test_overnight_frost_includes_the_local_forecast_time(self):
        self.set("weather.home", "cloudy", temperature_unit="°C")
        now = NOW.replace(hour=21, minute=30)
        forecast = {
            "weather.home": [{"datetime": "2026-12-04T05:00:00Z", "temperature": 4}]
        }
        rules = Rules(self.hass, self.config, self.catalogs)
        self.assertEqual(
            rules.evaluate(now, forecast)["frost"].active["frost"].message,
            "4 °C forecast tomorrow at 06:00",
        )

        window = "binary_sensor.bedroom_window"
        with_window = {**self.config["frost"], "windows": [window]}
        self.set(window, "off")
        self.assertFalse(rules.frost(with_window, now, forecast).active)
        self.set(window, "tilted")
        self.assertIn(
            "Windows open",
            rules.frost(with_window, now, forecast).active["frost"].message,
        )
        forecast["weather.home"][0]["temperature"] = 4.1
        self.assertFalse(rules.evaluate(now, forecast)["frost"].active)

    async def test_waste_uses_hauspanel_bin_colors_in_phone_payloads(self):
        self.config["waste"]["mode"] = "both"
        rules = Rules(self.hass, self.config, self.catalogs)
        delivery = Delivery(
            self.hass,
            Store(self.hass, 1, "test.delivery"),
            self.config["recipients"],
            {},
        )
        calendar = [
            {"start": "2026-12-03", "summary": "Gelbe Tonne"},
            {"start": "2026-12-04", "summary": "Paper"},
        ]
        fetched = {"calendar.waste_collection": calendar}
        groups = rules.evaluate(NOW, fetched)
        self.assertEqual(groups["waste"].active["2026-12-03"].icon_color, "#f6c945")
        self.assertEqual(groups["waste"].active["2026-12-04"].icon_color, "#4ea5f5")
        await delivery.reconcile(int(NOW.timestamp()), groups)

        paper_calls = [
            call["data"] for call in self.calls if call["message"] == "Tomorrow · Paper"
        ]
        self.assertEqual(len(paper_calls), 2)
        self.assertTrue(all(call["color"] == "#4ea5f5" for call in paper_calls))
        activity = next(call for call in paper_calls if call.get("live_update"))
        self.assertEqual(activity["notification_icon_color"], "#4ea5f5")

        calendar.append({"start": "2026-12-04", "summary": "Biomüll"})
        mixed = rules.evaluate(NOW, fetched)["waste"].active["2026-12-04"]
        self.assertEqual(mixed.message, "Tomorrow · Biomüll, Paper")
        self.assertEqual(mixed.icon_color, "#c7cdd0")

    async def test_loaded_integration_fetches_services_and_routes_phone_payloads(self):
        @callback
        def forecast(call):
            return {call.data["entity_id"]: {"forecast": []}}

        @callback
        def calendar(call):
            return {call.data["entity_id"]: {"events": []}}

        self.hass.services.async_register(
            "weather",
            "get_forecasts",
            forecast,
            supports_response=SupportsResponse.ONLY,
        )
        self.hass.services.async_register(
            "calendar", "get_events", calendar, supports_response=SupportsResponse.ONLY
        )
        self.assertTrue(
            await async_setup_component(self.hass, DOMAIN, {DOMAIN: self.config})
        )
        await self.hass.async_start()
        flow = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        self.assertEqual(flow["reason"], "yaml_configured")
        self.set("media_player.living_room_tv", "playing", media_title="Radio")
        self.set("media_player.kitchen_speaker", "playing", media_title="News")
        self.set("sensor.washer_operation_state", "running")
        self.set("sensor.washer_progress", 40)
        runtime = self.hass.data[DOMAIN]
        await self.hass.async_block_till_done()
        self.assertIn("calendar.waste_collection", runtime.cache)
        self.assertIn("weather.home", runtime.cache)
        self.assertTrue(runtime.pending)
        await runtime.async_deliver()
        urls = {call["data"]["url"] for call in self.calls}
        self.assertIn("/dashboard-remotes/living-room", urls)
        self.assertIn(
            "/iphonepanel?more-info-entity-id=media_player.kitchen_speaker", urls
        )
        start = next(call for call in self.calls if call["data"].get("progress") == 40)
        self.assertTrue(start["data"]["live_update"])

        self.calls.clear()
        self.set("sensor.washer_operation_state", "unavailable")
        self.set("media_player.living_room_tv", "paused")
        await self.hass.async_block_till_done()
        await runtime.async_deliver()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["message"], "clear_notification")
        self.assertNotEqual(self.calls[0]["data"]["tag"], start["data"]["tag"])

        self.calls.clear()
        await self.hass.config.async_update(language="de")
        await self.hass.async_block_till_done()
        self.assertTrue(runtime.pending)
        self.set("sensor.washer_operation_state", "finished")
        await self.hass.async_block_till_done()
        await runtime.async_deliver()
        clear, completion = self.calls
        self.assertEqual(clear["data"]["tag"], start["data"]["tag"])
        self.assertEqual(completion["message"], "Programm beendet")
        self.assertNotEqual(completion["data"]["tag"], start["data"]["tag"])

    def form_data(self, manager, flow):
        def populated(fields):
            values = {}
            for field in fields:
                name = field["name"]
                if "suggested_value" in field.get("description", {}):
                    values[name] = field["description"]["suggested_value"]
                elif "default" in field:
                    values[name] = field["default"]
                elif field.get("type") == "expandable":
                    children = populated(field["schema"])
                    if field["required"] or children:
                        values[name] = children
            return values

        schema = FlowManagerIndexView(manager)._prepare_result_json(flow)["data_schema"]
        return populated(schema)

    async def test_setup_fills_all_categories_from_enabled_sources(self):
        await self.hass.async_start()
        room = ar.async_get(self.hass).async_create("Living room")
        entities = er.async_get(self.hass)
        hidden_co2 = entities.async_get_or_create(
            "sensor",
            "mqtt",
            "co2",
            suggested_object_id="hidden_co2",
            hidden_by=er.RegistryEntryHider.USER,
            original_device_class="carbon_dioxide",
            unit_of_measurement="ppm",
        )
        entities.async_update_entity(hidden_co2.entity_id, area_id=room.id)
        self.set(hidden_co2.entity_id, 1500)
        window = entities.async_get_or_create(
            "binary_sensor",
            "mqtt",
            "window",
            suggested_object_id="hidden_window",
            hidden_by=er.RegistryEntryHider.USER,
            original_device_class="window",
        )
        entities.async_update_entity(window.entity_id, area_id=room.id)
        self.set(window.entity_id, "off")
        disabled = entities.async_get_or_create(
            "sensor",
            "mqtt",
            "disabled",
            suggested_object_id="disabled_battery",
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        self.set(
            disabled.entity_id, 10, device_class="battery", unit_of_measurement="%"
        )

        self.set("calendar.waste_collection", "off")
        self.set("calendar.work", "off")
        self.set("weather.home", "cloudy", supported_features=3)
        self.set("weather.second_location", "cloudy", supported_features=2)
        self.set("sensor.dwd_current_warning_level", 0)
        self.set("sensor.indoor_temperature", 20, device_class="temperature")
        self.set(
            "sensor.front_door_battery",
            15,
            device_class="battery",
            unit_of_measurement="%",
        )
        self.set("alarm_control_panel.home", "disarmed")
        self.set("binary_sensor.motion", "on", device_class="motion")
        self.set("binary_sensor.smoke_alarm", "off", device_class="smoke")
        self.set("sensor.washer_operation_state", "idle")
        self.set("sensor.washer_progress", 50, unit_of_measurement="%")
        self.set("sensor.washer_finish_time", "2026-12-03T11:00:00+01:00")
        self.set("sensor.ups_status_data", "OL")
        self.set("sensor.ups_battery_charge", 90, unit_of_measurement="%")
        self.set("sensor.parcel_aggregator_incoming", 0, parcels=[])
        self.set("sensor.parcel_aggregator_delivered", 0, parcels=[])
        self.set("media_player.living_room_tv", "off")

        manager = self.hass.config_entries
        flow = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        self.assertEqual(flow["step_id"], "user")
        form = self.form_data(manager.flow, flow)
        self.assertEqual(form["recipients"], ["notify.mobile_app_your_phone"])
        self.assertEqual(form["waste"]["entities"], ["calendar.waste_collection"])
        self.assertEqual(form["waste"]["days_ahead"], 1)
        self.assertEqual(
            form["weather_warnings"]["entities"], ["sensor.dwd_current_warning_level"]
        )
        self.assertEqual(form["frost"]["entity"], "weather.home")
        self.assertEqual(form["frost"]["threshold_c"], 4)
        air = form["air_quality"]["rules"][0]
        self.assertEqual(air["co2"], [hidden_co2.entity_id])
        self.assertEqual(air["windows"], [window.entity_id])
        self.assertEqual(air["co2_threshold"], 1400)
        self.assertEqual(form["batteries"]["entities"], ["sensor.front_door_battery"])
        self.assertEqual(
            [rule["entity"] for rule in form["alarms"]["rules"]],
            ["alarm_control_panel.home", "binary_sensor.smoke_alarm"],
        )
        self.assertEqual(
            form["cycles"]["rules"][0]["progress"], "sensor.washer_progress"
        )
        self.assertEqual(
            form["cycles"]["rules"][0]["end_time"], "sensor.washer_finish_time"
        )
        self.assertEqual(
            form["power"]["rules"][0]["charge"], "sensor.ups_battery_charge"
        )
        self.assertEqual(form["power"]["rules"][0]["low_charge_threshold"], 20)
        self.assertEqual(len(form["parcels"]["entities"]), 2)
        self.assertEqual(
            form["media"]["rules"][0]["entity"], "media_player.living_room_tv"
        )
        self.assertFalse(form["frost"]["windows"])

        result = await manager.flow.async_configure(flow["flow_id"], form)
        self.assertEqual(result["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        entry = result["result"]
        self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)
        self.assertNotIn("language", entry.options)
        self.assertIn(hidden_co2.entity_id, entry.runtime_data.sources)
        self.assertNotIn(disabled.entity_id, entry.runtime_data.sources)
        await entry.runtime_data.async_deliver()
        self.assertTrue(any("CO₂ 1500" in call["message"] for call in self.calls))

    async def test_setup_leaves_recipients_unselected_when_multiple_phones_exist(self):
        @callback
        def capture(call):
            self.calls.append(dict(call.data))

        self.hass.services.async_register("notify", "mobile_app_second_phone", capture)
        manager = self.hass.config_entries.flow
        flow = await manager.async_init(DOMAIN, context={"source": "user"})
        form = self.form_data(manager, flow)
        self.assertEqual(form["recipients"], [])
        retry = await manager.async_configure(flow["flow_id"], form)
        self.assertEqual(retry["errors"], {"recipients": "invalid_recipients"})

    async def test_unified_options_keep_existing_rules_and_validate_the_whole_form(
        self,
    ):
        await self.hass.async_start()
        manager = self.hass.config_entries
        flow = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        data = {
            "recipients": ["notify.mobile_app_your_phone"],
            "language": "de",
            "dashboard_url": "/iphonepanel",
            "waste": {
                "entities": ["calendar.waste_collection"],
                "pickup_cutoff": "12:00",
            },
            "cycles": {
                "rules": [
                    {
                        "entity": "sensor.washer_operation_state",
                        "active_states": "running, rinsing",
                    }
                ]
            },
            "media": {
                "rules": [
                    {
                        "entity": "media_player.living_room_tv",
                        "url": "/dashboard-remotes/living-room",
                    }
                ]
            },
        }
        result = await manager.flow.async_configure(flow["flow_id"], data)
        entry = result["result"]
        await self.hass.async_block_till_done()
        runtime = entry.runtime_data
        self.assertEqual(entry.options["waste"]["pickup_cutoff"], "12:00:00")
        self.assertEqual(
            entry.options["cycles"][0]["active_states"], ["running", "rinsing"]
        )

        self.set("weather.home", "cloudy", supported_features=2)
        self.set(
            "sensor.front_door_battery",
            55,
            device_class="battery",
            unit_of_measurement="%",
        )
        self.set("media_player.kitchen_speaker", "off")
        flow = await manager.options.async_init(entry.entry_id)
        self.assertEqual(flow["step_id"], "init")
        form = self.form_data(manager.options, flow)
        self.assertNotIn("entity", form["frost"])
        self.assertEqual(
            form["cycles"]["rules"][0]["active_states"], "running, rinsing"
        )
        form["cycles"]["rules"].append({"entity": "sensor.washer_operation_state"})
        rejected = await manager.options.async_configure(flow["flow_id"], form)
        self.assertEqual(rejected["errors"], {"cycles": "invalid_rule"})
        self.assertIs(entry.runtime_data, runtime)

        form["cycles"]["rules"] = [
            {"entity": "sensor.dishwasher_status", "name": "Geschirrspüler"}
        ]
        form["language"] = "system"
        form["bulk_sources"] = ["frost", "batteries"]
        review = await manager.options.async_configure(flow["flow_id"], form)
        self.assertEqual(review["step_id"], "review")
        prefilled = self.form_data(manager.options, review)
        self.assertEqual(prefilled["frost"]["entity"], "weather.home")
        self.assertEqual(prefilled["media"]["rules"], form["media"]["rules"])
        self.assertEqual(entry.options["language"], "de")
        saved = await manager.options.async_configure(flow["flow_id"], prefilled)
        self.assertEqual(saved["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        self.assertTrue(runtime.stopped)
        self.assertNotIn("language", entry.options)
        self.assertEqual(entry.options["cycles"][0]["name"], "Geschirrspüler")
        self.assertNotIn("sensor.washer_operation_state", entry.runtime_data.sources)
        self.assertIn("sensor.dishwasher_status", entry.runtime_data.sources)
        self.assertEqual(entry.runtime_data.config["waste"]["pickup_cutoff"].hour, 12)
        self.assertEqual(
            entry.options["batteries"]["entities"], ["sensor.front_door_battery"]
        )
        flow = await manager.options.async_init(entry.entry_id)
        form = self.form_data(manager.options, flow)
        del form["frost"]["entity"]
        saved = await manager.options.async_configure(flow["flow_id"], form)
        self.assertEqual(saved["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        self.assertNotIn("frost", entry.options)
        reopened = await manager.options.async_init(entry.entry_id)
        self.assertNotIn("entity", self.form_data(manager.options, reopened)["frost"])

    async def test_first_configure_after_upgrade_prefills_empty_sections(self):
        await self.hass.async_start()
        manager = self.hass.config_entries
        setup = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        created = await manager.flow.async_configure(
            setup["flow_id"],
            {
                "recipients": ["notify.mobile_app_your_phone"],
                "frost": {"entity": "weather.saved", "threshold_c": 2},
            },
        )
        entry = created["result"]
        legacy = dict(entry.options)
        del legacy[SOURCES_REVIEWED]
        manager.async_update_entry(entry, options=legacy)
        await self.hass.async_block_till_done()

        self.set("weather.home", "sunny", supported_features=2)
        self.set("calendar.city_ics", "off", friendly_name="Müllabfuhr")
        self.set(
            "sensor.study_air",
            1200,
            friendly_name="Study CO₂",
            unit_of_measurement="PPM",
        )
        form = await manager.options.async_init(entry.entry_id)
        proposed = self.form_data(manager.options, form)
        self.assertEqual(proposed["frost"]["entity"], "weather.saved")
        self.assertEqual(proposed["frost"]["threshold_c"], 2)
        self.assertEqual(proposed["waste"]["entities"], ["calendar.city_ics"])
        self.assertEqual(
            proposed["air_quality"]["rules"][0]["co2"], ["sensor.study_air"]
        )
        self.assertNotIn("waste", entry.options)
        self.assertFalse(entry.runtime_data.config["air_quality"])

        proposed["waste"]["entities"] = []
        await manager.options.async_configure(form["flow_id"], proposed)
        await self.hass.async_block_till_done()
        self.assertTrue(entry.options[SOURCES_REVIEWED])
        reopened = await manager.options.async_init(entry.entry_id)
        self.assertNotIn("entities", self.form_data(manager.options, reopened)["waste"])

    async def test_bulk_adds_multiple_categories_and_preserves_existing_rules(self):
        await self.hass.async_start()
        manager = self.hass.config_entries
        setup = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        created = await manager.flow.async_configure(
            setup["flow_id"],
            {
                "recipients": ["notify.mobile_app_your_phone"],
                "air_quality": {
                    "rules": [
                        {
                            "name": "My lounge",
                            "co2": ["sensor.room_primary"],
                            "co2_threshold": 1150,
                        }
                    ]
                },
                "batteries": {"entities": ["sensor.existing_battery"], "threshold": 17},
                "media": {
                    "rules": [
                        {"entity": "media_player.tv", "url": "/dashboard/remotes"}
                    ]
                },
            },
        )
        entry = created["result"]
        await self.hass.async_block_till_done()
        entities = er.async_get(self.hass)
        room = ar.async_get(self.hass).async_create("Living room")
        for object_id, attributes in (
            ("room_primary", {"device_class": "carbon_dioxide"}),
            (
                "room_secondary",
                {"friendly_name": "Secondary CO₂", "unit_of_measurement": "ppm"},
            ),
            ("room_relative_humidity", {"device_class": "humidity"}),
        ):
            entity = entities.async_get_or_create(
                "sensor",
                "mqtt",
                object_id,
                suggested_object_id=object_id,
                hidden_by=er.RegistryEntryHider.USER,
            )
            entities.async_update_entity(entity.entity_id, area_id=room.id)
            self.set(entity.entity_id, 60, **attributes)
        self.set("sensor.outdoor_co2", 410, device_class="carbon_dioxide")
        self.set(
            "sensor.unassigned_humidity",
            56,
            device_class="humidity",
            unit_of_measurement="%",
        )
        self.set(
            "sensor.voc",
            450,
            device_class="volatile_organic_compounds_parts",
            unit_of_measurement="ppm",
        )
        self.set(
            "sensor.bedroom_battery",
            90,
            device_class="battery",
            unit_of_measurement="%",
        )
        self.set("media_player.tv", "off")
        self.set("media_player.speaker", "off")

        form = await manager.options.async_init(entry.entry_id)
        values = self.form_data(manager.options, form)
        values["bulk_sources"] = ["co2", "humidity", "batteries", "media"]
        review = await manager.options.async_configure(form["flow_id"], values)
        self.assertEqual(review["step_id"], "review")
        proposed = self.form_data(manager.options, review)
        lounge, outdoor, unassigned = proposed["air_quality"]["rules"]
        self.assertEqual(lounge["name"], "My lounge")
        self.assertEqual(
            lounge["co2"], ["sensor.room_primary", "sensor.room_secondary"]
        )
        self.assertEqual(lounge["co2_threshold"], 1150)
        self.assertEqual(lounge["humidity"], ["sensor.room_relative_humidity"])
        self.assertEqual(outdoor["co2"], ["sensor.outdoor_co2"])
        self.assertEqual(unassigned["humidity"], ["sensor.unassigned_humidity"])
        self.assertEqual(
            proposed["batteries"]["entities"],
            ["sensor.existing_battery", "sensor.bedroom_battery"],
        )
        self.assertEqual(proposed["batteries"]["threshold"], 17)
        self.assertEqual(len(proposed["media"]["rules"]), 2)
        self.assertEqual(proposed["media"]["rules"][0]["url"], "/dashboard/remotes")
        self.assertEqual(len(entry.options["air_quality"]), 1)

        proposed["air_quality"]["rules"].remove(outdoor)
        saved = await manager.options.async_configure(form["flow_id"], proposed)
        self.assertEqual(saved["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        self.assertIn("sensor.room_secondary", entry.runtime_data.sources)
        self.assertNotIn("sensor.outdoor_co2", entry.runtime_data.sources)

        self.set("sensor.ups_status_data", "OL")
        self.set("calendar.waste_collection", "off")
        self.set("sensor.parcel_aggregator_incoming", 0, parcels=[])
        form = await manager.options.async_init(entry.entry_id)
        values = self.form_data(manager.options, form)
        values["bulk_sources"] = ["all"]
        review = await manager.options.async_configure(form["flow_id"], values)
        proposed = self.form_data(manager.options, review)
        self.assertEqual(
            proposed["power"]["rules"][0]["entity"], "sensor.ups_status_data"
        )
        self.assertEqual(proposed["waste"]["entities"], ["calendar.waste_collection"])
        self.assertEqual(
            proposed["parcels"]["entities"], ["sensor.parcel_aggregator_incoming"]
        )
        self.assertEqual(
            proposed["air_quality"]["rules"], values["air_quality"]["rules"]
        )

    async def test_updates_are_deduplicated_persisted_and_sent_per_phone(self):
        store = Store(self.hass, 1, "test.delivery")
        recipients = ["notify.mobile_app_your_phone", "notify.mobile_app_second_phone"]
        delivery = Delivery(self.hass, store, recipients, {})
        rules = Rules(self.hass, self.config, self.catalogs)
        self.set("sensor.washer_operation_state", "running")
        self.set("sensor.washer_progress", 10)
        timestamp = int(NOW.timestamp())
        with self.assertLogs(
            "custom_components.hauspanel_companion.delivery", level="WARNING"
        ):
            await delivery.reconcile(timestamp, rules.evaluate(NOW, {}))
        self.assertEqual(len(self.calls), 2)
        first_activity = next(
            call for call in self.calls if call["data"].get("live_update")
        )

        @callback
        def capture(call):
            self.calls.append(dict(call.data))

        self.hass.services.async_register("notify", "mobile_app_second_phone", capture)
        await store.async_save(delivery.sent)
        restored = await Store(self.hass, 1, "test.delivery").async_load()
        delivery = Delivery(self.hass, store, recipients, restored)
        self.calls.clear()
        await delivery.reconcile(timestamp + 1, rules.evaluate(NOW, {}))
        self.assertEqual(len(self.calls), 2)
        self.set("sensor.washer_progress", 20)
        self.calls.clear()
        await delivery.reconcile(timestamp + 30, rules.evaluate(NOW, {}))
        self.assertFalse(self.calls)
        await delivery.reconcile(timestamp + 61, rules.evaluate(NOW, {}))
        self.assertEqual(len(self.calls), 2)
        for update in self.calls:
            self.assertEqual(update["data"]["tag"], first_activity["data"]["tag"])
            self.assertTrue(update["data"]["silent"])
            self.assertEqual(update["data"]["progress"], 20)

    async def test_parcel_handoff_preserves_identity(self):
        rules = Rules(self.hass, self.config, self.catalogs)
        store = Store(self.hass, 1, "test.delivery")
        delivery = Delivery(self.hass, store, self.config["recipients"], {})
        timestamp = int(NOW.timestamp())
        incoming, delivered = self.config["parcels"]["entities"]
        parcel = {"carrier": "DHL", "barcode": "ABC123", "sender": "Sender"}
        self.set(incoming, 1, parcels=[{**parcel, "status": "out_for_delivery"}])
        self.set(delivered, 0, parcels=[])
        active = rules.evaluate(NOW, {})["parcels"].active
        self.assertEqual(len(active), 1)
        await delivery.reconcile(timestamp, rules.evaluate(NOW, {}))
        activity = next(call for call in self.calls if call["data"].get("live_update"))
        self.calls.clear()
        self.set(incoming, 0, parcels=[])
        await delivery.reconcile(timestamp + 30, rules.evaluate(NOW, {}))
        self.assertFalse(self.calls)
        self.set(delivered, 1, parcels=[{**parcel, "status": "delivered"}])
        completed = rules.evaluate(NOW, {})["parcels"].completed
        self.assertEqual(completed, {next(iter(active)): "Package delivered"})
        await delivery.reconcile(timestamp + 60, rules.evaluate(NOW, {}))
        self.assertEqual(self.calls[0]["data"]["tag"], activity["data"]["tag"])
        self.assertEqual(self.calls[1]["message"], "Package delivered")
