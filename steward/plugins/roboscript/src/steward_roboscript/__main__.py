"""Run the RoboScript plugin without registering it on the default Steward CLI."""
from steward_roboscript.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
