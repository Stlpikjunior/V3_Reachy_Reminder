import os
import re
import json
import math
import uuid
import asyncio
import logging
import threading
from time import monotonic
from typing import TypeGuard
from pathlib import Path
from datetime import UTC, datetime, timedelta, date
from datetime import time as clock_time
from dataclasses import dataclass
from collections.abc import Callable, Awaitable

from reachy_mini_conversation_app.config import config


logger = logging.getLogger(__name__)

MEDICATIONS_FILENAME = "medications.json"
MEDICATIONS_SCHEMA_VERSION = 1
_POLL_INTERVAL_S = 1.0
_SPEECH_RETRY_INTERVAL_S = 15.0
_MISSED_REMINDER_GRACE = timedelta(hours=1)
_FREQUENCY_PATTERN = re.compile(r"every\s+(\d+)\s+hours?", re.IGNORECASE)
_TIME_PATTERN = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


@dataclass(frozen=True)
class Medication:
    """One user-provided medication reminder."""

    id_med: str
    name: str
    dose: str
    time_of_taking: str
    frequency: str
    conditions: str
    scheduled_date: str = ""

    def to_json(self) -> dict[str, str]:
        """Return the medication record using its persisted field names."""
        return {
            "id_med": self.id_med,
            "name": self.name,
            "dose": self.dose,
            "time_of_taking": self.time_of_taking,
            "frequency": self.frequency,
            "conditions": self.conditions,
            "scheduled_date": self.scheduled_date,
        }


def medications_path_for_instance(instance_path: str | Path | None = None) -> Path:
    """Return the medication data path for this app instance."""
    if instance_path is not None:
        return Path(instance_path).expanduser() / MEDICATIONS_FILENAME
    if config.INSTANCE_PATH is not None:
        return Path(config.INSTANCE_PATH).expanduser() / MEDICATIONS_FILENAME
    data_home = os.getenv("XDG_DATA_HOME")
    data_root = Path(data_home).expanduser() if data_home else Path.home() / ".local" / "share"
    return data_root / "reachy_mini_conversation_app" / MEDICATIONS_FILENAME


def _is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def _normalized_frequency(value: str) -> str:
    frequency = value.strip().lower()
    if frequency in ("daily", "once"):
        return frequency
    match = _FREQUENCY_PATTERN.fullmatch(frequency)
    if match is None:
        raise ValueError("frequency must be 'daily', 'once', or 'every N hours'")
    hours = int(match.group(1))
    if not 1 <= hours <= 168:
        raise ValueError("hour interval must be between 1 and 168")
    unit = "hour" if hours == 1 else "hours"
    return f"every {hours} {unit}"


def _validated_medication(
    id_med: str,
    name: str,
    dose: str,
    time_of_taking: str,
    frequency: str,
    conditions: str,
    scheduled_date: str = "",
) -> Medication:
    values = {
        "id_med": id_med.strip(),
        "name": name.strip(),
        "dose": dose.strip(),
        "time_of_taking": time_of_taking.strip(),
        "frequency": frequency,
        "conditions": conditions.strip(),
    }
    if not values["id_med"]:
        raise ValueError("id_med cannot be empty")
    if not values["name"] or len(values["name"]) > 120:
        raise ValueError("name must contain 1 to 120 characters")
    if not values["dose"] or len(values["dose"]) > 120:
        raise ValueError("dose must contain 1 to 120 characters")
    if not _TIME_PATTERN.fullmatch(values["time_of_taking"]):
        raise ValueError("time_of_taking must be a 24-hour time in HH:MM format")
    if len(values["conditions"]) > 240:
        raise ValueError("conditions cannot exceed 240 characters")
    if frequency.strip().lower() == "once":
        try:
            date.fromisoformat(scheduled_date)
        except ValueError as exc:
            raise ValueError("once requires scheduled_date in YYYY-MM-DD format") from exc
    elif scheduled_date:
        raise ValueError("scheduled_date is only valid for once reminders")
    return Medication(
        id_med=values["id_med"],
        name=values["name"],
        dose=values["dose"],
        time_of_taking=values["time_of_taking"],
        frequency=_normalized_frequency(values["frequency"]),
        conditions=values["conditions"],
        scheduled_date=scheduled_date,
    )


