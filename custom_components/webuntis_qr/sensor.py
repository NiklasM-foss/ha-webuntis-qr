"""
Sensor-Plattform: liefert „nächste Stunde", „aktuelle Stunde",
„Stunden heute", „nächste Ferien", „nächste Klausur", „anstehende Klausuren"
und (falls die Schule sie freigibt) „offene Hausaufgaben" als Entities.

Jeder Sensor ist eine dünne Sicht auf die im Coordinator gecachten Periods.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .coordinator import WebUntisCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Erzeugt die Sensor-Entities für diesen ConfigEntry."""
    coordinator: WebUntisCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [
        NextLessonSensor(coordinator, entry),
        CurrentLessonSensor(coordinator, entry),
        LessonsTodaySensor(coordinator, entry),
        NextHolidaySensor(coordinator, entry),
        NextExamSensor(coordinator, entry),
        UpcomingExamsSensor(coordinator, entry),
    ]
    # Hausaufgaben-Sensor nur anlegen, wenn die Schule sie freigibt; sonst
    # gäbe es eine Entity, die nie einen Wert hat. Ändert die Schule das
    # Recht, taucht der Sensor nach dem nächsten Neuladen auf.
    if (coordinator.data or {}).get("homework") is not None:
        entities.append(OpenHomeworkSensor(coordinator, entry))
    async_add_entities(entities)


