"""SSH jump host (``ssh -J``) for the appliance transport: the transport argument, the
instance profile field (and its env-file variable), and the ``--ssh-jump`` CLI flag.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from pyfsr import instances
from pyfsr.cli import __main__ as cli
from pyfsr.cli.appliance import transport as tr


def test_jump_opts_is_empty_without_a_jump_host():
    assert tr.jump_opts(None) == []
    assert tr.jump_opts("") == []
    assert tr.jump_opts("bastion") == ["-J", "bastion"]


def test_make_transport_puts_the_jump_into_the_ssh_command():
    t = tr.make_transport(host="appliance.example.com", user="admin", ssh_jump="ops@bastion.example.com")
    assert isinstance(t, tr.SSHTransport)
    prefix = t._ssh_prefix()
    i = prefix.index("-J")
    assert prefix[i + 1] == "ops@bastion.example.com"
    assert prefix[-1] == "admin@appliance.example.com"


def test_make_transport_without_a_jump_adds_no_proxy_option():
    t = tr.make_transport(host="appliance.example.com", user="admin")
    assert "-J" not in t._ssh_prefix()


def test_instance_profile_reads_ssh_jump_inline():
    spec = instances._appliance_spec_from_table(
        {"host": "appliance.example.com", "ssh_jump": "bastion"},
        default_host=None,
        base_dir=Path("."),
        source="test",
    )
    assert spec is not None and spec.ssh_jump == "bastion"


def test_instance_profile_reads_ssh_jump_from_the_env_file(tmp_path):
    env = tmp_path / "appliance.env"
    env.write_text("PYFSR_APPLIANCE_HOST=appliance.example.com\nPYFSR_APPLIANCE_SSH_JUMP=bastion\n", encoding="utf-8")
    spec = instances._appliance_spec_from_table(
        {"env_file": str(env)},
        default_host=None,
        base_dir=tmp_path,
        source="test",
    )
    assert spec is not None and spec.ssh_jump == "bastion"


def test_instance_profile_without_a_jump_has_none():
    spec = instances._appliance_spec_from_table(
        {"host": "appliance.example.com"},
        default_host=None,
        base_dir=Path("."),
        source="test",
    )
    assert spec is not None and spec.ssh_jump is None


def test_cli_flag_reaches_the_transport():
    args = cli.build_parser().parse_args(
        ["appliance", "info", "--host", "appliance.example.com", "--ssh-jump", "bastion"]
    )
    assert args.ssh_jump == "bastion"
    t = cli._make_transport(args)
    assert "-J" in t._ssh_prefix() and "bastion" in t._ssh_prefix()


def test_cli_flag_overrides_the_instance_profile_jump(monkeypatch):
    class Registry:
        @staticmethod
        def load():
            return Registry()

        def transport(self, alias):
            return tr.make_transport(host="appliance.example.com", ssh_jump="from-profile")

    monkeypatch.setattr(instances, "InstanceRegistry", Registry)
    args = argparse.Namespace(instance="lab", debug=None, ssh_jump="from-flag")
    t = cli._make_transport(args)
    assert t._ssh_prefix()[t._ssh_prefix().index("-J") + 1] == "from-flag"


def test_tune_bench_rate_defaults_to_100_per_hour():
    args = cli.build_parser().parse_args(["appliance", "tune", "bench", "--no-load"])
    assert args.rate == 100


def test_instance_profile_reads_diagnose_script_path_and_env_var(tmp_path):
    spec = instances._appliance_spec_from_table(
        {"host": "appliance.example.com", "diagnose_script": "/srv/copies/fsr_diagnose.sh"},
        default_host=None,
        base_dir=Path("."),
        source="test",
    )
    assert spec is not None and spec.diagnose_script == "/srv/copies/fsr_diagnose.sh"
    env = tmp_path / "appliance.env"
    env.write_text("PYFSR_APPLIANCE_HOST=h\nPYFSR_APPLIANCE_DIAGNOSE_SCRIPT=copies/diag.sh\n", encoding="utf-8")
    spec = instances._appliance_spec_from_table(
        {"env_file": str(env)},
        default_host=None,
        base_dir=tmp_path,
        source="test",
    )
    assert spec is not None and spec.diagnose_script == str(tmp_path / "copies/diag.sh")
