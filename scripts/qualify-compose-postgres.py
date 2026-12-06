#!/usr/bin/env python3
"""Rehearse the exact Console PostgreSQL pair on a disposable hosted runner."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import uuid

OLD = "postgres:18-alpine@sha256:10a5c69a83035ab5239f5620d708520e8b28f5aa1f2b20143e6024532edadfb5"
NEW = "postgres:19-alpine@sha256:cac45fb483caee3668946088a1c0532db89d5285c28dbfeac889b4068296e06f"
LABEL = "console.compose-qualification"
DSN = "postgres://console:console-ci-only@127.0.0.1:5432/console_test?sslmode=disable"
TABLES = (
    "console_schema_migration", "console_connection", "console_deployment",
    "console_observation", "console_activity", "console_configuration",
    "console_configuration_change", "console_reader_credential", "console_local_credential",
)


def require_hosted():
    if (os.getenv("GITHUB_ACTIONS"), os.getenv("RUNNER_ENVIRONMENT"), os.getenv("RUNNER_OS")) != (
        "true", "github-hosted", "Linux"
    ):
        raise RuntimeError("Run only on a disposable GitHub-hosted Linux runner")


def command(*args, input_data=None):
    return subprocess.run(args, input=input_data, stdout=subprocess.PIPE, check=True).stdout


class Rehearsal:
    def __init__(self, directory):
        self.directory = directory
        self.identity = "console-pg-qualification-" + uuid.uuid4().hex
        self.volumes = []
        self.containers = []
        self.current = None
        self.report = {"sha": os.environ["GITHUB_SHA"], "images": [OLD, NEW], "stages": []}
        self.tools = directory / "tools"
        command("scripts/test-postgres-tools.sh", str(self.tools))

    def stage(self, name):
        self.report["stages"].append(name)
        print(name, flush=True)

    def volume(self, suffix):
        name = self.identity + "-" + suffix
        command("docker", "volume", "create", "--label", LABEL + "=" + self.identity, name)
        self.volumes.append(name)
        return name

    def start(self, image, volume, major):
        name = self.identity + "-" + str(len(self.containers))
        command(
            "docker", "run", "--detach", "--name", name, "--label", LABEL + "=" + self.identity,
            "--publish", "127.0.0.1:5432:5432", "--mount", f"type=volume,source={volume},target=/var/lib/postgresql",
            "--env", "POSTGRES_USER=console", "--env", "POSTGRES_DB=console_test",
            "--env", "POSTGRES_PASSWORD=console-ci-only", image,
        )
        self.containers.append(name)
        self.current = name
        for _ in range(60):
            ready = subprocess.run(
                ["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "console", "-d", "console_test"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("Disposable PostgreSQL did not become ready")
        version = self.sql("SHOW server_version_num").strip()
        if int(version) // 10000 != major:
            raise RuntimeError("Unexpected PostgreSQL major")
        data = self.sql("SHOW data_directory").strip()
        if data != f"/var/lib/postgresql/{major}/docker":
            raise RuntimeError("Unexpected PGDATA layout")
        self.report.setdefault("servers", []).append({"version_num": version, "data_directory": data})

    def stop(self):
        command("docker", "stop", "--time", "20", self.current)
        self.current = None

    def sql(self, sql):
        return command("docker", "exec", self.current, "psql", "--no-psqlrc", "--set", "ON_ERROR_STOP=1",
                       "-U", "console", "-d", "console_test", "-At", "-c", sql).decode()

    def fixture(self, phase):
        environment = dict(os.environ, CONSOLE_TEST_DATABASE_URL=DSN,
                           CONSOLE_POSTGRES_QUALIFICATION_PHASE=phase,
                           CONSOLE_POSTGRES_QUALIFICATION_DIRECTORY=str(self.directory),
                           CONSOLE_POSTGRES_CONTAINER=self.current,
                           PATH=str(self.tools) + os.pathsep + os.environ["PATH"])
        subprocess.run(["go", "test", "-race", "-count=1", "-v", "./internal/store",
                        "-run", "^TestPostgresMajorFixture$"], env=environment, check=True)

    def rows(self):
        # Compare every Console row, including encrypted bytes and schema checksums.
        return {table: json.loads(self.sql(
            "SELECT COALESCE(jsonb_agg(value ORDER BY value::text), '[]'::jsonb) "
            f"FROM (SELECT to_jsonb(t) AS value FROM {table} AS t) AS rows"
        )) for table in TABLES}

    def restore(self, archive):
        command("docker", "exec", "-i", self.current, "pg_restore", "--clean", "--if-exists", "--exit-on-error", "--no-owner",
                "--no-privileges", "-U", "console", "--dbname", "console_test", input_data=archive.read_bytes())

    def cleanup(self):
        # Never enumerate, prune, adopt, or remove a caller's existing resource.
        for name in reversed(self.containers):
            raw = command("docker", "inspect", name)
            if json.loads(raw)[0]["Config"]["Labels"].get(LABEL) != self.identity:
                raise RuntimeError("Refuse to remove a container with another owner")
            command("docker", "rm", "--force", name)
        for name in reversed(self.volumes):
            raw = command("docker", "volume", "inspect", name)
            if json.loads(raw)[0]["Labels"].get(LABEL) != self.identity:
                raise RuntimeError("Refuse to remove a volume with another owner")
            command("docker", "volume", "rm", name)

    def run(self):
        fresh_volume = self.volume("19-fresh")
        self.start(NEW, fresh_volume, 19)
        environment = dict(os.environ, CONSOLE_TEST_DATABASE_URL=DSN,
                           CONSOLE_POSTGRES_CONTAINER=self.current,
                           PATH=str(self.tools) + os.pathsep + os.environ["PATH"])
        subprocess.run(["go", "test", "-race", "-count=1", "-v", "./internal/store", "./internal/httpapi",
                        "./internal/collector", "./internal/renewal"], env=environment, check=True)
        self.stage("Fresh PostgreSQL 19 Console persistence and HTTP integration suite passed")
        self.stop()
        old_volume = self.volume("18-source")
        new_volume = self.volume("19-migrated")
        restore_volume = self.volume("19-restored")
        rollback_volume = self.volume("18-rollback")
        self.start(OLD, old_volume, 18)
        self.fixture("seed")
        self.fixture("verify")
        original = self.rows()
        if any(not rows for rows in original.values()):
            raise RuntimeError("The fixture must populate every Console table")
        self.fixture("backup")
        old_archive = self.directory / "pre-upgrade.dump"
        (self.directory / "state.dump").rename(old_archive)
        self.stage("PostgreSQL 18 Console state and offline backup verified")
        self.stop()

        self.start(NEW, new_volume, 19)
        self.restore(old_archive)
        if self.rows() != original:
            raise RuntimeError("18 to 19 restore changed Console rows")
        self.fixture("verify")
        self.stop()
        self.start(NEW, new_volume, 19)
        self.fixture("verify")
        self.fixture("advance")
        self.fixture("verify-advanced")
        upgraded = self.rows()
        self.fixture("backup")
        new_archive = self.directory / "post-upgrade.dump"
        (self.directory / "state.dump").rename(new_archive)
        self.stage("PostgreSQL 19 migration, restart, writes, and backup verified")
        self.stop()

        self.start(NEW, restore_volume, 19)
        self.restore(new_archive)
        if self.rows() != upgraded:
            raise RuntimeError("PostgreSQL 19 backup restore changed Console rows")
        self.fixture("verify-advanced")
        self.stage("PostgreSQL 19 backup independently restored and read through Console")
        self.stop()

        self.start(OLD, old_volume, 18)
        self.fixture("verify")
        if self.rows() != original:
            raise RuntimeError("Original PostgreSQL 18 state changed")
        self.stop()
        self.start(OLD, rollback_volume, 18)
        self.restore(old_archive)
        self.fixture("verify")
        if self.rows() != original:
            raise RuntimeError("Pre-upgrade backup did not restore PostgreSQL 18 state")
        self.stage("Original PostgreSQL 18 volume and independent rollback restore verified")
        self.report["archives"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                   for p in (old_archive, new_archive)}
        self.report["rows_before"] = {table: len(rows) for table, rows in original.items()}
        self.report["rows_after"] = {table: len(rows) for table, rows in upgraded.items()}


def main():
    require_hosted()
    root = Path(os.environ["RUNNER_TEMP"])
    directory = Path(tempfile.mkdtemp(prefix="console-postgres-", dir=root))
    os.chmod(directory, 0o700)
    rehearsal = Rehearsal(directory)
    try:
        rehearsal.run()
        rehearsal.report["result"] = "passed"
    except BaseException:
        rehearsal.report["result"] = "failed"
        raise
    finally:
        try:
            rehearsal.cleanup()
        except BaseException:
            rehearsal.report["result"] = "failed"
            rehearsal.report["cleanup_failed"] = True
            raise
        finally:
            # Keep only receipts. Never upload synthetic credential databases or dumps.
            (root / "console-postgres-qualification.json").write_text(json.dumps(rehearsal.report, indent=2) + "\n")


if __name__ == "__main__":
    main()
