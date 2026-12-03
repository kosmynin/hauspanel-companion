"""Exercise the rule lifecycle against Home Assistant Core's state and service APIs."""

from datetime import datetime
from pathlib import Path
from string import Formatter
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from zoneinfo import ZoneInfo

from homeassistant import bootstrap, config_entries, data_entry_flow, loader
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.helpers.data_entry_flow import FlowManagerIndexView
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
from homeassistant.util import yaml as yaml_util

from custom_components.hauspanel_companion.config import CONFIG_SCHEMA, DOMAIN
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

    async def test_config_ui_creates_an_entry_and_configures_all_alert_types(self):
        await self.hass.async_start()
        manager = self.hass.config_entries
        flow = await manager.flow.async_init(DOMAIN, context={"source": "user"})
        self.assertEqual(flow["step_id"], "user")
        form = FlowManagerIndexView(manager.flow)._prepare_result_json(flow)[
            "data_schema"
        ]
        self.assertIn(
            "notify.mobile_app_your_phone", form[0]["selector"]["select"]["options"]
        )
        general = {
            "recipients": ["notify.mobile_app_your_phone"],
            "language": "de",
            "dashboard_url": "/iphonepanel",
        }
        flow = await manager.flow.async_configure(flow["flow_id"], general)
        self.assertEqual(flow["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        entry = flow["result"]
        await self.hass.async_block_till_done()
        self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)
        runtime = entry.runtime_data

        inputs = {
            "waste": {
                "entities": ["calendar.waste_collection"],
                "pickup_cutoff": "12:00",
            },
            "weather_warnings": {"entities": ["sensor.dwd_current_warning_level"]},
            "frost": {"entity": "weather.home"},
            "air_quality": {"name": "Wohnzimmer", "co2": ["sensor.living_room_co2"]},
            "batteries": {"entities": ["sensor.front_door_battery"]},
            "alarms": {
                "entity": "alarm_control_panel.home",
                "active_states": "pending, triggered",
            },
            "cycles": {
                "entity": "sensor.washer_operation_state",
                "active_states": "running, rinsing",
            },
            "power": {
                "entity": "sensor.ups_status_data",
                "charge": "sensor.ups_battery_charge",
                "low_charge_threshold": 20,
            },
            "parcels": {"entities": ["sensor.parcel_aggregator_incoming"]},
            "media": {
                "entity": "media_player.living_room_tv",
                "url": "/dashboard-remotes/living-room",
            },
        }
        for section, data in inputs.items():
            with self.subTest(section=section):
                form = await manager.options.async_init(entry.entry_id)
                form = await manager.options.async_configure(
                    form["flow_id"], {"section": section}
                )
                self.assertEqual(form["step_id"], "rule")
                self.assertTrue(
                    FlowManagerIndexView(manager.options)._prepare_result_json(form)[
                        "data_schema"
                    ]
                )
                saved = await manager.options.async_configure(form["flow_id"], data)
                self.assertEqual(
                    saved["type"], data_entry_flow.FlowResultType.CREATE_ENTRY
                )
                await self.hass.async_block_till_done()
                self.assertEqual(entry.state, config_entries.ConfigEntryState.LOADED)

        self.assertTrue(runtime.stopped)
        self.assertIsNot(runtime, entry.runtime_data)
        self.assertEqual(entry.options["waste"]["pickup_cutoff"], "12:00:00")
        self.assertEqual(
            entry.options["cycles"][0]["active_states"], ["running", "rinsing"]
        )
        self.assertEqual(entry.options["frost"]["threshold_c"], 4)
        self.assertEqual(entry.runtime_data.config["waste"]["pickup_cutoff"].hour, 12)
        self.assertEqual(entry.runtime_data.config["language"], "de")

        form = await manager.options.async_init(entry.entry_id)
        form = await manager.options.async_configure(
            form["flow_id"], {"section": "cycles"}
        )
        form = await manager.options.async_configure(
            form["flow_id"], {"next_step_id": "add_rule"}
        )
        rejected = await manager.options.async_configure(
            form["flow_id"], {"entity": "sensor.washer_operation_state"}
        )
        self.assertIn("base", rejected["errors"])
        added = await manager.options.async_configure(
            form["flow_id"], {"entity": "sensor.dishwasher_status"}
        )
        self.assertEqual(added["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()

        form = await manager.options.async_init(entry.entry_id)
        form = await manager.options.async_configure(
            form["flow_id"], {"section": "cycles"}
        )
        form = await manager.options.async_configure(
            form["flow_id"], {"next_step_id": "edit_rule"}
        )
        form = await manager.options.async_configure(form["flow_id"], {"rule": "1"})
        edited = await manager.options.async_configure(
            form["flow_id"],
            {"entity": "sensor.dishwasher_status", "name": "Geschirrspüler"},
        )
        self.assertEqual(edited["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        self.assertEqual(entry.options["cycles"][1]["name"], "Geschirrspüler")
        await self.hass.async_block_till_done()

        form = await manager.options.async_init(entry.entry_id)
        form = await manager.options.async_configure(
            form["flow_id"], {"section": "cycles"}
        )
        form = await manager.options.async_configure(
            form["flow_id"], {"next_step_id": "remove_rule"}
        )
        removed = await manager.options.async_configure(form["flow_id"], {"rule": "0"})
        self.assertEqual(removed["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        self.assertNotIn("sensor.washer_operation_state", entry.runtime_data.sources)
        self.assertIn("sensor.dishwasher_status", entry.runtime_data.sources)

        form = await manager.options.async_init(entry.entry_id)
        form = await manager.options.async_configure(
            form["flow_id"], {"section": "general"}
        )
        general["language"] = "system"
        saved = await manager.options.async_configure(form["flow_id"], general)
        self.assertEqual(saved["type"], data_entry_flow.FlowResultType.CREATE_ENTRY)
        await self.hass.async_block_till_done()
        self.assertNotIn("language", entry.runtime_data.config)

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
