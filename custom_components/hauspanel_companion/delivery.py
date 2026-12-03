"""Maintain tagged notifications and Live Activities per phone."""

import json
import logging
from collections.abc import Mapping
from hashlib import sha256

from homeassistant.exceptions import HomeAssistantError

from .rules import Batch, Notice

_LOGGER = logging.getLogger(__name__)
_UPDATE_INTERVAL = 60
_RENEW_INTERVAL = 8 * 60 * 60 + 60
_PARCEL_HANDOFF_GRACE = 5 * 60


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _tag(group, key, kind):
    return f"hauspanel_{kind}_{_digest([group, key])[:32]}"


def _push_fields(tag, url, icon, urgent):
    fields = {"tag": tag, "url": url, "clickAction": url, "notification_icon": icon}
    if urgent:
        fields.update(
            {
                "push": {"interruption-level": "time-sensitive"},
                "ttl": 0,
                "priority": "high",
            }
        )
    return fields


class Delivery:
    """Reconcile a rule snapshot with successful service calls on each recipient."""

    def __init__(self, hass, store, recipients, saved):
        self.hass = hass
        self.store = store
        self.recipients = recipients
        self.sent = saved or {}
        self.failed = set()

    async def send(self, recipient, message, data, title=None):
        domain, service = recipient.split(".", 1)
        payload = {"message": message, "data": data}
        if title:
            payload["title"] = title
        try:
            await self.hass.services.async_call(domain, service, payload, blocking=True)
        except HomeAssistantError as error:
            if recipient not in self.failed:
                _LOGGER.warning("Could not call %s: %s. Will retry", recipient, error)
                self.failed.add(recipient)
            return False
        self.failed.discard(recipient)
        return True

    async def clear(self, recipient, tag):
        return await self.send(recipient, "clear_notification", {"tag": tag})

    async def reconcile(self, now, groups: Mapping[str, Batch]):
        changed = False
        for recipient in dict.fromkeys([*self.recipients, *self.sent]):
            prior_groups = self.sent.setdefault(recipient, {})
            desired_groups = groups if recipient in self.recipients else {}
            for group in dict.fromkeys([*desired_groups, *prior_groups]):
                batch = desired_groups.get(group, Batch())
                records = prior_groups.setdefault(group, {})
                active = {_digest(key): notice for key, notice in batch.active.items()}
                completed = {
                    _digest(key): message for key, message in batch.completed.items()
                }
                unresolved = {_digest(key) for key in batch.unresolved}
                for key, notice in active.items():
                    record = records.setdefault(key, {})
                    changed |= record.pop("missing_since", None) is not None
                    changed |= await self.update(
                        recipient, group, key, record, notice, now
                    )
                    if not record:
                        records.pop(key)
                for key in records.keys() - active.keys():
                    if key not in completed and (
                        not batch.authoritative or key in unresolved
                    ):
                        continue
                    record = records[key]
                    if (
                        group == "parcels"
                        and group in desired_groups
                        and key not in completed
                    ):
                        # The incoming list can drop the parcel before the delivered list updates.
                        if "missing_since" not in record:
                            record["missing_since"] = now
                            changed = True
                        if now - record["missing_since"] < _PARCEL_HANDOFF_GRACE:
                            continue
                    if await self.finish(
                        recipient, group, key, record, completed.get(key)
                    ):
                        records.pop(key)
                        changed = True
                if not records:
                    prior_groups.pop(group)
            if not prior_groups:
                self.sent.pop(recipient)
        if changed:
            self.store.async_delay_save(lambda: self.sent, 2)

    async def update(self, recipient, group, key, record, notice: Notice, now):
        changed = False
        push_tag = _tag(group, key, "push")
        live_tag = _tag(group, key, "live")
        wants_push = notice.mode in {"notify", "both"}
        wants_live = notice.mode in {"live", "both"}
        if wants_push and record.get("push") != notice.signal:
            fields = _push_fields(push_tag, notice.url, notice.icon, notice.urgent)
            if notice.icon_color:
                # iOS banners use the color as a backdrop behind the glyph.
                fields.update(
                    color=notice.icon_color, notification_icon_color="#172228"
                )
            if await self.send(recipient, notice.message, fields, notice.title):
                record["push"] = notice.signal
                changed = True
        elif (
            not wants_push
            and "push" in record
            and await self.clear(recipient, push_tag)
        ):
            record.pop("push")
            changed = True

        if wants_live:
            fields = {
                "tag": live_tag,
                "live_update": True,
                "alert_once": True,
                "url": notice.url,
                "clickAction": notice.url,
                "notification_icon": notice.icon,
            }
            if notice.icon_color:
                fields.update(
                    color=notice.icon_color, notification_icon_color=notice.icon_color
                )
            if notice.progress is not None:
                fields.update(progress=notice.progress, progress_max=100)
            if notice.end_time is not None:
                fields.update(chronometer=True, when=notice.end_time)
            fingerprint = _digest([notice.title, notice.message, fields])
            renew = now - record.get("live_start", now) >= _RENEW_INTERVAL
            update = (
                fingerprint != record.get("live")
                and now - record.get("live_time", 0) >= _UPDATE_INTERVAL
            )
            if renew or update:
                if "live" in record and not renew:
                    fields["silent"] = True
                if await self.send(recipient, notice.message, fields, notice.title):
                    if renew or "live" not in record:
                        record["live_start"] = now
                    record.update(live=fingerprint, live_time=now)
                    changed = True
        elif "live" in record and await self.clear(recipient, live_tag):
            record.pop("live")
            changed = True

        if record:
            metadata = {
                "title": notice.title,
                "url": notice.url,
                "icon": notice.icon,
                "clear_push": notice.clear_push,
                "finish_push": wants_push,
            }
            changed |= any(
                record.get(field) != value for field, value in metadata.items()
            )
            record.update(metadata)
        return changed

    async def finish(self, recipient, group, key, record, completion):
        live_cleared = "live" not in record or await self.clear(
            recipient, _tag(group, key, "live")
        )
        push_tag = _tag(group, key, "push")
        if completion and record["finish_push"]:
            fields = _push_fields(push_tag, record["url"], record["icon"], False)
            push_cleared = await self.send(
                recipient, completion, fields, record["title"]
            )
        else:
            push_cleared = (
                "push" not in record
                or not record["clear_push"]
                or await self.clear(recipient, push_tag)
            )
        if live_cleared:
            record.pop("live", None)
        if push_cleared:
            record.pop("push", None)
        if live_cleared and push_cleared:
            return True
        if completion and push_cleared:
            record["finish_push"] = False
        self.store.async_delay_save(lambda: self.sent, 2)
        return False
