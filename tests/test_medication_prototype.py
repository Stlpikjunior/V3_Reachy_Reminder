import asyncio
from datetime import datetime, timedelta
from reachy_mini import ReachyMini


# Temporary medication data
# Later, we will load this from your existing scheduler/database.

medication = {
    "name": "Vitamin D",
    "time": datetime.now() + timedelta(seconds=30),
    "taken": False
}


async def deliver_reminder(mini):
    print("\nMEDICATION REMINDER TRIGGERED!")

    # Proactive robot movement
    mini.goto_target(
        body_yaw=0.2,
        duration=1.0
    )

    # Simulated speech
    message = (
        f"Hello! It's time to take your "
        f"{medication['name']}. Have you taken it?"
    )

    print(f"\nREACHY: {message}")

    # Temporary text input instead of voice
    response = await asyncio.to_thread(
        input,
        "\nYOU (yes/no/later): "
    )

    response = response.strip().lower()

    if response == "yes":
        medication["taken"] = True
        print("\nREACHY: Great! I've recorded your medication.")

    elif response == "later":
        print("\nREACHY: Okay, I'll remind you again in 30 seconds.")

        medication["time"] = (
            datetime.now() + timedelta(seconds=30)
        )

    else:
        print("\nREACHY: Okay, I haven't marked it as taken.")


async def medication_scheduler(mini):

    print("Medication reminder system started.")
    print(f"Medication: {medication['name']}")
    print(f"Scheduled for: {medication['time']}")

    while not medication["taken"]:

        if datetime.now() >= medication["time"]:

            await deliver_reminder(mini)

            if not medication["taken"]:
                # Avoid immediately repeating the reminder.
                medication["time"] = (
                    datetime.now() + timedelta(seconds=30)
                )

        await asyncio.sleep(1)

    print("\nMedication reminder completed!")


async def main():

    with ReachyMini() as mini:
        print("Connected to Reachy Mini simulation!")

        await medication_scheduler(mini)


if __name__ == "__main__":
    asyncio.run(main())