class MedicationScheduler:
    """Persist recurring medication reminders and speak them through the active session."""

    def __init__(
        self,
        instance_path: str | Path | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Initialize persistence and an optional wall-clock source."""
        self.path = medications_path_for_instance(instance_path)
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._medications: dict[str, Medication] = {}
        self._next_due_at: dict[str, datetime] = {}
        self._loaded = False
        self._lock = threading.RLock()
        self._task: asyncio.Task[None] | None = None
        self._speak: Callable[[str], Awaitable[None]] | None = None
        self._retry_after: dict[str, float] = {}
        self._pending: dict[str, str] = {}
        self._snoozes: dict[str, datetime] = {}
        self._history: list[dict[str, str]] = []
        self._completed_once: set[str] = set()

    def list_medications(self) -> list[Medication]:
        """Return saved medication reminders in ID order."""
        with self._lock:
            self._load()
            return [self._medications[key] for key in sorted(self._medications)]

    def add_medication(
        self,
        *,
        name: str,
        dose: str,
        time_of_taking: str,
        frequency: str,
        conditions: str,
        id_med: str | None = None,
        scheduled_date: str = "",
    ) -> Medication:
        """Save a recurring reminder using details supplied by the user."""
        medication_id = id_med.strip() if id_med else f"med_{uuid.uuid4().hex}"
        medication = _validated_medication(
            medication_id,
            name,
            dose,
            time_of_taking,
            frequency,
            conditions,
            scheduled_date,
        )
        with self._lock:
            self._load()
            if medication.id_med in self._medications:
                raise ValueError(f"medication id '{medication.id_med}' already exists")
            if medication.frequency == "once" and self._initial_due(medication, self._now()) < self._now().astimezone(UTC):
                raise ValueError("one-time reminder must be in the future")
            self._medications[medication.id_med] = medication
            self._next_due_at[medication.id_med] = self._initial_due(medication, self._now())
            self._save()
        return medication

    def remove_medication(self, id_med: str) -> Medication | None:
        """Remove a medication reminder by its ID."""
        with self._lock:
            self._load()
            medication = self._medications.pop(id_med, None)
            if medication is not None:
                self._next_due_at.pop(id_med, None)
                self._retry_after.pop(id_med, None)
                self._snoozes.pop(id_med, None)
                self._pending.pop(id_med, None)
                self._completed_once.discard(id_med)
                self._save()
            return medication

    def snooze_medication(self, id_med: str, minutes: int) -> dict[str, str]:
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not 1 <= minutes <= 1440:
            raise ValueError("snooze minutes must be between 1 and 1440")
        with self._lock:
            self._load()
            if id_med not in self._pending:
                raise ValueError("no delivered reminder is awaiting a response for this ID")
            due = self._now().astimezone(UTC) + timedelta(minutes=minutes)
            self._snoozes[id_med] = due
            self._pending.pop(id_med)
            self._history.append({"id_med": id_med, "event": "snoozed", "at": self._now().isoformat(), "minutes": str(minutes)})
            self._save()
            return {"status": "snoozed", "id_med": id_med, "due_at": due.isoformat()}

    def confirm_medication(self, id_med: str) -> dict[str, str]:
        with self._lock:
            self._load()
            if id_med not in self._pending:
                raise ValueError("no delivered reminder is awaiting confirmation for this ID")
            self._pending.pop(id_med)
            self._snoozes.pop(id_med, None)
            self._history.append({"id_med": id_med, "event": "confirmed_taken", "at": self._now().isoformat()})
            self._save()
            return {"status": "confirmed_taken", "id_med": id_med}

    def pending_reminders(self) -> list[dict[str, str]]:
        with self._lock:
            self._load()
            return [{"id_med": key, "name": self._medications[key].name, "delivered_at": value}
                    for key, value in self._pending.items() if key in self._medications]

    async def start(self, speak: Callable[[str], Awaitable[None]]) -> bool:
        """Start the scheduler, returning false if its persistent store is unavailable."""
        self._speak = speak
        try:
            with self._lock:
                self._load()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Medication reminders are unavailable: %s", exc)
            return False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="medication-reminder-scheduler")
        return True

    async def stop(self) -> None:
        """Stop the scheduler task cleanly."""
        task = self._task
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        self._task = None

    def _now(self) -> datetime:
        return self._clock().astimezone()

    def _initial_due(self, medication: Medication, now: datetime) -> datetime:
        scheduled_time = clock_time.fromisoformat(medication.time_of_taking)
        due = datetime.combine(now.date(), scheduled_time).astimezone()
        if medication.frequency == "once":
            return datetime.combine(date.fromisoformat(medication.scheduled_date), scheduled_time).astimezone().astimezone(UTC)
        interval = _frequency_interval(medication.frequency)
        if interval is None:
            if due < now:
                due = datetime.combine(now.date() + timedelta(days=1), scheduled_time).astimezone()
            return due.astimezone(UTC)

        due_utc = due.astimezone(UTC)
        now_utc = now.astimezone(UTC)
        if due_utc < now_utc:
            elapsed_s = (now_utc - due_utc).total_seconds()
            due_utc += interval * math.ceil(elapsed_s / interval.total_seconds())
        return due_utc

    def _next_due_after(self, medication: Medication, previous_due: datetime, now: datetime) -> datetime:
        interval = _frequency_interval(medication.frequency)
        if interval is None:
            scheduled_time = clock_time.fromisoformat(medication.time_of_taking)
            due = datetime.combine(now.date(), scheduled_time).astimezone()
            if due <= now:
                due = datetime.combine(now.date() + timedelta(days=1), scheduled_time).astimezone()
            return due.astimezone(UTC)

        previous_utc = previous_due.astimezone(UTC)
        elapsed_s = max(0.0, (now.astimezone(UTC) - previous_utc).total_seconds())
        intervals = math.floor(elapsed_s / interval.total_seconds()) + 1
        return previous_utc + interval * intervals

    def _load(self) -> None:
        if self._loaded:
            return
        try:
            document: object = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._loaded = True
            self._save()
            return
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"failed to read medication data at {self.path}: {exc}") from exc

        if not _is_json_object(document):
            raise RuntimeError(f"invalid medication data at {self.path}: expected an object")
        version = document.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version != MEDICATIONS_SCHEMA_VERSION:
            raise RuntimeError(f"unsupported medication data version in {self.path}")
        raw_medications = document.get("medications")
        if not isinstance(raw_medications, list):
            raise RuntimeError(f"invalid medication data at {self.path}: 'medications' must be a list")

        medications: dict[str, Medication] = {}
        for raw_medication in raw_medications:
            if not _is_json_object(raw_medication):
                raise RuntimeError(f"invalid medication record in {self.path}")
            id_med = raw_medication.get("id_med")
            name = raw_medication.get("name")
            dose = raw_medication.get("dose")
            time_of_taking = raw_medication.get("time_of_taking")
            frequency = raw_medication.get("frequency")
            conditions = raw_medication.get("conditions")
            scheduled_date = raw_medication.get("scheduled_date", "")
            if (
                not isinstance(id_med, str)
                or not isinstance(name, str)
                or not isinstance(dose, str)
                or not isinstance(time_of_taking, str)
                or not isinstance(frequency, str)
                or not isinstance(conditions, str)
                or not isinstance(scheduled_date, str)
            ):
                raise RuntimeError(f"invalid medication record fields in {self.path}")
            medication = _validated_medication(id_med, name, dose, time_of_taking, frequency, conditions, scheduled_date)
            if medication.id_med in medications:
                raise RuntimeError(f"duplicate medication ID '{medication.id_med}' in {self.path}")
            medications[medication.id_med] = medication

        scheduler_state = document.get("_scheduler", {})
        if not _is_json_object(scheduler_state):
            raise RuntimeError(f"invalid scheduler metadata in {self.path}")
        raw_next_due = scheduler_state.get("next_due_at", {})
        if not _is_json_object(raw_next_due):
            raise RuntimeError(f"invalid scheduler timestamps in {self.path}")

        next_due: dict[str, datetime] = {}
        for medication_id, raw_due in raw_next_due.items():
            if medication_id not in medications or not isinstance(raw_due, str):
                continue
            try:
                parsed_due = datetime.fromisoformat(raw_due)
            except ValueError:
                logger.warning("Ignoring invalid due time for medication %s", medication_id)
                continue
            next_due[medication_id] = parsed_due.astimezone(UTC)

        self._pending = dict(scheduler_state.get("pending", {}))
        self._snoozes = {k: datetime.fromisoformat(v).astimezone(UTC) for k, v in scheduler_state.get("snoozes", {}).items() if k in medications}
        self._history = list(scheduler_state.get("history", []))
        self._completed_once = set(scheduler_state.get("completed_once", []))
        self._medications = medications
        self._next_due_at = next_due
        now = self._now()
        for medication_id, medication in medications.items():
            if medication_id not in self._next_due_at and medication_id not in self._completed_once:
                self._next_due_at[medication_id] = self._initial_due(medication, now)
        self._loaded = True
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document: dict[str, object] = {
            "version": MEDICATIONS_SCHEMA_VERSION,
            "medications": [self._medications[key].to_json() for key in sorted(self._medications)],
            "_scheduler": {
                "pending": self._pending,
                "completed_once": sorted(self._completed_once),
                "snoozes": {k: v.isoformat() for k, v in self._snoozes.items()},
                "history": self._history,
                "next_due_at": {
                    key: self._next_due_at[key].astimezone(UTC).isoformat(timespec="seconds")
                    for key in sorted(self._next_due_at)
                    if key in self._medications
                }
            },
        }
        temporary_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            temporary_path.write_text(f"{json.dumps(document, indent=2, ensure_ascii=False)}\n", encoding="utf-8")
            temporary_path.replace(self.path)
        finally:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("Failed to remove temporary medication file %s: %s", temporary_path, exc)

    async def _run(self) -> None:
        while True:
            try:
                await self._notify_due_reminders()
            except asyncio.CancelledError:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                logger.error("Medication reminder scheduler failed: %s", exc, exc_info=True)
                await asyncio.sleep(_SPEECH_RETRY_INTERVAL_S)
            await asyncio.sleep(_POLL_INTERVAL_S)

    async def _notify_due_reminders(self) -> None:
        speak = self._speak
        if speak is None:
            return
        with self._lock:
            due_items = [
                (self._medications[key], self._next_due_at[key])
                for key in sorted(self._medications)
                if key in self._next_due_at and self._next_due_at[key] <= self._now().astimezone(UTC)
            ]

        with self._lock:
            due_items.extend((self._medications[k], v) for k, v in self._snoozes.items()
                             if k in self._medications and v <= self._now().astimezone(UTC))
        for medication, due_at in due_items:
            now = self._now()
            if due_at < now.astimezone(UTC) - _MISSED_REMINDER_GRACE:
                with self._lock:
                    if medication.id_med in self._snoozes and self._snoozes[medication.id_med] == due_at:
                        self._snoozes.pop(medication.id_med, None)
                    elif medication.frequency == "once":
                        self._next_due_at.pop(medication.id_med, None)
                        self._completed_once.add(medication.id_med)
                    else:
                        self._next_due_at[medication.id_med] = self._next_due_after(medication, due_at, now)
                    self._save()
                logger.info("Skipped an overdue medication reminder for %s", medication.id_med)
                continue

            if monotonic() < self._retry_after.get(medication.id_med, 0.0):
                continue
            try:
                await speak(_reminder_prompt(medication))
            except Exception as exc:
                self._retry_after[medication.id_med] = monotonic() + _SPEECH_RETRY_INTERVAL_S
                logger.warning("Could not deliver medication reminder %s: %s", medication.id_med, exc)
                continue

            self._retry_after.pop(medication.id_med, None)
            with self._lock:
                if medication.id_med in self._snoozes and self._snoozes[medication.id_med] == due_at:
                    self._snoozes.pop(medication.id_med, None)
                elif medication.frequency == "once":
                    self._next_due_at.pop(medication.id_med, None)
                    self._completed_once.add(medication.id_med)
                else:
                    self._next_due_at[medication.id_med] = self._next_due_after(medication, due_at, self._now())
                self._pending[medication.id_med] = self._now().isoformat()
                self._history.append({"id_med": medication.id_med, "event": "reminder_requested", "at": self._now().isoformat()})
                self._save()
            logger.info("Delivered medication reminder %s", medication.id_med)


def _frequency_interval(frequency: str) -> timedelta | None:
    if frequency in ("daily", "once"):
        return None
    match = _FREQUENCY_PATTERN.fullmatch(frequency)
    if match is None:
        raise ValueError(f"unsupported medication frequency: {frequency}")
    return timedelta(hours=int(match.group(1)))


def _reminder_prompt(medication: Medication) -> str:
    condition_text = f" Saved condition: {medication.conditions}." if medication.conditions else ""
    return (
        "A scheduled medication reminder is due. Briefly remind the user about their saved medication: "
        f"{medication.name}, saved dose {medication.dose}.{condition_text} Do not change or interpret these details; "
        "ask them to follow their clinician's instructions. Then ask: Have you taken it? "
        "Do not assume it was taken. If the user confirms, use manage_medications action confirm "
        "with this medication ID: " + medication.id_med + ". If the user asks to be reminded later, "
        "use manage_medications action snooze with this ID and their requested number of minutes."
    )
