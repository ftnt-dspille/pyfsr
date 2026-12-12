"""A fake appliance for the tune tests: a dict filesystem behind the Transport interface.

Only the commands ``pyfsr appliance tune`` sends are understood. Every call is recorded in
``FakeBox.calls`` so tests can check ordering (backup before edit, restart scope).
"""

from __future__ import annotations

import json

from pyfsr.cli.appliance.transport import CommandResult, Transport
from pyfsr.cli.appliance.tune_profiles import SERVICES

TOMCAT_UNIT = "/usr/lib/systemd/system/cyops-tomcat.service"

STOCK_FILES: dict[str, str] = {
    "/etc/celery/celeryd.conf": 'CELERYD_OPTS="--autoscale=18,14"\n',
    "/etc/fsr-workflow/fsr-workflow.conf.py": "workers = 8\n",
    "/opt/fsr-ai/fsr-ai-celery.conf": 'CELERYD_OPTS="--autoscale=3,2"\n',
    "/etc/uwsgi.d/integrations_wsgi.ini": "processes = 14\nharakiri = 900\n",
    "/etc/uwsgi.d/sealab_wsgi.ini": "processes = 14\n",
    "/etc/php-fpm.d/cyops-api.conf": (
        "pm = dynamic\npm.max_children = 20\npm.start_servers = 6\npm.min_spare_servers = 4\npm.max_spare_servers = 8\n"
    ),
    "/opt/cyops-tomcat/bin/setenv.sh": 'JAVA_OPTS="-Xms512M -Xmx4096M"\n',
    TOMCAT_UNIT: "ExecStart=/usr/bin/java -XX:+UseParallelGC -jar tomcat.jar\n",
    "/opt/cyops-tomcat/conf/server.xml": '<Connector port="443" maxThreads="150" SSLEnabled="true"/>\n',
    "/var/lib/pgsql/16/data/postgresql.conf": "shared_buffers = 1GB\nmax_connections = 200\n",
}


