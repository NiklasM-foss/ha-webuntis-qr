"""
DataUpdateCoordinator – holt regelmäßig den Stundenplan ab und cached ihn,
sodass mehrere Entities (Sensor, Calendar) sich denselben Datensatz teilen.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    TimestampDataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .api import WebUntisAuthError, WebUntisQRClient
from .const import (
    CONF_LOOKAHEAD_DAYS,
    CONF_SCAN_INTERVAL,
    DEFAULT_LOOKAHEAD_DAYS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


# Timestamp-Variante, weil der Binary-Sensor `last_update_success_time` liest;
# der normale DataUpdateCoordinator kennt das Attribut nicht (AttributeError).
class WebUntisCoordinator(TimestampDataUpdateCoordinator[dict[str, Any]]):
    """
    Holt einmal pro Polling-Intervall den Stundenplan für heute + Lookahead
    und stellt das masterData-Mapping (Fächer/Räume/Lehrer-IDs → Namen) bereit.
    """

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: WebUntisQRClient
    ) -> None:
        # Optionen aus dem Options-Flow lesen (Fallback auf Defaults)
        scan = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{client.credentials.user}",
            update_interval=timedelta(seconds=scan),
        )
        self.client = client
        self._entry = entry
        # Wird im ersten Refresh gefüllt – kompletter User+MasterData-Block
        self._user_data: dict[str, Any] | None = None
        # Fingerprint des letzten Stundenplan-Snapshots – für „Änderungen
        # seit letzter Aktualisierung"-Binary-Sensor
        self._last_fingerprint: str | None = None

    @property
    def lookahead_days(self) -> int:
        """Wie viele Tage Stundenplan ab heute geladen werden."""
        return int(
            self._entry.options.get(CONF_LOOKAHEAD_DAYS, DEFAULT_LOOKAHEAD_DAYS)
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Wird vom Coordinator periodisch aufgerufen."""
        try:
            # Beim allerersten Mal (oder nach Re-Auth): userData holen
            if self._user_data is None:
                self._user_data = await self.client.async_get_user_data()

            # Die Mobile-API gibt das ID-Element als `elemId`/`elemType` zurück,
            # nicht als `personId` (das war die alte Public-API).
            user = self._user_data.get("userData", {})
            elem_id = user.get("elemId") or user.get("personId")
            elem_type = user.get("elemType") or "STUDENT"
            if not elem_id:
                raise UpdateFailed("Keine elemId in userData – Login kaputt?")

            today = date.today()
            periods = await self.client.async_get_timetable(
                elem_id=elem_id,
                elem_type=elem_type,
                start=today,
                end=today + timedelta(days=self.lookahead_days),
            )

            enriched = _enrich_periods(periods, self._user_data)
            # Ferien/bewegliche Ferientage aus den masterData ableiten
            holidays = _parse_holidays(self._user_data)

            # Fingerprint berechnen und mit dem letzten vergleichen, um zu
            # erkennen ob sich der Stundenplan zwischen zwei Refreshes
            # geändert hat (Ausfall, Vertretung, neue Stunde …).
            fingerprint = _periods_fingerprint(enriched)
            changed = (
                self._last_fingerprint is not None
                and fingerprint != self._last_fingerprint
            )
            self._last_fingerprint = fingerprint

            return {
                "user_data": self._user_data,
                "periods": enriched,
                "holidays": holidays,
                "changed_since_last": changed,
                "fingerprint": fingerprint,
            }
        except WebUntisAuthError as err:
            # Cached userData wegwerfen, damit nächster Versuch neu authentifiziert
            self._user_data = None
            raise UpdateFailed(f"Auth-Fehler: {err}") from err
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"WebUntis-Abruf fehlgeschlagen: {err}") from err


def _enrich_periods(
    periods: list[dict[str, Any]], user_data: dict[str, Any]
) -> list[dict[str, Any]]:
    """
    Reichert Period-Einträge mit lesbaren Namen + geparsten Datumsangaben an.

    Untis Mobile-API-Format (verifiziert gegen bk-luebbecke 2026-05):
      - startDateTime / endDateTime: ISO-Strings, z.B. "2026-05-28T11:10Z"
      - elements:  Liste mit type ∈ {CLASS,TEACHER,SUBJECT,ROOM}
      - is:        Liste von Status-Tags, z.B. ["REGULAR"] oder ["CANCELLED"]
    """
    master = user_data.get("masterData", {})
    subjects = {s["id"]: s for s in master.get("subjects", [])}
    rooms = {r["id"]: r for r in master.get("rooms", [])}
    teachers = {t["id"]: t for t in master.get("teachers", [])}

    enriched: list[dict[str, Any]] = []
    for p in periods:
        try:
            start_dt = _parse_iso(p.get("startDateTime"))
            end_dt = _parse_iso(p.get("endDateTime"))
        except (TypeError, ValueError):
            # Period mit kaputtem Zeitstempel überspringen statt Crash
            continue

        # Status: "CANCELLED" steht direkt in der `is`-Liste
        status = p.get("is", []) or []
        is_cancelled = "CANCELLED" in status

        subject_ids = [e["id"] for e in p.get("elements", []) if e.get("type") == "SUBJECT"]
        room_ids = [e["id"] for e in p.get("elements", []) if e.get("type") == "ROOM"]
        teacher_ids = [e["id"] for e in p.get("elements", []) if e.get("type") == "TEACHER"]

        enriched.append(
            {
                "start": start_dt,
                "end": end_dt,
                "subject": ", ".join(
                    subjects[i]["name"] for i in subject_ids if i in subjects
                ),
                "subject_long": ", ".join(
                    subjects[i].get("longName", subjects[i]["name"])
                    for i in subject_ids
                    if i in subjects
                ),
                "room": ", ".join(rooms[i]["name"] for i in room_ids if i in rooms),
                "teacher": ", ".join(
                    teachers[i]["name"] for i in teacher_ids if i in teachers
                ),
                "is_cancelled": is_cancelled,
                "status": status,
            }
        )

    enriched.sort(key=lambda x: x["start"])
    return enriched


