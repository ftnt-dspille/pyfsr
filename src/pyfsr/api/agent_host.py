"""Run commands on an access node (agent) host: the stopgap for connector upgrade and uninstall.

On FortiSOC / FortiSOAR 8.0.1 the tenant cannot upgrade or uninstall a connector on an agent
without breaking it (Mantis 1381266 / 1381267). The agent's own ``manage.py`` can, and its
``deleteconnector`` also removes the tenant's per-agent record, so pyfsr reaches the agent over
SSH and runs it there. :class:`AgentHost` is that reach: one object per agent, for a Docker agent
(``container=``) or a bash/RPM agent (no container).

Example:
    >>> host = AgentHost.ssh("svc-01.example.com", user="admin", key_path="~/.ssh/id_ed25519",
    ...                      container="svc01-dm-edge_agent")  # doctest: +SKIP
    >>> client.agents.upgrade_connector("svc01-dm-edge", name="fortinet-socaas", version="1.1.11",
    ...                                 host=host)  # doctest: +SKIP
"""

from __future__ import annotations

import base64
import io
import json
import shlex
import tarfile
from dataclasses import dataclass
from pathlib import Path

from ..cli.appliance.transport import CommandResult, Transport, TransportError, make_transport

INSTALL_DIR = "/opt/cyops-integrations/integrations"
CONNECTORS_DIR = "/opt/cyops/configs/integrations/connectors"
AGENT_SERVICE = "cyops-integrations-agent"
AGENT_USER = "fortisoar"


class AgentHostError(TransportError):
    """A command on the agent host failed, or did not do what it should."""


@dataclass
class AgentHost:
    """How to run commands inside one agent: over a transport, and inside its container if it has one.

    ``container`` names the Docker container of a Docker agent (commands go through ``docker exec``);
    leave it ``None`` for a bash/RPM agent, whose commands run on the transport's host directly.
    ``sudo`` is whether the transport needs ``sudo`` for ``docker`` / the ``fortisoar`` user; the
    default (``None``) is yes unless the transport logs in as root.
    """

    transport: Transport
    container: str | None = None
    sudo: bool | None = None
    install_dir: str = INSTALL_DIR
    connectors_dir: str = CONNECTORS_DIR

    @classmethod
    def ssh(
        cls,
        host: str,
        *,
        user: str = "root",
        password: str | None = None,
        key_path: str | None = None,
        port: int = 22,
        sudo_password: str | None = None,
        container: str | None = None,
        ssh_jump: str | None = None,
        insecure_skip_host_key_check: bool = False,
        sudo: bool | None = None,
    ) -> AgentHost:
        """An agent reached over SSH (``host`` is the machine that runs the agent or its Docker container)."""
        transport = make_transport(
            host=host,
            user=user,
            password=password,
            key_path=str(Path(key_path).expanduser()) if key_path else None,
            port=port,
            sudo_password=sudo_password,
            insecure_skip_host_key_check=insecure_skip_host_key_check,
            ssh_jump=ssh_jump,
        )
        return cls(transport=transport, container=container, sudo=sudo)

    # ------------------------------------------------------------------ plumbing
    @property
    def _use_sudo(self) -> bool:
        if self.sudo is not None:
            return self.sudo
        return getattr(self.transport, "user", None) != "root"

    @property
    def label(self) -> str:
        where = getattr(self.transport, "target", "?")
        return f"{where}:{self.container}" if self.container else str(where)

    def _agent_argv(self, command: str, *, interactive: bool = False) -> list[str]:
        """``command`` (a shell string) as the ``fortisoar`` user, in the agent's integrations directory."""
        if self.container:
            flags = ["-i"] if interactive else []
            return [
                "docker", "exec", *flags, "-u", AGENT_USER, "-w", self.install_dir, self.container,
                "sh", "-c", command,
            ]  # fmt: skip
        return ["su", AGENT_USER, "-s", "/bin/sh", "-c", f"cd {shlex.quote(self.install_dir)} && {command}"]

    def run(self, command: str, *, timeout: float = 300.0, input_text: str | None = None) -> CommandResult:
        """Run a shell ``command`` as the agent's ``fortisoar`` user and return the result (no raise)."""
        argv = self._agent_argv(command, interactive=input_text is not None)
        return self.transport.run(argv, sudo=self._use_sudo, timeout=timeout, input_text=input_text)

    def _root(self, command: str, *, timeout: float = 120.0) -> CommandResult:
        """Run ``command`` as root inside the agent (a container, or the bash agent's host)."""
        argv = ["docker", "exec", self.container, "sh", "-c", command] if self.container else ["sh", "-c", command]
        return self.transport.run(argv, sudo=self._use_sudo, timeout=timeout)

    # ------------------------------------------------------------------ operations
    def manage(self, *args: str, timeout: float = 300.0) -> CommandResult:
        """``manage.py <args>`` in the agent's integrations directory (the agent's own admin commands)."""
        return self.run(shlex.join(["../.env/bin/python", "manage.py", *args]), timeout=timeout)

    def connector_dir(self, name: str, version: str) -> str:
        """Where the agent keeps one connector version's files."""
        return f"{self.connectors_dir}/{name}_{version.replace('.', '_')}"

    def has_connector(self, name: str, version: str) -> bool:
        """True when the agent holds ``name`` ``version`` on disk."""
        return self.run(f"test -d {shlex.quote(self.connector_dir(name, version))}").ok

    def delete_connector(self, name: str, version: str) -> str:
        """``manage.py deleteconnector``: remove one connector version from the agent AND the tenant's record of it.

        Raises :class:`AgentHostError` unless the agent says it deleted it. Returns the agent's output.
        """
        res = self.manage("deleteconnector", name, version)
        out = (res.stdout or "") + (res.stderr or "")
        if not res.ok or "Successfully deleted" not in out:
            raise AgentHostError(
                f"deleteconnector {name} {version} on {self.label} did not succeed "
                f"(exit {res.returncode}): {out.strip()[-400:]}"
            )
        return out.strip()

    def restart_agent(self) -> None:
        """Restart the agent service so it reloads connector code."""
        res = self._root(f"systemctl restart {AGENT_SERVICE}")
        if not res.ok:
            raise AgentHostError(f"restarting {AGENT_SERVICE} on {self.label} failed: {res.stderr.strip()[-300:]}")

    def read_info(self, name: str, version: str) -> dict:
        """The connector's ``info.json`` as the agent holds it."""
        res = self.run(f"cat {shlex.quote(self.connector_dir(name, version) + '/info.json')}")
        if not res.ok:
            raise AgentHostError(f"{name} {version} is not on {self.label}: {res.stderr.strip()[-200:]}")
        return json.loads(res.stdout)

    def put_files(self, name: str, version: str, files: dict[str, bytes]) -> list[str]:
        """Write ``files`` (relative path -> bytes) into the agent's folder for one connector version."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for rel, data in sorted(files.items()):
                info = tarfile.TarInfo(rel)
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
        payload = base64.b64encode(buf.getvalue()).decode()
        dest = shlex.quote(self.connector_dir(name, version))
        res = self.run(f"base64 -d | tar xzf - -C {dest}", input_text=payload)
        if not res.ok:
            raise AgentHostError(f"copying {len(files)} file(s) to {self.label} failed: {res.stderr.strip()[-300:]}")
        return sorted(files)
