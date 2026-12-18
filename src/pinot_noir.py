# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Machine-side installation and service management for Pinot Noir."""

import hashlib
import json
import logging
import os
import pwd
import shlex
import shutil
import subprocess
import tarfile
import tomllib
from pathlib import Path, PurePosixPath

from charmlibs import systemd

logger = logging.getLogger(__name__)

USER = "pinot-noir"
GROUP = "pinot-noir"
WEB_SERVICE = "pinot-noir-web.service"
WORKER_SERVICE = "pinot-noir-worker.service"
SERVICES = (WEB_SERVICE, WORKER_SERVICE)
UV_VERSION = "0.11.21"


class PinotNoirWorkload:
    """Manage an immutable Pinot Noir codebase and its machine services.

    ``root`` exists to make filesystem operations testable. Production uses
    the real filesystem root; tests can supply a temporary directory.
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or Path("/")
        self.install_dir = self.root / "opt" / "pinot-noir"
        self.releases_dir = self.install_dir / "releases"
        self.current = self.install_dir / "current"
        self.bootstrap_dir = self.install_dir / "bootstrap"
        self.uv_bin = self.bootstrap_dir / "bin" / "uv"
        self.python_dir = self.install_dir / "python"
        self.config_dir = self.root / "etc" / "pinot-noir"
        self.environment_file = self.config_dir / "environment"
        self.systemd_dir = self.root / "etc" / "systemd" / "system"
        self.data_dir = self.root / "var" / "lib" / "pinot-noir"
        self.cache_dir = self.root / "var" / "cache" / "pinot-noir"
        self.configured_revision_file = self.config_dir / ".configured-revision"
        self.prepared_revision_file = self.config_dir / ".prepared-revision"
        self.scheduler_marker = self.data_dir / ".scheduler-initialized"

    @property
    def installed(self) -> bool:
        """Return whether a source release has been installed."""
        return (self.current / "manage.py").is_file()

    @property
    def source_revision(self) -> str:
        """Return the installed release identifier."""
        return self.current.resolve().name if self.installed else "not-installed"

    def install(self, archive: Path) -> None:
        """Install host prerequisites and activate a source archive."""
        self._install_packages()
        self._ensure_user()
        for directory in (
            self.releases_dir,
            self.config_dir,
            self.systemd_dir,
            self.data_dir,
            self.cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        shutil.chown(self.data_dir, USER, GROUP)
        shutil.chown(self.cache_dir, USER, GROUP)
        self._install_source(archive)

    def _install_packages(self) -> None:
        env = os.environ.copy() | {"DEBIAN_FRONTEND": "noninteractive"}
        self._run(["apt-get", "update"], env=env)
        self._run(
            ["apt-get", "install", "--yes", "python3", "python3-venv", "git"],
            env=env,
        )

    def _ensure_user(self) -> None:
        try:
            pwd.getpwnam(USER)
        except KeyError:
            self._run(
                [
                    "useradd",
                    "--system",
                    "--user-group",
                    "--home",
                    str(self.data_dir),
                    "--shell",
                    "/usr/sbin/nologin",
                    USER,
                ]
            )

    def _install_source(self, archive: Path) -> None:
        digest = self._archive_digest(archive)
        release = self.releases_dir / digest[:16]
        if not (release / ".installed").is_file():
            if release.exists():
                shutil.rmtree(release)
            try:
                self._extract_archive(archive, release)
                for required in ("manage.py", "pyproject.toml", "uv.lock"):
                    if not (release / required).is_file():
                        raise ValueError(f"source resource does not contain {required}")
                self._ensure_uv()
                self._run(
                    [
                        str(self.uv_bin),
                        "sync",
                        "--frozen",
                        "--no-dev",
                        "--python",
                        "3.13",
                    ],
                    cwd=release,
                    env=self._uv_environment(),
                )
                (release / ".installed").write_text(digest + "\n", encoding="utf-8")
            except Exception:
                shutil.rmtree(release, ignore_errors=True)
                raise
        temporary_link = self.install_dir / f".current-{os.getpid()}"
        temporary_link.unlink(missing_ok=True)
        temporary_link.symlink_to(release)
        temporary_link.replace(self.current)

    @staticmethod
    def _archive_digest(archive: Path) -> str:
        digest = hashlib.sha256()
        with archive.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _extract_archive(archive: Path, destination: Path) -> None:
        """Extract only regular files and directories, rejecting unsafe members."""
        destination.mkdir(parents=True)
        with tarfile.open(archive, "r:*") as source:
            for member in source:
                path = PurePosixPath(member.name)
                if path.is_absolute() or ".." in path.parts:
                    raise ValueError(f"unsafe path in source resource: {member.name}")
                if not (member.isdir() or member.isreg()):
                    raise ValueError(f"unsupported member in source resource: {member.name}")
                target = destination.joinpath(*path.parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = source.extractfile(member)
                if extracted is None:
                    raise ValueError(f"cannot read source resource member: {member.name}")
                with extracted, target.open("wb") as output:
                    shutil.copyfileobj(extracted, output)
                target.chmod(member.mode & 0o777)

    def _ensure_uv(self) -> None:
        if self.uv_bin.is_file():
            return
        self._run(["python3", "-m", "venv", str(self.bootstrap_dir)])
        self._run(
            [
                str(self.bootstrap_dir / "bin" / "python"),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                f"uv=={UV_VERSION}",
            ]
        )

    def _uv_environment(self) -> dict[str, str]:
        return os.environ.copy() | {
            "UV_CACHE_DIR": str(self.cache_dir / "uv"),
            "UV_MANAGED_PYTHON": "1",
            "UV_PYTHON_INSTALL_DIR": str(self.python_dir),
        }

    def configure(
        self,
        environment: dict[str, str],
        *,
        port: int,
        workers: int,
        timeout: int,
        log_level: str,
        task_queues: str,
    ) -> tuple[bool, str]:
        """Render the environment and systemd units, returning change state and revision."""
        revision_input = json.dumps(
            {
                "environment": environment,
                "log_level": log_level,
                "port": port,
                "source": self.source_revision,
                "task_queues": task_queues,
                "timeout": timeout,
                "workers": workers,
            },
            sort_keys=True,
        )
        revision = hashlib.sha256(revision_input.encode()).hexdigest()
        previous = (
            self.configured_revision_file.read_text(encoding="utf-8").strip()
            if self.configured_revision_file.exists()
            else ""
        )
        changed = revision != previous
        self._write(
            self.environment_file,
            self._render_environment(environment),
            0o640,
            group=GROUP,
        )
        self._write(
            self.systemd_dir / WEB_SERVICE,
            self._render_web_service(port, workers, timeout, log_level),
            0o644,
        )
        self._write(
            self.systemd_dir / WORKER_SERVICE,
            self._render_worker_service(task_queues),
            0o644,
        )
        self._write(self.configured_revision_file, revision + "\n", 0o600, group=GROUP)
        return changed, revision

    @staticmethod
    def _render_environment(environment: dict[str, str]) -> str:
        lines = []
        for key, value in sorted(environment.items()):
            if "\n" in value or "\r" in value:
                raise ValueError(f"{key} must not contain a newline")
            lines.append(f"{key}={shlex.quote(value)}")
        return "\n".join(lines) + "\n"

    def _render_web_service(self, port: int, workers: int, timeout: int, log_level: str) -> str:
        command = " ".join(
            [
                str(self.current / ".venv" / "bin" / "gunicorn"),
                "pinot_noir.wsgi:application",
                "--bind",
                f"0.0.0.0:{port}",
                "--workers",
                str(workers),
                "--timeout",
                str(timeout),
                "--log-level",
                log_level,
                "--access-logfile",
                "-",
                "--error-logfile",
                "-",
            ]
        )
        return self._render_service("Pinot Noir web application", command, 60)

    def _render_worker_service(self, task_queues: str) -> str:
        command = " ".join(
            [
                str(self.current / ".venv" / "bin" / "python"),
                str(self.current / "manage.py"),
                "db_worker",
                "--queue-name",
                task_queues,
                "--no-reload",
            ]
        )
        return self._render_service("Pinot Noir django-tasks database worker", command, 300)

    def _render_service(self, description: str, command: str, stop_timeout: int) -> str:
        return f"""[Unit]
