# HausPanel Companion

HausPanel Companion is a Home Assistant custom integration for phone notifications and Live Activities. It uses the same Home Assistant entities that feed HausPanel and keeps sending updates when the dashboard is closed. Test the migration with one phone before switching off notifications from Smartphone Dashboard.

[![Open HACS and add HausPanel Companion](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=kosmynin&repository=hauspanel-companion&category=integration)

| Rule | When it appears | Default delivery |
| --- | --- | --- |
| Waste collection | Pickup today or tomorrow from a calendar or Waste Collection Schedule sensor. One reminder per pickup date. | Notification |
| Weather warnings | A configured DWD, NINA, or binary warning sensor is active at or above the warning level. Level 3 and above is time-sensitive. | Notification and Live Activity |
| Frost | Outdoor air temperature at or below 4°C, or a qualifying hour in the next 12 hours. An overnight forecast includes the expected local time so you can see it before a morning drive. | Notification |
| Air quality / Lüften | CO₂ at or above 1,400 ppm or humidity at or above 70%. An open or tilted window silences the room’s reminder. | Notification |
| Device batteries | A configured percentage sensor is at or below 20%, or a binary low-battery sensor is on. Readings are grouped by device. | Notification |
| Alarm | A panel is pending or triggered, or a configured binary detector is on. A triggered alert is time-sensitive. | Notification and Live Activity |
| Appliance cycles | A configured active or paused state, with optional percentage and completion time. A configured finish state sends a completion notification after a tracked cycle. | Notification and Live Activity |
| UPS and home batteries | The supply switches to backup power. A charge sensor adds progress and can trigger a separate low-charge alert. A return to mains completes the outage. | Notification and Live Activity |
| Package delivery | A parcel is out for delivery, ready for pickup, or reporting a problem. A delivered status completes a tracked delivery. | Notification and Live Activity |
| Media | A selected player is playing. Tapping the activity opens the player controls or a configured virtual remote. | Live Activity |

The battery, ventilation, and waste defaults come from HausPanel v1.33.0. The frost alert uses the old dashboard’s 4°C threshold. Use the same entities in both places. To mirror a configured waste cutoff, set the same local time as in HausPanel. To retain your old dashboard’s limits, set the low battery threshold to 6% and the CO₂ threshold to 1,000 ppm per room. [HausPanel v1.33.0](https://github.com/alpacalabs-de/hauspanel/tree/v1.33.0) · [Smartphone Dashboard](https://github.com/kosmynin/hass-dashboard)

## Install with HACS

1. Use Home Assistant Core 2026.7 or later with HACS installed. Install HausPanel for the MobilePanel links. Check that your Home Assistant source entities appear in **Developer tools → States**. [HausPanel installation](https://github.com/alpacalabs-de/hauspanel#install)
2. Use the HACS button above, or open **HACS → ⋮ → Custom repositories** and add `https://github.com/kosmynin/hauspanel-companion` as an **Integration**. Open **HausPanel Companion** in HACS and select **Download**. [HACS custom repositories](https://www.hacs.xyz/docs/faq/custom_repositories/)
3. Restart Home Assistant, then open **Settings → Devices & services → Add integration → HausPanel Companion**. Review the suggested rules, select the Companion app phones that should receive alerts, and save.

For a manual installation, copy `custom_components/hauspanel_companion` from this repository into your Home Assistant `custom_components/` directory, then restart and add the integration.

## Configure

Open **Configure** on the HausPanel Companion integration. The same form used during setup contains the phones, language, dashboard path, and all ten rule categories. Expand a category to edit its thresholds and delivery. Add or remove individual rules for rooms, alarms, appliances, backup power, and media in their sections. Save once to apply your changes.

Setup preselects the phone when there is exactly one registered Companion app notification action. It fills in recognized sources, including enabled entities hidden from dashboards. On the first visit to **Configure** after upgrading from v0.3.0 or earlier, empty sections get suggestions for review. Saved rules take effect when you submit the reviewed settings.

Use **Add detected sources** to populate one or more categories at once. Choose **All categories** for the suggested sources across the integration, or select individual categories such as **All CO₂ sensors**, **All humidity sensors**, or **Device batteries**. Submit to review the selections, remove any sources you don’t want, then save. Air sensors in the same Home Assistant area share a room rule, and existing rules keep their thresholds and delivery settings. You can also search by entity ID in a picker. Enable disabled entities in **Settings → Devices & services → Entities** before using them.

Enable Live Activities in the Companion app on an iPhone running iOS 17.2 or later. Android Live Updates require Android 16 or later. The phone needs a working connection to Home Assistant for activity token sync. [Home Assistant Companion documentation](https://companion.home-assistant.io/docs/notifications/live-activities/)

### YAML setup

Existing YAML installations can keep using their configuration. To switch to the UI, remove the `hauspanel_companion` entry from `configuration.yaml`, restart Home Assistant, and add the integration. Use the existing YAML file as a reference when entering your rules.

Add this line to `configuration.yaml`:

```yaml
hauspanel_companion: !include hauspanel_companion.yaml
```

Copy [the example configuration](hauspanel_companion.example.yaml) to `hauspanel_companion.yaml` next to `configuration.yaml`. Replace the example entity IDs and `notify.mobile_app_*` action names. Keep the sections you use and select the phones that should receive household and delivery details. Run **Developer tools → YAML → Check configuration**, then restart Home Assistant.

The integration starts tracking currently active conditions on startup. It keeps delivery state across Home Assistant restarts, updates existing activities with a stable tag, and handles unavailable source states without treating them as recovery. Changing the YAML requires a restart. When testing notifications, check both the notification tray and the lock screen. Phone operating systems can limit display and update frequency.

## Language

Notification and Live Activity text follows the language in **Settings → System → General**. English and German are included. Regional variants such as `de-CH` use the German catalog, and other languages fall back to English. Choose **Notification language** on the configuration form, or set `language: en` or `language: de` for a YAML installation. Labels and headlines supplied by your entities, calendars, and providers appear as supplied. Live Activity titles are set when the activity starts. [Home Assistant system language](https://www.home-assistant.io/integrations/homeassistant/#language) · [Live Activity fields](https://companion.home-assistant.io/docs/notifications/live-activities/#payload-fields)

## Match your setup

- **Delivery.** Set `mode` to `notify`, `live`, or `both`. In `both` mode the notification and activity have separate tags. Changes such as updated readings or progress update the live display quietly. For notifications, a new incident, warning set, alarm state, or tracked delivery milestone can send a new alert.
- **Waste.** Configure a waste calendar or sensors with `daysTo`. Day-count sensors can use `types` and `upcoming` attributes. The bin icon follows HausPanel’s colors. Pickups with different bin colors on the same day share a reminder with a neutral icon. Pickups are evaluated in Home Assistant’s local timezone. The cutoff controls when today's pickup leaves the live display, if enabled.
- **Weather and ventilation.** Use DWD current or advance warning sensors or NINA warning entities. For forecast frost, choose a Home Assistant weather entity that supports hourly forecasts. For a measured frost alert, choose an outdoor temperature sensor, in °C or °F. If you also use frost to check open windows, specify them with `frost.windows` to limit the alert to open or tilted windows. In `air_quality`, select indoor sensors and the windows for each room. CO₂ values must be in ppm and humidity in percent.
- **Cycles and backup power.** Enter the entity’s raw states as shown in Developer Tools. The power rule understands NUT status codes such as `OB DISCHRG` and `OL CHRG`. A grid-outage binary sensor is suitable when `on` means backup power is supplying the house. For completion, set cycle states that positively indicate success, such as `finished`.
- **Parcels.** Select **incoming** and **delivered** sensors from the parcel aggregator, equivalent sensors from your carriers, or individual Paket Tracker sensors. The delivery notification requires an explicit delivered status after an active delivery. Select a single provider per parcel for consistent status and identity.
- **Virtual remotes.** A media activity defaults to the player’s More Info controls over MobilePanel. Set `url` to the relative path of your virtual remote dashboard view for a full remote, such as `/dashboard-remotes/living-room`. Other rules also accept a relative `url`. [Phone notification deep links](https://companion.home-assistant.io/docs/notifications/notifications-basic/#opening-a-url)

## Releases

HACS installs the component from the repository’s default branch or a GitHub Release. Keep the release tag synchronized with the component manifest, for example `v0.1.0` for version `0.1.0`. GitHub’s source archive supplies the files HACS needs. [HACS integration packaging](https://www.hacs.xyz/docs/publish/integration/)
