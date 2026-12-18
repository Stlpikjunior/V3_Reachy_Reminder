from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


class ManageMedications(Tool):
    """Manage medication reminders and responses."""

    name = "manage_medications"
    description = (
        "Manage medication reminders and confirmations. Only save user-provided medication details. "
        "explicitly provided by the user; never infer or recommend medication instructions. Ask for missing details. "
        "Use local HH:MM; frequency daily, every N hours, or once (requires scheduled_date YYYY-MM-DD). "
        "Confirm only on explicit user confirmation. Snooze only when a reminder is pending."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["add", "list", "remove", "pending", "confirm", "snooze"],
                "description": "Add a reminder, list saved reminders, or remove one by ID.",
            },
            "id_med": {
                "type": "string",
                "description": "Medication ID for removal, or an optional ID when adding. Generated if omitted.",
            },
            "name": {"type": "string", "description": "Medication name provided by the user."},
            "dose": {"type": "string", "description": "Dose as provided by the user; do not infer it."},
            "time_of_taking": {
                "type": "string",
                "description": "24-hour local time in HH:MM format, such as 08:30.",
            },
            "frequency": {
                "type": "string",
                "description": "'daily' or an interval such as 'every 8 hours'.",
            },
            "scheduled_date": {"type": "string", "description": "YYYY-MM-DD date required for one-time reminders."},
            "minutes": {"type": "integer", "description": "Snooze duration in minutes (1 to 1440)."},
            "conditions": {
                "type": "string",
                "description": "User-provided conditions, such as 'with food'; use an empty string if none.",
            },
        },
        "required": ["action"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        """Perform a medication reminder operation."""
        scheduler = deps.medication_scheduler
        if scheduler is None:
            return {"error": "Medication reminders are unavailable in this app session."}

        action = kwargs.get("action")
        if not isinstance(action, str):
            return {"error": "action must be add, list, remove, pending, confirm, or snooze"}

        if action == "list":
            return {"medications": [medication.to_json() for medication in scheduler.list_medications()]}

        if action == "pending":
            return {"pending": scheduler.pending_reminders()}
        if action in ("confirm", "snooze"):
            medication_id = kwargs.get("id_med")
            if not isinstance(medication_id, str) or not medication_id.strip():
                return {"error": "id_med is required; use pending to identify the reminder"}
            try:
                if action == "confirm":
                    return scheduler.confirm_medication(medication_id.strip())
                return scheduler.snooze_medication(medication_id.strip(), kwargs.get("minutes"))
            except ValueError as exc:
                return {"error": str(exc)}
        if action == "remove":
            medication_id = kwargs.get("id_med")
            if not isinstance(medication_id, str) or not medication_id.strip():
                return {"error": "id_med is required to remove a medication reminder"}
            removed = scheduler.remove_medication(medication_id.strip())
            if removed is None:
                return {"error": f"No medication reminder found with id_med '{medication_id.strip()}'"}
            return {"status": "removed", "medication": removed.to_json()}

        if action != "add":
            return {"error": "action must be add, list, remove, pending, confirm, or snooze"}

        name = kwargs.get("name")
        dose = kwargs.get("dose")
        time_of_taking = kwargs.get("time_of_taking")
        frequency = kwargs.get("frequency")
        conditions = kwargs.get("conditions", "")
        scheduled_date = kwargs.get("scheduled_date", "")
        id_med = kwargs.get("id_med")
        if (
            not isinstance(name, str)
            or not isinstance(dose, str)
            or not isinstance(time_of_taking, str)
            or not isinstance(frequency, str)
            or not isinstance(conditions, str)
            or not isinstance(scheduled_date, str)
        ):
            return {"error": "name, dose, time_of_taking, frequency, and conditions must be strings"}
        if id_med is not None and not isinstance(id_med, str):
            return {"error": "id_med must be a string"}

        try:
            medication = scheduler.add_medication(
            name=name,
            dose=dose,
            time_of_taking=time_of_taking,
            frequency=frequency,
            conditions=conditions,
            id_med=id_med,
            scheduled_date=scheduled_date,
            )
        except ValueError as exc:
            return {"error": str(exc)}
        return {"status": "scheduled", "medication": medication.to_json()}
