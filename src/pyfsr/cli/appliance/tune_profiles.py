"""Tuning data for ``pyfsr appliance tune``: the knobs, the two profiles, and why each value.

Pure data, no I/O. Each :class:`Setting` names a config file (or ``systemd:<unit>``, resolved to
the unit's FragmentPath on the box), a regex whose group 1 is the value, and the systemd unit to
restart when it changes. ``PROFILES`` maps each profile to ``key -> (value, reason)``.

The ``small`` values are the ones measured on a clone of the 8.0.1 box with the workshop load;
``full`` is the stock 8.0.1 configuration.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Setting:
    key: str
    service: str  # report group
    path: str  # absolute file, or "systemd:<unit>" for the unit file
    pattern: str  # regex; group 1 is the value
    unit: str  # systemd unit to restart after a change
    label: str
    #: A file that wins over ``path`` when it sets the same key (``path``, ``pattern``). PostgreSQL
    #: reads ``postgresql.auto.conf`` (written by ALTER SYSTEM, which the installer uses) after
    #: ``postgresql.conf``, so a value there is the live one and is the one to edit.
    override: tuple[str, str] | None = None


PG_AUTO_CONF = "/var/lib/pgsql/16/data/postgresql.auto.conf"

SETTINGS: tuple[Setting, ...] = (
    Setting(
        "celery.autoscale",
        "workflow (celery)",
        "/etc/celery/celeryd.conf",
        r"--autoscale=(\d+,\d+)",
        "celeryd",
        "celeryd pool max,min",
    ),
    Setting(
        "fsr_workflow.workers",
        "workflow (fsr-workflow)",
        "/etc/fsr-workflow/fsr-workflow.conf.py",
        r"(?m)^workers\s*=\s*(\d+)",
        "fsr-workflow",
        "fsr-workflow gunicorn workers",
    ),
    Setting(
        "fsr_ai_celery.autoscale",
        "fortiai (fsr-ai-celery)",
        "/opt/fsr-ai/fsr-ai-celery.conf",
        r"--autoscale=(\d+,\d+)",
        "fsr-ai-celery",
        "fsr-ai-celery pool max,min",
    ),
    Setting(
        "uwsgi.integrations.processes",
        "connectors (uwsgi)",
        "/etc/uwsgi.d/integrations_wsgi.ini",
        r"(?m)^processes\s*=\s*(\d+)",
        "uwsgi",
        "integrations vassal processes",
    ),
    Setting(
        "uwsgi.sealab.processes",
        "connectors (uwsgi)",
        "/etc/uwsgi.d/sealab_wsgi.ini",
        r"(?m)^processes\s*=\s*(\d+)",
        "uwsgi",
        "sealab vassal processes",
    ),
    Setting(
        "php.max_children",
        "api (php-fpm)",
        "/etc/php-fpm.d/cyops-api.conf",
        r"(?m)^pm\.max_children\s*=\s*(\d+)",
        "php-fpm",
        "php-fpm pm.max_children",
    ),
    Setting(
        "php.start_servers",
        "api (php-fpm)",
        "/etc/php-fpm.d/cyops-api.conf",
        r"(?m)^pm\.start_servers\s*=\s*(\d+)",
        "php-fpm",
        "php-fpm pm.start_servers",
    ),
    Setting(
        "php.min_spare_servers",
        "api (php-fpm)",
        "/etc/php-fpm.d/cyops-api.conf",
        r"(?m)^pm\.min_spare_servers\s*=\s*(\d+)",
        "php-fpm",
        "php-fpm pm.min_spare_servers",
    ),
    Setting(
        "php.max_spare_servers",
        "api (php-fpm)",
        "/etc/php-fpm.d/cyops-api.conf",
        r"(?m)^pm\.max_spare_servers\s*=\s*(\d+)",
        "php-fpm",
        "php-fpm pm.max_spare_servers",
    ),
    Setting(
        "tomcat.xmx",
        "tomcat",
        "/opt/cyops-tomcat/bin/setenv.sh",
        r"-Xmx(\d+[MG])",
        "cyops-tomcat",
        "tomcat heap (-Xmx)",
    ),
    Setting(
        "tomcat.gc",
        "tomcat",
        "systemd:cyops-tomcat.service",
        r"-XX:\+Use(\w+GC)",
        "cyops-tomcat",
        "tomcat collector (-XX:+Use...)",
    ),
    Setting(
        "tomcat.ssl_max_threads",
        "tomcat",
        "/opt/cyops-tomcat/conf/server.xml",
        r'maxThreads="(\d+)" SSLEnabled',
        "cyops-tomcat",
        "tomcat SSL connector maxThreads",
    ),
    Setting(
        "pg.shared_buffers",
        "postgres",
        "/var/lib/pgsql/16/data/postgresql.conf",
        r"(?m)^shared_buffers\s*=\s*(\S+)",
        "postgresql-16",
        "postgres shared_buffers",
        override=(PG_AUTO_CONF, r"(?m)^shared_buffers\s*=\s*'([^']*)'"),
    ),
    Setting(
        "pg.max_connections",
        "postgres",
        "/var/lib/pgsql/16/data/postgresql.conf",
        r"(?m)^max_connections\s*=\s*(\d+)",
        "postgresql-16",
        "postgres max_connections",
        override=(PG_AUTO_CONF, r"(?m)^max_connections\s*=\s*'([^']*)'"),
    ),
)

SETTINGS_BY_KEY: dict[str, Setting] = {s.key: s for s in SETTINGS}

#: Restart order when several units change: the database first, then the consumers.
UNIT_ORDER: tuple[str, ...] = (
    "postgresql-16",
    "php-fpm",
    "uwsgi",
    "celeryd",
    "fsr-workflow",
    "cyops-tomcat",
    "fsr-ai-celery",
)

#: Units whose memory and state the report and show commands list.
SERVICES: tuple[str, ...] = (
    "celeryd",
    "celerybeatd",
    "cyops-tomcat",
    "elasticsearch",
    "fsr-ai",
    "fsr-ai-celery",
    "fsr-workflow",
    "php-fpm",
    "postgresql-16",
    "rabbitmq-server",
    "uwsgi",
    "nginx",
    "cyops-integrations-agent",
)

PROFILES: dict[str, dict[str, tuple[str, str]]] = {
    "small": {
        "celery.autoscale": ("10,4", "4,2 fell behind at ~10 alerts/min: enrichment runs are I/O-bound (stage b)"),
        "fsr_workflow.workers": ("2", "fsr-workflow gunicorn workers 8 -> 2 (stage d)"),
        "fsr_ai_celery.autoscale": ("2,1", "fsr-ai-celery 3,2 -> 2,1 (stage f); slower AI investigations"),
        "uwsgi.integrations.processes": (
            "10",
            "integrations 14 -> 10; 4 made every connector call queue at medium volume (stage c)",
        ),
        "uwsgi.sealab.processes": ("4", "sealab 14 -> 4 (stage c)"),
        "php.max_children": (
            "12",
            "pm.max_children 20 -> 12; 6 ran out under alert load; idle children are reaped (stage g)",
        ),
        "php.start_servers": ("2", "pm.start_servers 6 -> 2 (stage g)"),
        "php.min_spare_servers": ("1", "pm.min/max_spare_servers reduced with the smaller pool (stage g)"),
        "php.max_spare_servers": ("3", "pm.min/max_spare_servers reduced with the smaller pool (stage g)"),
        "tomcat.xmx": ("1024M", "tomcat heap 4096M -> 1024M (stage e)"),
        "tomcat.gc": ("SerialGC", "SerialGC replaces ParallelGC (stage e)"),
        "tomcat.ssl_max_threads": (
            "50",
            "SSL maxThreads 150 -> 50 (stage e); the Executor block is commented out, so this is the live limit",
        ),
        "pg.shared_buffers": (
            "1024MB",
            "kept at the installer value: every bench ran at 1024MB (set in postgresql.auto.conf); 512MB is untested",
        ),
        "pg.max_connections": (
            "200",
            "kept at the installer value: every bench ran at 200 (postgresql.auto.conf); 30 client sockets seen",
        ),
    },
    "full": {
        "celery.autoscale": ("18,14", "stock 8.0.1"),
        "fsr_workflow.workers": ("8", "stock 8.0.1"),
        "fsr_ai_celery.autoscale": ("3,2", "stock 8.0.1"),
        "uwsgi.integrations.processes": ("14", "stock 8.0.1"),
        "uwsgi.sealab.processes": ("14", "stock 8.0.1"),
        "php.max_children": ("20", "stock 8.0.1"),
        "php.start_servers": ("6", "stock 8.0.1"),
        "php.min_spare_servers": ("4", "stock 8.0.1"),
        "php.max_spare_servers": ("8", "stock 8.0.1"),
        "tomcat.xmx": ("4096M", "stock 8.0.1"),
        "tomcat.gc": ("ParallelGC", "stock 8.0.1"),
        "tomcat.ssl_max_threads": ("150", "stock 8.0.1"),
        "pg.shared_buffers": ("1GB", "stock 8.0.1"),
        "pg.max_connections": ("200", "stock 8.0.1"),
    },
}

#: Elasticsearch is stopped and masked only by ``profile small --no-es`` (opt-in). It breaks global
#: search, ``POST /api/search`` and the FortiAI org-context knowledge base.
ES_UNIT = "elasticsearch"
