"""Unit tests for ``service.systemd_restart`` / ``restart_playbook_workers`` and csadm fallback."""

from __future__ import annotations

import pytest

from pyfsr.cli.appliance import service
from pyfsr.cli.appliance.transport import CommandResult, Transport


class Box(Transport):
    target = "fake"

    def __init__(self, restart_out="result=active forced=0 since=now", rc=0, csadm_out="restarted") -> None:
        self.restart_out, self.rc, self.csadm_out = restart_out, rc, csadm_out
        self.calls: list[list[str]] = []

    def run(self, argv, *, input_text=None, env=None, timeout=60.0, sudo=False):
        self.calls.append(list(argv))
        if argv[0] == "csadm":
            return CommandResult(argv=argv, returncode=0, stdout=self.csadm_out, stderr="")
        return CommandResult(argv=argv, returncode=self.rc, stdout=self.restart_out + "\n", stderr="")


def test_systemd_restart_needs_yes_and_a_unit_name():
    with pytest.raises(PermissionError):
        service.systemd_restart(Box(), "celeryd")
    with pytest.raises(ValueError):
        service.systemd_restart(Box(), "celeryd; rm -rf /", yes=True)


def test_systemd_restart_passes_timeouts_and_reports_forced_kill():
    box = Box(restart_out="result=active forced=1 since=now")
    r = service.systemd_restart(box, "uwsgi", yes=True, stop_timeout=45)
    assert r.ok and "forced=1" in r.output
    argv = box.calls[-1]
    assert argv[:2] == ["bash", "-c"] and argv[-3:] == ["uwsgi", "45", "90"]
    assert "systemctl kill -s KILL" in argv[2] and "deactivating" in argv[2]


def test_systemd_restart_not_active_is_not_ok():
    r = service.systemd_restart(Box(restart_out="result=failed forced=1 since=", rc=1), "uwsgi", yes=True)
    assert not r.ok


def test_restart_falls_back_to_systemd_when_csadm_refuses_the_name():
    box = Box(csadm_out="ERROR: celeryd service can not be modified using this command.")
    r = service.restart(box, "celeryd", yes=True)
    assert r.ok and box.calls[-1][:2] == ["bash", "-c"]


def test_restart_keeps_csadm_result_when_csadm_accepts():
    box = Box()
    r = service.restart(box, "rabbitmq-server", yes=True)
    assert r.ok and box.calls[-1][0] == "csadm" and len(box.calls) == 1


def test_restart_playbook_workers_drains_with_the_given_timeout():
    box = Box()
    rs = service.restart_playbook_workers(box, yes=True, drain_timeout=600)
    assert [r.service for r in rs] == ["celeryd"] and box.calls[-1][-3:] == ["celeryd", "600", "90"]
