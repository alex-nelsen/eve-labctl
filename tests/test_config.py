"""Site file and login handling, and doctor's offline checks. No EVE, no network."""
import os
import subprocess
import sys

import pytest

from labctl import config, doctor
from labctl.errors import SiteError


@pytest.fixture
def legacy(tmp_path):
    """An older-style secrets.env that points at a saved login for one host."""
    (tmp_path / "eve.pass").write_text("saved-pw\n")
    (tmp_path / "eve.conf").write_text("EVE_URL=https://old.example\nEVE_USER=olduser\nEVE_LAB=/Team Labs/NetLab/x.unl\n")
    env = tmp_path / "secrets.env"
    env.write_text(f"EVE_CONF_FILE={tmp_path}/eve.conf\nEVE_PASS_FILE={tmp_path}/eve.pass\n")
    return env


def test_login_from_the_environment_wins(legacy, monkeypatch):
    monkeypatch.setattr(config, "_eve", {})
    monkeypatch.setenv("LABCTL_EVE_URL", "https://new.example/")
    monkeypatch.setenv("LABCTL_EVE_USER", "me")
    monkeypatch.setenv("LABCTL_EVE_PASSWORD", "env-pw")
    s = config.load_eve_settings(legacy)
    assert (s.url, s.user, s.password) == ("https://new.example", "me", "env-pw")
    assert "env-pw" not in repr(s)


def test_a_saved_password_is_never_used_for_another_host(legacy, monkeypatch):
    monkeypatch.setattr(config, "_eve", {})
    monkeypatch.setenv("LABCTL_EVE_URL", "https://new.example")
    monkeypatch.setenv("LABCTL_EVE_USER", "me")
    with pytest.raises(SiteError, match="LABCTL_EVE_PASSWORD"):
        config.load_eve_settings(legacy)
    monkeypatch.setenv("LABCTL_EVE_URL", "https://old.example/")          # the same host: fine
    assert config.load_eve_settings(legacy).password == "saved-pw"


def test_legacy_pointers_still_work(legacy, monkeypatch):
    monkeypatch.setattr(config, "_eve", {})
    s = config.load_eve_settings(legacy)
    assert (s.url, s.user, s.password) == ("https://old.example", "olduser", "saved-pw")


def test_ip_range():
    assert [str(i) for i in config.ip_range("192.0.2.9-192.0.2.11")] == ["192.0.2.9", "192.0.2.10", "192.0.2.11"]
    with pytest.raises(SiteError):
        config.ip_range("192.0.2.9-192.0.2.1")


def test_doctor_reports_a_missing_login(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "_legacy_login", lambda p: {})
    results = {r.name: r for r in doctor.run(offline=True)}
    assert results["site file"].status == results["management"].status == "OK"
    assert results["EVE login"].status == "FAIL"


def test_doctor_lists_installed_images_when_one_is_missing():
    class Eve:
        def template_images(self, template):
            return ["fortinet-FGT-1"]
    assert doctor.image_check(Eve(), "fortigate", "fortinet", "fortinet-FGT-1").status == "OK"
    bad = doctor.image_check(Eve(), "fortigate", "fortinet", "nope")
    assert bad.status == "WARN" and "fortinet-FGT-1" in bad.detail


def _cli(tmp_path, *args, **env):
    """Run labctl in a clean home folder, as on a new machine."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("LABCTL_")}
    return subprocess.run([sys.executable, "-c", "from labctl.main import main; main()", *args],
                          env={**clean, "HOME": str(tmp_path), **env}, capture_output=True, text=True)


def test_without_a_site_file_every_lab_is_refused(tmp_path):
    out = _cli(tmp_path, "node", "remove", "R1", "--lab", "/Team Labs/NetLab/x.unl")
    assert out.returncode == 2 and "no site file" in out.stderr
    out = _cli(tmp_path, "node", "remove", "R1", "--lab", "x")
    assert out.returncode == 1 and "no site file" in out.stderr and "Traceback" not in out.stderr


def test_a_broken_site_file_gives_one_clear_error(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("eve: [unclosed\n")
    for site in (str(bad), str(tmp_path / "missing.yaml")):
        out = _cli(tmp_path, "lab", "list", LABCTL_SITE=site)
        assert out.returncode == 1 and out.stderr.startswith("error:") and "Traceback" not in out.stderr


def test_doctor_runs_on_a_bare_machine(tmp_path):
    out = _cli(tmp_path, "doctor", "--offline")
    assert out.returncode == 1 and "FAIL  site file" in out.stdout and "Traceback" not in out.stderr
