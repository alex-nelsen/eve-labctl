"""Tests run against the example site file, whatever this machine is set up for."""
import os
from pathlib import Path

# Set before any test imports labctl.config, which reads the site file on import.
for key in [k for k in os.environ if k.startswith("LABCTL_")]:
    del os.environ[key]
os.environ["LABCTL_SITE"] = str(Path(__file__).resolve().parents[1] / "sites" / "example.yaml")
