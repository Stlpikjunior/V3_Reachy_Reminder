from reachy_mini import ReachyMini

def main():
    with ReachyMini() as mini:
        print("Connected to Reachy Mini simulation!")

        mini.goto_target(
            body_yaw=0.5,
            duration=3.0
        )

        print("Movement completed!")

if __name__ == "__main__":
    main()