Description={description}
After=network.target

[Service]
Type=simple
User={USER}
Group={GROUP}
WorkingDirectory={self.data_dir}
EnvironmentFile={self.environment_file}
ExecStart={command}
Restart=always
RestartSec=5
TimeoutStopSec={stop_timeout}
NoNewPrivileges=true
PrivateTmp=true
ProtectHome=true
ProtectSystem=strict
ReadWritePaths={self.data_dir}

[Install]
WantedBy=multi-user.target
"""

    def needs_preparation(self, revision: str) -> bool:
        """Return whether migrations/static preparation still need to run."""
        if not self.prepared_revision_file.exists():
            return True
        return self.prepared_revision_file.read_text(encoding="utf-8").strip() != revision

    def prepare(self, environment: dict[str, str], revision: str, *, leader: bool) -> None:
        """Run release preparation, including leader-only database migrations."""
        if leader:
            self._management("migrate", "--noinput", environment=environment, as_user=True)
        self._management("collectstatic", "--noinput", environment=environment, as_user=False)
        if leader and not self.scheduler_marker.exists():
            self._management("start_weekly_task_scheduler", environment=environment, as_user=True)
            self._management("start_task_pruning", environment=environment, as_user=True)
            self.scheduler_marker.touch()
            shutil.chown(self.scheduler_marker, USER, GROUP)
        self._write(self.prepared_revision_file, revision + "\n", 0o600, group=GROUP)

    def manage(self, *arguments: str, environment: dict[str, str]) -> None:
        """Run a management command as the unprivileged application user."""
        self._management(*arguments, environment=environment, as_user=True)

    def _management(self, *arguments: str, environment: dict[str, str], as_user: bool) -> None:
        command = [
            str(self.current / ".venv" / "bin" / "python"),
            str(self.current / "manage.py"),
            *arguments,
        ]
        if as_user:
            command = ["runuser", "-u", USER, "--", *command]
        self._run(command, cwd=self.data_dir, env=os.environ.copy() | environment)

    def start(self, *, restart: bool) -> None:
        """Enable and start services, restarting them when configuration changed."""
        systemd.daemon_reload()
        for service in SERVICES:
            systemd.service_enable(service)
            if restart:
                systemd.service_restart(service)
            elif not systemd.service_running(service):
                systemd.service_start(service)

    def stop(self) -> None:
        """Stop services whose unit files have been rendered."""
        for service in SERVICES:
            if (self.systemd_dir / service).exists() and systemd.service_running(service):
                systemd.service_stop(service)

    def services_running(self) -> bool:
        """Return whether both workload services are running."""
        return all(systemd.service_running(service) for service in SERVICES)

    def version(self) -> str | None:
        """Read the application version from the active source release."""
        if not self.installed:
            return None
        with (self.current / "pyproject.toml").open("rb") as stream:
            project = tomllib.load(stream)
        return str(project["project"]["version"])

    def _write(self, path: Path, content: str, mode: int, group: str | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.chmod(mode)
        if group is not None:
            shutil.chown(temporary, "root", group)
        temporary.replace(path)

    @staticmethod
    def _run(
        command: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        logger.debug("Running command: %s", shlex.join(command))
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
