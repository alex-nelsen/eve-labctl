"""Entry point. Wraps the CLI so a missing or broken site file or login gives one clear line, not a traceback.

labctl.cli reads the site file when it is imported, so the import is inside the try.
"""
import sys

from labctl.errors import SiteError


def main() -> None:
    try:
        from labctl.cli import app
        app()
    except SiteError as err:
        print(f"error: {err}\nRun `labctl doctor` to see what is missing; settings are described in sites/example.yaml.",
              file=sys.stderr)
        sys.exit(1)
