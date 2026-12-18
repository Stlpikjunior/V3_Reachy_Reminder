import asyncio
from reachy_mini import ReachyMini


async def reminder_scheduler():
    print("Waiting 30 seconds for medication reminder...")

    await asyncio.sleep(30)

    print("MEDICATION REMINDER TRIGGERED!")

    with ReachyMini() as mini:
        mini.goto_target(
            body_yaw=0.2,
            duration=1.0
        )

        print("Reachy proactively reacted to the reminder!")


if __name__ == "__main__":
    asyncio.run(reminder_scheduler())