class FakeBox(Transport):
    target = "fake-box"

    def __init__(
        self,
        files: dict[str, str] | None = None,
        *,
        es_enabled: str = "enabled",
        php_hits: int = 0,
        swap_mb: int = 8191,
        avail_mb: int = 20000,
        unlabeled: list[str] | None = None,
        active: set[str] | None = None,
        diagnose_present: bool = True,
        diagnose_output: str = "DIAG OK\n",
    ) -> None:
        self.fs: dict[str, str] = dict(STOCK_FILES if files is None else files)
        self.units = {"cyops-tomcat.service": TOMCAT_UNIT}
        self.es_enabled = es_enabled
        self.php_hits = php_hits
        self.swap_mb = swap_mb
        self.avail_mb = avail_mb
        self.unlabeled = unlabeled or []
        self.active = set(SERVICES) if active is None else active
        self.diagnose_present = diagnose_present
        self.diagnose_output = diagnose_output
        self.calls: list[list[str]] = []
        self.mktemp_seq = 0

    # --- Transport ---------------------------------------------------------------------
    def run(self, argv, *, input_text=None, env=None, timeout=60.0, sudo=False):  # type: ignore[override]
        self.calls.append(list(argv))
        rc, out, err = self._dispatch(list(argv), input_text)
        return CommandResult(argv=list(argv), returncode=rc, stdout=out, stderr=err)

    def _dispatch(self, argv: list[str], text: str | None) -> tuple[int, str, str]:
        cmd = argv[0]
        if cmd == "bash" and len(argv) == 2 and argv[1] not in ("-s", "-c"):
            return 0, self.diagnose_output, ""  # run a diagnose script path (uploaded or on box)
        if cmd == "bash" and text is not None:
            return 0, self._script(text), ""
        if cmd == "bash" and argv[1] == "-c":  # the failed-unit count
            return 0, "0\n", ""
        if cmd == "systemctl":
            return self._systemctl(argv[1:])
        if cmd == "mkdir":
            return 0, "", ""
        if cmd == "cp":
            src, dst = argv[-2], argv[-1]
            if src not in self.fs:
                return 1, "", f"cp: no such file {src}"
            self.fs[dst] = self.fs[src]
            return 0, "", ""
        if cmd == "tee":
            self.fs[argv[-1]] = text or ""
            return 0, "", ""
        if cmd == "cat":
            if argv[-1] not in self.fs:
                return 1, "", "no such file"
            return 0, self.fs[argv[-1]], ""
        if cmd == "ls":
            names = sorted({k.split("/")[3] for k in self.fs if k.startswith("/root/pyfsr-tune/")})
            return 0, "\n".join(names) + "\n", ""
        if cmd == "restorecon":
            return 0, "", ""
        if cmd == "grep":
            return 0, f"{self.php_hits}\n", ""
        if cmd == "mktemp":
            self.mktemp_seq += 1
            return 0, f"/tmp/fsr-diagnose.{self.mktemp_seq:06d}\n", ""
        if cmd == "test":  # the on-box diagnoser path
            on_box = argv[-1] == "/opt/cyops/scripts/fsr_diagnose.sh"
            return (0 if on_box and self.diagnose_present else 1), "", ""
        if cmd == "rm" or cmd == "chmod":
            if cmd == "rm":
                self.fs.pop(argv[-1], None)
            return 0, "", ""
        return 0, "", ""

    def _systemctl(self, args: list[str]) -> tuple[int, str, str]:
        if args[:2] == ["show", "-p"] and args[2] == "FragmentPath":
            return 0, self.units.get(args[-1], "") + "\n", ""
        if args[0] == "is-active":
            return (0 if args[1] in self.active else 3), ("active" if args[1] in self.active else "inactive") + "\n", ""
        if args[0] == "is-enabled":
            return 0, self.es_enabled + "\n", ""
        if args[0] == "restart" or args[0] == "start":
            self.active.add(args[1])
        if args[0] == "stop":
            self.active.discard(args[1])
        return 0, "", ""

    def _script(self, text: str) -> str:
        if "list_queues" in text:  # the bench sampler (checked first: it also reads MemoryCurrent)
            return f"used 9000 avail {self.avail_mb}\nload 1.00\nqueued 0\noom 0\nfailed 0\n" + "".join(
                f"svc {s} 0\n" for s in SERVICES
            )
        if "@@SVC" in text or "MemoryCurrent" in text:
            lines = [f"@@SVC {s} {'active' if s in self.active else 'inactive'} 0" for s in SERVICES]
            lines += [f"@@MEM 9000 {self.avail_mb}", f"@@SWAP {self.swap_mb}", f"@@PHP {self.php_hits}"]
            lines += [f"@@UNL {p}" for p in self.unlabeled]
            lines.append(f"@@ES {self.es_enabled}")
            return "\n".join(lines) + "\n"
        if "@@FILE" in text:
            out = []
            lines = text.splitlines()
            for i, line in enumerate(lines):
                if line.startswith("echo '@@FILE "):
                    logical = line[len("echo '@@FILE ") : -1]
                    if logical.startswith("systemd:"):
                        path = self.units.get(logical.split(":", 1)[1], "")
                    else:
                        path = logical
                    out.append(f"@@FILE {logical}")
                    out.append(self.fs.get(path, ""))
                    out.append("@@END")
            return "\n".join(out) + "\n"
        if "rabbitmqctl" in text:
            return f"used 9000 avail {self.avail_mb}\nload 1.00\nqueued 0\noom 0\nfailed 0\n" + "".join(
                f"svc {s} 0\n" for s in SERVICES
            )
        return ""

    def manifest(self, ts: str) -> dict:
        return json.loads(self.fs[f"/root/pyfsr-tune/{ts}/manifest.json"])

    def restarts(self) -> list[str]:
        return [c[2] for c in self.calls if c[:2] == ["systemctl", "restart"]]
