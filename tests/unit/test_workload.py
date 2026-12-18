# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import io
import tarfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import pinot_noir
from pinot_noir import PinotNoirWorkload


def make_current_release(workload: PinotNoirWorkload) -> None:
    release = workload.releases_dir / "release"
    release.mkdir(parents=True)
    (release / "manage.py").write_text("# manage\n", encoding="utf-8")
    (release / "pyproject.toml").write_text(
        '[project]\nname = "pinot-noir"\nversion = "1.2.3"\n', encoding="utf-8"
    )
    (release / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (release / ".installed").touch()
    workload.current.parent.mkdir(parents=True, exist_ok=True)
    workload.current.symlink_to(release)


def test_configure_renders_environment_and_both_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(pinot_noir.shutil, "chown", lambda *_, **__: None)
    workload = PinotNoirWorkload(tmp_path)
    make_current_release(workload)

    changed, revision = workload.configure(
        {"DJANGO_ALLOWED_HOSTS": '["pinot.example.com"]', "POSTGRESQL_DB_PORT": "5432"},
        port=8000,
        workers=3,
        timeout=90,
        log_level="info",
        task_queues="default,workshop",
    )

    assert changed is True
    assert revision
    assert workload.environment_file.read_text(encoding="utf-8") == (
        "DJANGO_ALLOWED_HOSTS='[\"pinot.example.com\"]'\nPOSTGRESQL_DB_PORT=5432\n"
    )
    web = (workload.systemd_dir / pinot_noir.WEB_SERVICE).read_text(encoding="utf-8")
    worker = (workload.systemd_dir / pinot_noir.WORKER_SERVICE).read_text(encoding="utf-8")
    assert "gunicorn pinot_noir.wsgi:application" in web
    assert "--bind 0.0.0.0:8000" in web
    assert "--workers 3" in web
    assert "--timeout 90" in web
    assert "manage.py db_worker --queue-name default,workshop --no-reload" in worker
    assert f"WorkingDirectory={workload.data_dir}" in web
    assert "ProtectSystem=strict" in worker
    assert workload.version() == "1.2.3"

    changed_again, same_revision = workload.configure(
        {"DJANGO_ALLOWED_HOSTS": '["pinot.example.com"]', "POSTGRESQL_DB_PORT": "5432"},
        port=8000,
        workers=3,
        timeout=90,
        log_level="info",
        task_queues="default,workshop",
    )
    assert changed_again is False
    assert same_revision == revision


def test_prepare_runs_leader_migrations_and_scheduler_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(pinot_noir.shutil, "chown", lambda *_, **__: None)
    workload = PinotNoirWorkload(tmp_path)
    make_current_release(workload)
    workload.data_dir.mkdir(parents=True)
    run = MagicMock()
    monkeypatch.setattr(workload, "_run", run)

    workload.prepare({"DJANGO_SECRET_KEY": "secret"}, "revision", leader=True)

    commands = [call.args[0] for call in run.call_args_list]
    assert commands[0][0:4] == ["runuser", "-u", "pinot-noir", "--"]
    assert commands[0][-2:] == ["migrate", "--noinput"]
    assert commands[1][-2:] == ["collectstatic", "--noinput"]
    assert commands[2][-1] == "start_weekly_task_scheduler"
    assert commands[3][-1] == "start_task_pruning"
    assert not workload.needs_preparation("revision")

    run.reset_mock()
    workload.prepare({"DJANGO_SECRET_KEY": "secret"}, "revision", leader=True)
    assert len(run.call_args_list) == 2


def test_non_leader_prepare_only_collects_static(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(pinot_noir.shutil, "chown", lambda *_, **__: None)
    workload = PinotNoirWorkload(tmp_path)
    make_current_release(workload)
    workload.data_dir.mkdir(parents=True)
    run = MagicMock()
    monkeypatch.setattr(workload, "_run", run)

    workload.prepare({}, "revision", leader=False)

    assert run.call_count == 1
    assert run.call_args.args[0][-2:] == ["collectstatic", "--noinput"]


def test_ensure_uv_uses_snap_library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workload = PinotNoirWorkload(tmp_path)
    ensure_installed = MagicMock()
    run = MagicMock()
    monkeypatch.setattr(pinot_noir.snap, "ensure_installed", ensure_installed)
    monkeypatch.setattr(workload, "_run", run)

    workload._ensure_uv()

    ensure_installed.assert_called_once_with("astral-uv", classic=True, update=False)
    run.assert_not_called()


def test_archive_extraction_rejects_parent_traversal(tmp_path: Path):
    archive = tmp_path / "unsafe.tar"
    with tarfile.open(archive, "w") as output:
        member = tarfile.TarInfo("../escape")
        payload = b"not allowed"
        member.size = len(payload)
        output.addfile(member, io.BytesIO(payload))

    with pytest.raises(ValueError, match="unsafe path"):
        PinotNoirWorkload._extract_archive(archive, tmp_path / "destination")


def test_archive_extraction_rejects_links(tmp_path: Path):
    archive = tmp_path / "unsafe.tar"
    with tarfile.open(archive, "w") as output:
        member = tarfile.TarInfo("link")
        member.type = tarfile.SYMTYPE
        member.linkname = "/etc/passwd"
        output.addfile(member)

    with pytest.raises(ValueError, match="unsupported member"):
        PinotNoirWorkload._extract_archive(archive, tmp_path / "destination")