class _Base(CoordinatorEntity[WebUntisCoordinator], SensorEntity):
    """Gemeinsame Basis: identische Device-Info + unique-ID-Schema."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: WebUntisCoordinator, entry: ConfigEntry, key: str
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.title,
            "manufacturer": "WebUntis",
            "model": "QR-Login",
        }

    def _periods(self) -> list[dict[str, Any]]:
        return (self.coordinator.data or {}).get("periods", []) or []


class NextLessonSensor(_Base):
    """Zeigt die nächste anstehende (nicht ausgefallene) Stunde."""

    _attr_translation_key = "next_lesson"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "next_lesson")

    @property
    def native_value(self) -> str | None:
        # Periods sind timezone-aware (HA-Lokalzeit); now() ebenfalls aware
        now = datetime.now(timezone.utc)
        # Erste Period, die in der Zukunft liegt und nicht ausgefallen ist
        upcoming = next(
            (p for p in self._periods() if p["end"] > now and not p["is_cancelled"]),
            None,
        )
        if not upcoming:
            return None
        return upcoming["subject"] or upcoming["subject_long"] or "?"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        # Periods sind timezone-aware (HA-Lokalzeit); now() ebenfalls aware
        now = datetime.now(timezone.utc)
        upcoming = next(
            (p for p in self._periods() if p["end"] > now and not p["is_cancelled"]),
            None,
        )
        if not upcoming:
            return None
        return {
            "start": upcoming["start"].isoformat(),
            "end": upcoming["end"].isoformat(),
            "room": upcoming["room"],
            "teacher": upcoming["teacher"],
            "subject_long": upcoming["subject_long"],
            "info": upcoming["info"],
            "is_exam": upcoming["is_exam"],
        }


class CurrentLessonSensor(_Base):
    """Stunde, die JETZT gerade läuft – sonst 'frei'."""

    _attr_translation_key = "current_lesson"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "current_lesson")

    @property
    def native_value(self) -> str:
        # Periods sind timezone-aware (HA-Lokalzeit); now() ebenfalls aware
        now = datetime.now(timezone.utc)
        current = next(
            (p for p in self._periods() if p["start"] <= now < p["end"]),
            None,
        )
        if not current:
            return "frei"
        if current["is_cancelled"]:
            return f"{current['subject']} (entfällt)"
        return current["subject"] or "?"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        # Periods sind timezone-aware (HA-Lokalzeit); now() ebenfalls aware
        now = datetime.now(timezone.utc)
        current = next(
            (p for p in self._periods() if p["start"] <= now < p["end"]),
            None,
        )
        if not current:
            return None
        return {
            "room": current["room"],
            "teacher": current["teacher"],
            "end": current["end"].isoformat(),
            "cancelled": current["is_cancelled"],
            "info": current["info"],
            "is_exam": current["is_exam"],
        }


class LessonsTodaySensor(_Base):
    """Anzahl der heutigen Stunden (Ausfälle exklusive)."""

    _attr_translation_key = "lessons_today"
    _attr_native_unit_of_measurement = "Stunden"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "lessons_today")

    @property
    def native_value(self) -> int:
        # „heute" in HA-Lokalzeit bestimmen; Periods sind bereits HA-lokal-aware
        today = dt_util.now().date()
        return sum(
            1
            for p in self._periods()
            if dt_util.as_local(p["start"]).date() == today and not p["is_cancelled"]
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        # „heute" in HA-Lokalzeit bestimmen; Periods sind bereits HA-lokal-aware
        today = dt_util.now().date()
        todays = [
            p for p in self._periods() if dt_util.as_local(p["start"]).date() == today
        ]
        if not todays:
            return None
        return {
            "first_start": todays[0]["start"].isoformat(),
            "last_end": todays[-1]["end"].isoformat(),
            "cancelled_count": sum(1 for p in todays if p["is_cancelled"]),
            "subjects": [p["subject"] for p in todays],
        }


class NextHolidaySensor(_Base):
    """
    Tage bis zu den nächsten Ferien / dem nächsten beweglichen Ferientag.

    Datenquelle ist `masterData.holidays` (Schulferien + bewegliche
    Ferientage). Zustand ist die Anzahl Tage bis zum Ferienbeginn; laufen
    die Ferien gerade, ist der Wert 0 (Attribut `is_active` = true).
    """

    _attr_translation_key = "next_holiday"
    _attr_native_unit_of_measurement = "Tage"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "next_holiday")

    def _holidays(self) -> list[dict[str, Any]]:
        return (self.coordinator.data or {}).get("holidays", []) or []

    def _next(self) -> dict[str, Any] | None:
        """Erste Ferienperiode, die heute noch nicht vorbei ist (end >= heute)."""
        today = dt_util.now().date()
        # Liste ist nach Startdatum sortiert → erste passende ist die nächste
        return next((h for h in self._holidays() if h["end"] >= today), None)

    @property
    def native_value(self) -> int | None:
        nxt = self._next()
        if not nxt:
            return None
        today = dt_util.now().date()
        # Laufende Ferien → 0, sonst Tage bis zum Beginn
        return max(0, (nxt["start"] - today).days)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        nxt = self._next()
        if not nxt:
            return None
        today = dt_util.now().date()
        return {
            "name": nxt["name"],
            "long_name": nxt["long_name"],
            "start_date": nxt["start"].isoformat(),
            "end_date": nxt["end"].isoformat(),
            # Ferien laufen bereits (heute liegt im Zeitraum)
            "is_active": nxt["start"] <= today <= nxt["end"],
            # Gesamtdauer inkl. erstem und letztem Tag
            "duration_days": (nxt["end"] - nxt["start"]).days + 1,
        }


# ---------------------------------------------------------------------------
# Klausuren / Tests
# ---------------------------------------------------------------------------


def _exam_attrs(exam: dict[str, Any]) -> dict[str, Any]:
    """Gemeinsame Attribut-Darstellung einer Klausur (kompakt, JSON-fähig)."""
    return {
        "title": exam["title"],
        "type": exam["type"],
        "subject": exam["subject"],
        "subject_long": exam["subject_long"],
        "start": exam["start"].isoformat(),
        "end": exam["end"].isoformat(),
        "room": exam["room"],
        "teacher": exam["teacher"],
    }


class _ExamBase(_Base):
    """Basis für Klausur-Sensoren: Zugriff auf die noch anstehenden Klausuren."""

    def _upcoming_exams(self) -> list[dict[str, Any]]:
        # Klausur zählt als anstehend, bis sie vorbei ist
        now = dt_util.utcnow()
        exams = (self.coordinator.data or {}).get("exams", []) or []
        return [e for e in exams if e["end"] > now]


class NextExamSensor(_ExamBase):
    """Titel der nächsten Klausur/des nächsten Tests, Details als Attribute."""

    _attr_translation_key = "next_exam"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "next_exam")

    @property
    def native_value(self) -> str | None:
        upcoming = self._upcoming_exams()
        if not upcoming:
            return None
        exam = upcoming[0]
        # Fach voranstellen, wenn der Titel es nicht schon nennt
        if exam["subject"] and exam["subject"] not in exam["title"]:
            return f"{exam['subject']}: {exam['title']}"
        return exam["title"]

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        upcoming = self._upcoming_exams()
        if not upcoming:
            return None
        exam = upcoming[0]
        today = dt_util.now().date()
        return {
            **_exam_attrs(exam),
            # Tage bis zur Klausur in Lokalzeit (0 = heute)
            "days_until": (dt_util.as_local(exam["start"]).date() - today).days,
        }


class UpcomingExamsSensor(_ExamBase):
    """Anzahl aller noch anstehenden Klausuren im Schuljahr, Liste als Attribut."""

    _attr_translation_key = "upcoming_exams"
    _attr_native_unit_of_measurement = "Klausuren"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "upcoming_exams")

    @property
    def native_value(self) -> int:
        return len(self._upcoming_exams())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"exams": [_exam_attrs(e) for e in self._upcoming_exams()]}


# ---------------------------------------------------------------------------
# Hausaufgaben (nur wenn die Schule sie freigibt)
# ---------------------------------------------------------------------------


class OpenHomeworkSensor(_Base):
    """Anzahl offener Hausaufgaben (nicht erledigt, Abgabe heute oder später)."""

    _attr_translation_key = "open_homework"
    _attr_native_unit_of_measurement = "Aufgaben"

    def __init__(self, coordinator: WebUntisCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "open_homework")

    def _open(self) -> list[dict[str, Any]]:
        today = dt_util.now().date()
        homework = (self.coordinator.data or {}).get("homework") or []
        return [h for h in homework if h["due"] >= today and not h["completed"]]

    @property
    def native_value(self) -> int:
        return len(self._open())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "homework": [
                {
                    "subject": h["subject"],
                    "text": h["text"],
                    "remark": h["remark"],
                    "given": h["given"].isoformat(),
                    "due": h["due"].isoformat(),
                }
                for h in self._open()
            ]
        }
