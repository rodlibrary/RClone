"""Google Calendar: the full API record as JSON (the record copy) plus an .ics access copy."""
import datetime as dt
import json
import os
import re
import zoneinfo

from . import fsutil, google_api


def list_calendars(session, include_shared, stop):
    found = []
    for _, rows in session.pages(google_api.CALENDAR_URL + "/users/me/calendarList",
                                 {"maxResults": 250, "showHidden": "true"}, "items", stop):
        found += [c for c in rows if include_shared or c.get("accessRole") == "owner"]
    return found


def _escape(text):
    return (str(text).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n"))


def _fold(line):
    """RFC 5545 lines hold at most 75 bytes."""
    parts, current, size = [], "", 0
    for ch in line:
        width = len(ch.encode("utf-8"))
        if size + width > (75 if not parts else 74):
            parts.append(current)
            current, size = "", 0
        current, size = current + ch, size + width
    return "\r\n ".join(parts + [current])


def _param(text):
    return '"' + re.sub(r'["\r\n]', "'", str(text)) + '"'


def _utc(text):
    ts = fsutil.parse_time(text)
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") if ts is not None else None


def _when(name, value, zone):
    """zone is given only for repeating events, whose clock time must follow daylight saving."""
    if "date" in value:
        return f"{name};VALUE=DATE:{value['date'].replace('-', '')}"
    if zone:
        moment = dt.datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
        try:
            moment = moment.astimezone(zoneinfo.ZoneInfo(zone))
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            return f"{name}:{_utc(value['dateTime'])}"
        return f"{name};TZID={zone}:{moment:%Y%m%dT%H%M%S}"
    return f"{name}:{_utc(value['dateTime'])}"


def to_ics(calendar, events):
    masters = {e["id"]: e for e in events if e.get("recurrence")}
    out = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Google Archive Transfer//EN", "CALSCALE:GREGORIAN",
           "X-WR-CALNAME:" + _escape(calendar.get("summary", "")),
           "X-WR-TIMEZONE:" + calendar.get("timeZone", "UTC")]
    for e in events:
        master = masters.get(e.get("recurringEventId"))
        start = e.get("start") or e.get("originalStartTime")
        if not start:
            continue
        base = master or (e if e.get("recurrence") else None)
        zone = (base["start"].get("timeZone") or calendar.get("timeZone")) if base else None
        uid = e.get("iCalUID") or (master or {}).get("iCalUID") or e["id"] + "@google.com"
        out += ["BEGIN:VEVENT", "UID:" + _escape(uid),
                "DTSTAMP:" + (_utc(e.get("updated")) or "19700101T000000Z"), _when("DTSTART", start, zone)]
        if e.get("end") and not e.get("endTimeUnspecified"):
            out.append(_when("DTEND", e["end"], zone))
        if e.get("originalStartTime"):
            out.append(_when("RECURRENCE-ID", e["originalStartTime"], zone))
        out += e.get("recurrence", [])
        for key, field in (("SUMMARY", "summary"), ("DESCRIPTION", "description"), ("LOCATION", "location")):
            if e.get(field):
                out.append(f"{key}:{_escape(e[field])}")
        for key, field in (("CREATED", "created"), ("LAST-MODIFIED", "updated")):
            if _utc(e.get(field)):
                out.append(f"{key}:{_utc(e[field])}")
        out.append("STATUS:" + {"tentative": "TENTATIVE", "cancelled": "CANCELLED"}.get(e.get("status"), "CONFIRMED"))
        if e.get("transparency") == "transparent":
            out.append("TRANSP:TRANSPARENT")
        if e.get("visibility") in ("private", "confidential"):
            out.append("CLASS:" + e["visibility"].upper())
        who = e.get("organizer", {})
        if who.get("email"):
            out.append(f"ORGANIZER;CN={_param(who.get('displayName', who['email']))}:mailto:{who['email']}")
        reply = {"accepted": "ACCEPTED", "declined": "DECLINED", "tentative": "TENTATIVE"}
        for a in e.get("attendees", []):
            if a.get("email"):
                out.append(f"ATTENDEE;CN={_param(a.get('displayName', a['email']))};PARTSTAT="
                           f"{reply.get(a.get('responseStatus'), 'NEEDS-ACTION')}:mailto:{a['email']}")
        for a in e.get("attachments", []):
            if a.get("fileUrl"):
                out.append("ATTACH:" + a["fileUrl"])
        out.append("END:VEVENT")
    out.append("END:VCALENDAR")
    return ("\r\n".join(_fold(x) for x in out) + "\r\n").encode("utf-8")


def collect(session, folder, calendars, stop, progress, log):
    rows, failures = [], []
    for n, cal in enumerate(calendars):
        progress(n, len(calendars))
        name = cal.get("summaryOverride") or cal.get("summary") or cal["id"]
        try:
            events, info = [], {}
            url = f"{google_api.CALENDAR_URL}/calendars/{google_api.urllib.parse.quote(cal['id'], safe='')}/events"
            for page, items in session.pages(url, {"maxResults": 2500, "singleEvents": "false"}, "items", stop):
                info = info or {k: v for k, v in page.items() if k not in ("items", "nextPageToken")}
                events += items
            record = json.dumps({"calendar": cal, "events_header": info, "events": events},
                                ensure_ascii=False, indent=1).encode("utf-8")
            stem = fsutil.local_name(re.sub(r"[/\x00-\x1f]", "_", name))[:80].rstrip(" .")
            stem += "_" + google_api.hashlib.sha256(cal["id"].encode()).hexdigest()[:8]
            changed = max((t for t in (fsutil.parse_time(e.get("updated")) for e in events) if t), default=None)
            for ext, data in ((".json", record), (".ics", to_ics(cal, events))):
                path = os.path.join(folder, stem + ext)
                fsutil.write_atomic(path, data)
                if changed is not None:
                    fsutil.stamp(path, None, changed)
            rows.append({"name": name, "id": cal["id"], "role": cal.get("accessRole", ""),
                         "time_zone": cal.get("timeZone", ""), "events": len(events),
                         "last_changed": changed, "path": stem + ".json", "ics": stem + ".ics"})
        except (google_api.GoogleError, OSError, KeyError, ValueError) as err:
            failures.append((name, str(err)))
            log(f"Calendar {name} failed: {err}")
    progress(len(calendars), len(calendars))
    return rows, failures