def _parse_untis_date(value: Any) -> date:
    """
    Parst ein WebUntis-Datum in beiden vorkommenden Formaten.

    Die Mobile-API liefert ISO-Strings ("2026-12-23"), die alte JSON-RPC-API
    Integer im Format YYYYMMDD. Vorher wurde nur das alte Format verstanden,
    dadurch fielen alle Ferien raus und "Nächste Ferien" blieb unbekannt.
    """
    s = str(value).strip()
    if "-" in s:
        # evtl. angehängte Uhrzeit ("2026-12-23T00:00Z") abschneiden
        return date.fromisoformat(s[:10])
    return datetime.strptime(s, "%Y%m%d").date()


def _parse_holidays(user_data: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Liest die Ferien-/Feiertagsliste aus den masterData.

    WebUntis liefert unter `masterData.holidays` sowohl mehrtägige Schulferien
    als auch einzelne bewegliche Ferientage. Format pro Eintrag:
      - name / longName: z.B. "Pfingsten" / "Pfingstferien"
      - startDate / endDate: ISO-Datum "2026-12-23" (Mobile-API) oder
        YYYYMMDD als Integer (alte API); endDate ist INKLUSIVE
        (letzter freier Tag).

    Rückgabe: nach Startdatum sortierte Liste mit `date`-Objekten.
    """
    master = user_data.get("masterData", {})
    result: list[dict[str, Any]] = []
    for h in master.get("holidays", []) or []:
        try:
            start = _parse_untis_date(h["startDate"])
            end = _parse_untis_date(h["endDate"])
        except (KeyError, TypeError, ValueError):
            # Eintrag mit fehlendem/kaputtem Datum überspringen statt Crash
            continue
        result.append(
            {
                "name": h.get("name", ""),
                "long_name": h.get("longName", h.get("name", "")),
                "start": start,
                "end": end,
            }
        )
    result.sort(key=lambda x: x["start"])
    return result


def _periods_fingerprint(periods: list[dict[str, Any]]) -> str:
    """
    Erzeugt einen stabilen Hash über die relevanten Felder aller Periods.

    Wird genutzt, um „echte" Stundenplan-Änderungen (Ausfall, Vertretung,
    Raumwechsel, …) gegen bloße Re-Fetches ohne inhaltliche Änderung zu
    unterscheiden.
    """
    # Periods sind bereits zeitlich sortiert; nur identifizierende Felder
    # in den Hash aufnehmen, damit Anzeige-Reihenfolge nichts kaputt macht.
    compact = [
        {
            "s": p["start"].isoformat(),
            "e": p["end"].isoformat(),
            "su": p.get("subject", ""),
            "r": p.get("room", ""),
            "t": p.get("teacher", ""),
            "c": bool(p.get("is_cancelled")),
        }
        for p in periods
    ]
    blob = json.dumps(compact, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _parse_iso(value: str) -> datetime:
    """
    Parst die ISO-Zeitstempel der Untis-Mobile-API.

    Format ist „2026-05-28T11:10Z" (Sekunden weggelassen, Z für UTC).

    ACHTUNG – WebUntis-Eigenheit: Das „Z" (bzw. ein angehängter Offset) ist
    FALSCH. Die Mobile-API liefert die LOKALE Wandzeit der Schule, kennzeichnet
    sie aber fälschlich als UTC. Würden wir „07:40Z" als UTC interpretieren,
    erschiene die Stunde in HA als 09:40 (CEST = UTC+2). Deshalb: die
    Zeitzonen-Angabe aus dem String verwerfen und die Wandzeit als
    HA-Lokalzeit (dt_util.DEFAULT_TIME_ZONE) interpretieren.
    """
    if not value:
        raise ValueError("leerer Zeitstempel")
    # Zeitzonen-Kennung verwerfen – wir behandeln den Wert als reine Wandzeit.
    v = value.replace("Z", "")
    if "T" in v:
        date_part, _, time_part = v.partition("T")
        # evtl. angehängten +/-HH:MM-Offset am Zeitteil abschneiden
        for sep in ("+", "-"):
            if sep in time_part:
                time_part = time_part.split(sep, 1)[0]
                break
        v = f"{date_part}T{time_part}"
    # naive Datetime parsen (Sekunden sind ab Python 3.11 optional)
    try:
        naive = datetime.fromisoformat(v)
    except ValueError:
        # Notnagel: fehlende Sekunden ergänzen
        naive = datetime.fromisoformat(f"{v}:00")
    # Wandzeit als HA-Lokalzeit kennzeichnen; downstream wird gegen
    # aware-UTC-„now()" verglichen – aware/aware-Vergleiche sind korrekt.
    return naive.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
