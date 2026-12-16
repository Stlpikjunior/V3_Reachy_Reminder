import json
import asyncio
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

import reachy_mini_conversation_app.medication_scheduler as scheduler_module
from reachy_mini_conversation_app.tools.core_tools import ToolDependencies
from reachy_mini_conversation_app.medication_scheduler import MedicationScheduler
from reachy_mini_conversation_app.tools.manage_medications import ManageMedications


def _deps(scheduler: MedicationScheduler) -> ToolDependencies:
    return ToolDependencies(
        reachy_mini=MagicMock(),
        movement_manager=MagicMock(),
        medication_scheduler=scheduler,
    )


def test_add_persists_requested_medication_fields(tmp_path: Path) -> None:
    """Adding a medication stores its user-provided schedule in the instance JSON file."""
    local_now = datetime.now().astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
    scheduler = MedicationScheduler(tmp_path, clock=lambda: local_now)

    medication = scheduler.add_medication(
        id_med="med-1",
        name="Medication A",
        dose="10 mg",
        time_of_taking="08:00",
        frequency="Every 8 Hours",
        conditions="with food",
    )

    payload = json.loads((tmp_path / "medications.json").read_text(encoding="utf-8"))
    assert medication.frequency == "every 8 hours"
    assert payload["medications"] == [
        {
            "id_med": "med-1",
            "name": "Medication A",
            "dose": "10 mg",
            "time_of_taking": "08:00",
            "frequency": "every 8 hours",
            "conditions": "with food",
        }
    ]
    assert payload["_scheduler"]["next_due_at"]["med-1"]


@pytest.mark.asyncio
async def test_tool_adds_lists_and_removes_reminders(tmp_path: Path) -> None:
    """The model-facing tool exposes reminder creation, listing, and cancellation."""
    scheduler = MedicationScheduler(tmp_path)
    tool = ManageMedications()
    deps = _deps(scheduler)

    added = await tool(
        deps,
        action="add",
        name="Medication B",
        dose="5 mg",
        time_of_taking="09:30",
        frequency="daily",
        conditions="",
    )
    medication_id = added["medication"]["id_med"]

    listed = await tool(deps, action="list")
    removed = await tool(deps, action="remove", id_med=medication_id)

    assert added["status"] == "scheduled"
    assert listed["medications"][0]["name"] == "Medication B"
    assert removed["status"] == "removed"
    assert scheduler.list_medications() == []


@pytest.mark.asyncio
async def test_scheduler_speaks_recurring_reminders_and_persists_next_due(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A due reminder is spoken and an hourly recurrence is advanced on disk."""
    monkeypatch.setattr(scheduler_module, "_POLL_INTERVAL_S", 0.01)
    first_due = datetime.now().astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
    current_time = [first_due]
    scheduler = MedicationScheduler(tmp_path, clock=lambda: current_time[0])
    scheduler.add_medication(
        name="Medication C",
        dose="1 tablet",
        time_of_taking="08:00",
        frequency="every 8 hours",
        conditions="",
    )
    reminders: asyncio.Queue[str] = asyncio.Queue()

    async def speak(text: str) -> None:
        await reminders.put(text)

    await scheduler.start(speak)
    try:
        first_prompt = await asyncio.wait_for(reminders.get(), timeout=1)
        assert "Medication C" in first_prompt

        next_due = datetime.fromisoformat(
            json.loads((tmp_path / "medications.json").read_text(encoding="utf-8"))["_scheduler"]["next_due_at"][
                scheduler.list_medications()[0].id_med
            ]
        )
        current_time[0] = next_due.astimezone(first_due.tzinfo)
        second_prompt = await asyncio.wait_for(reminders.get(), timeout=1)
        assert "Medication C" in second_prompt

        persisted_due = datetime.fromisoformat(
            json.loads((tmp_path / "medications.json").read_text(encoding="utf-8"))["_scheduler"]["next_due_at"][
                scheduler.list_medications()[0].id_med
            ]
        )
        assert persisted_due == next_due + timedelta(hours=8)
    finally:
        await scheduler.stop()


@pytest.mark.asyncio
async def test_scheduler_skips_reminders_more_than_one_hour_overdue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale reminder is not voiced and the next daily reminder remains scheduled."""
    monkeypatch.setattr(scheduler_module, "_POLL_INTERVAL_S", 0.01)
    first_due = datetime.now().astimezone().replace(hour=8, minute=0, second=0, microsecond=0)
    current_time = [first_due]
    scheduler = MedicationScheduler(tmp_path, clock=lambda: current_time[0])
    scheduler.add_medication(
        name="Medication D",
        dose="1 dose",
        time_of_taking="08:00",
        frequency="daily",
        conditions="",
    )
    current_time[0] += timedelta(hours=1, minutes=1)
    reminders: list[str] = []

    async def speak(text: str) -> None:
        reminders.append(text)

    await scheduler.start(speak)
    try:
        await asyncio.sleep(0.03)
        assert reminders == []
        due_at = datetime.fromisoformat(
            json.loads((tmp_path / "medications.json").read_text(encoding="utf-8"))["_scheduler"]["next_due_at"][
                scheduler.list_medications()[0].id_med
            ]
        )
        assert due_at > current_time[0].astimezone(due_at.tzinfo)
    finally:
        await scheduler.stop()


def test_scheduler_rejects_ambiguous_time_and_frequency(tmp_path: Path) -> None:
    """Invalid time or frequency values are rejected before being persisted."""
    scheduler = MedicationScheduler(tmp_path)

    with pytest.raises(ValueError, match="HH:MM"):
        scheduler.add_medication(
            name="Medication E",
            dose="1 dose",
            time_of_taking="8am",
            frequency="daily",
            conditions="",
        )
    with pytest.raises(ValueError, match="frequency"):
        scheduler.add_medication(
            name="Medication E",
            dose="1 dose",
            time_of_taking="08:00",
            frequency="sometimes",
            conditions="",
        )

    assert not (tmp_path / "medications.json").exists()
