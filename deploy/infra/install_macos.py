"""Install isolated loopback infrastructure; never touches the public proxy or model.

Homebrew must supply PostgreSQL 18, nats-server, prometheus and restic.
Alertmanager verified release binary is supplied under root/infra/bin.
"""

import argparse
import json
import os
from pathlib import Path
import plistlib
import secrets
import shutil
import subprocess
import time


def run(args, **kw):
    return subprocess.run([str(x) for x in args], check=True, **kw)


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def install(root, port=55432):
    home = Path("/opt/homebrew")
    pg = home / "opt/postgresql@18/bin"
    infra = root / "infra"
    config = infra / "config"
    data = infra / "postgres"
    socket = infra / "socket"
    for folder in (
        infra,
        config,
        socket,
        infra / "wal",
        infra / "nats",
        infra / "prometheus",
        infra / "alertmanager",
        infra / "bin",
        root / "logs",
    ):
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        folder.chmod(0o700)
    credential = config / "database-password"
    if not credential.exists():
        write(credential, secrets.token_urlsafe(36))
    token = config / "nats-token"
    if not token.exists():
        write(token, secrets.token_urlsafe(36))
    if not data.exists():
        run(
            [
                pg / "initdb",
                "-D",
                data,
                "--username=seismicx_admin",
                "--auth-local=trust",
                "--auth-host=scram-sha-256",
                "--pwfile",
                credential,
                "--encoding=UTF8",
                "--locale=C",
            ],
            stdout=subprocess.DEVNULL,
        )
    conf = f"""listen_addresses = '127.0.0.1'
port = {port}
unix_socket_directories = '{socket}'
unix_socket_permissions = 0700
max_connections = 80
shared_buffers = '256MB'
work_mem = '4MB'
maintenance_work_mem = '64MB'
wal_level = replica
archive_mode = on
archive_timeout = 300
max_wal_size = '1GB'
min_wal_size = '80MB'
checkpoint_timeout = '15min'
password_encryption = 'scram-sha-256'
logging_collector = off
log_statement = 'none'
log_min_error_statement = panic
idle_in_transaction_session_timeout = '30s'
archive_command = '{root}/venv/bin/python {infra}/bin/archive_wal.py %p {infra}/wal %f'
"""
    write(data / "postgresql.conf", conf)
    write(
        data / "pg_hba.conf",
        "local all all trust\nlocal replication all trust\nhost all seismicx 127.0.0.1/32 scram-sha-256\nhost all all 0.0.0.0/0 reject\n",
    )
    write(
        config / "nats.conf",
        f'''host: "127.0.0.1"
port: 4222
http: "127.0.0.1:8222"
authorization {{ token: "{token.read_text().strip()}" }}
max_payload: 262144
max_pending: 8388608
jetstream {{ store_dir: "{infra}/nats", max_memory_store: 67108864, max_file_store: 2147483648, sync_interval: "1s" }}
''',
    )
    source = Path(__file__).parent
    shutil.copy2(source / "archive_wal.py", infra / "bin/archive_wal.py")
    for name in ["prometheus.yml", "alerts.yml", "alertmanager.yml"]:
        shutil.copy2(source / name, config / name)
    run([infra / "bin/promtool", "check", "config", config / "prometheus.yml"])
    run([infra / "bin/amtool", "check-config", config / "alertmanager.yml"])
    run([home / "bin/nats-server", "-t", "-c", config / "nats.conf"])
    specs = {
        "postgres": [pg / "postgres", "-D", data],
        "nats": [home / "bin/nats-server", "-c", config / "nats.conf"],
        "prometheus": [
            infra / "bin/prometheus",
            "--config.file=" + str(config / "prometheus.yml"),
            "--storage.tsdb.path=" + str(infra / "prometheus"),
            "--storage.tsdb.retention.time=14d",
            "--storage.tsdb.retention.size=512MB",
            "--web.listen-address=127.0.0.1:9090",
        ],
        "alertmanager": [
            infra / "bin/alertmanager",
            "--config.file=" + str(config / "alertmanager.yml"),
            "--storage.path=" + str(infra / "alertmanager"),
            "--web.listen-address=127.0.0.1:9093",
            "--cluster.listen-address=",
        ],
    }
    domain = f"gui/{os.getuid()}"
    agents = Path.home() / "Library/LaunchAgents"
    for name, args in specs.items():
        label = "org.seismicx.infra." + name
        existing = subprocess.run(
            ["launchctl", "print", domain + "/" + label],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if existing.returncode == 0:
            run(["launchctl", "bootout", domain + "/" + label])
            deadline = time.monotonic() + 30
            while (
                subprocess.run(
                    ["launchctl", "print", domain + "/" + label],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode
                == 0
            ):
                if time.monotonic() > deadline:
                    raise RuntimeError("launchd stop timeout")
                time.sleep(0.2)
        spec = {
            "Label": label,
            "ProgramArguments": [str(x) for x in args],
            "WorkingDirectory": str(infra),
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 5,
            "ExitTimeOut": 30,
            "SoftResourceLimits": {"NumberOfFiles": 16384},
            "EnvironmentVariables": {
                "GOMEMLIMIT": "256MiB",
                "GOMAXPROCS": "2",
                "LC_ALL": "C",
                "LANG": "C",
            },
            "StandardOutPath": str(root / "logs" / ("infra-" + name + ".log")),
            "StandardErrorPath": str(root / "logs" / ("infra-" + name + ".log")),
        }
        target = agents / (label + ".plist")
        target.write_bytes(plistlib.dumps(spec))
        target.chmod(0o600)
        run(["launchctl", "bootstrap", domain, target])
    # Private administration uses a directory-protected Unix socket. Application gets a non-superuser role.
    import psycopg

    for attempt in range(30):
        try:
            admin = psycopg.connect(
                host=str(socket),
                port=port,
                user="seismicx_admin",
                dbname="postgres",
                autocommit=True,
            )
            break
        except psycopg.OperationalError:
            time.sleep(1)
    else:
        raise RuntimeError("PostgreSQL did not become ready")
    from psycopg import sql

    with admin:
        if not admin.execute(
            "SELECT 1 FROM pg_roles WHERE rolname='seismicx'"
        ).fetchone():
            admin.execute(
                sql.SQL("CREATE ROLE seismicx LOGIN PASSWORD {}").format(
                    sql.Literal(credential.read_text().strip())
                )
            )
        if not admin.execute(
            "SELECT 1 FROM pg_database WHERE datname='seismicx'"
        ).fetchone():
            admin.execute("CREATE DATABASE seismicx OWNER seismicx")
    # Save env separately: activation is a deliberate, verified migration step.
    write(
        config / "application.env",
        f"SEISMICX_DATABASE_URL=postgresql://seismicx:{credential.read_text().strip()}@127.0.0.1:{port}/seismicx\nSEISMICX_CAPTURE_SPOOL=true\nSEISMICX_NATS_URL=nats://127.0.0.1:4222\nSEISMICX_NATS_TOKEN={token.read_text().strip()}\n",
    )
    print(
        json.dumps(
            {
                "installed": list(specs),
                "postgres_port": port,
                "activation": "pending database migration",
            }
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=55432)
    a = parser.parse_args()
    install(a.root.resolve(), a.port)
