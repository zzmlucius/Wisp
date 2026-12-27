"""Run the four-scheduler Wisp policy."""
# Keep the public CLI pointed at the same four-policy runtime used in closed-loop tests.
from Agent.Switcher.__main__ import cli


if __name__ == '__main__':
    cli()
