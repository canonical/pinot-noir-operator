# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

from unittest.mock import MagicMock

import pytest
from charms.traefik_k8s.v2.ingress import IngressPerAppRequirer
from ops import testing

from charm import APP_SECRET_LABEL, PinotNoirCharm

DATABASE_ENV = {
    "POSTGRESQL_DB_NAME": "pinot_noir",
    "POSTGRESQL_DB_USERNAME": "pinot-user",
    "POSTGRESQL_DB_PASSWORD": "database-password",
    "POSTGRESQL_DB_HOSTNAME": "10.20.30.40",
    "POSTGRESQL_DB_PORT": "5432",
}


@pytest.fixture
def workload(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    workload = MagicMock()
    workload.installed = True
    workload.data_dir = "/var/lib/pinot-noir"
    workload.current = "/opt/pinot-noir/current"
    workload.configure.return_value = (False, "revision")
    workload.needs_preparation.return_value = False
    workload.services_running.return_value = True
    monkeypatch.setattr("charm.pinot_noir.PinotNoirWorkload", lambda: workload)
    monkeypatch.setattr(
        IngressPerAppRequirer, "provide_ingress_requirements", lambda *_, **__: None
    )
    return workload


def make_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PinotNoirCharm, "_database_environment", lambda _: DATABASE_ENV.copy())
    monkeypatch.setattr(PinotNoirCharm, "_ingress_url", lambda _: "https://pinot.example.com")


def test_reconcile_active_and_creates_stable_secrets(
    monkeypatch: pytest.MonkeyPatch, workload: MagicMock
):
    make_ready(monkeypatch)
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.start(), testing.State(leader=True))

    assert state_out.unit_status == testing.ActiveStatus("Serving https://pinot.example.com")
    secret = state_out.get_secret(label=APP_SECRET_LABEL)
    assert secret.latest_content is not None
    assert set(secret.latest_content) == {"secret-key", "field-encryption-key"}
    environment = workload.configure.call_args.args[0]
    assert environment["DJANGO_SECRET_KEY"] == secret.latest_content["secret-key"]
    assert (
        environment["DJANGO_FIELD_ENCRYPTION_KEY_VALUE"]
        == secret.latest_content["field-encryption-key"]
    )
    assert environment["DJANGO_ALLOWED_HOSTS"] == '["pinot.example.com"]'
    assert environment["DJANGO_BASE_URL"] == "https://pinot.example.com"
    assert environment["POSTGRESQL_DB_HOSTNAME"] == "10.20.30.40"
    workload.start.assert_called_once_with(restart=False)


def test_leader_prepares_release_and_restarts(
    monkeypatch: pytest.MonkeyPatch, workload: MagicMock
):
    make_ready(monkeypatch)
    workload.configure.return_value = (True, "new-revision")
    workload.needs_preparation.return_value = True
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.config_changed(), testing.State(leader=True))

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    workload.prepare.assert_called_once()
    assert workload.prepare.call_args.kwargs["leader"] is True
    workload.start.assert_called_once_with(restart=True)


def test_non_leader_skips_migrations(monkeypatch: pytest.MonkeyPatch, workload: MagicMock):
    make_ready(monkeypatch)
    workload.needs_preparation.return_value = True
    django_secret = testing.Secret(
        tracked_content={"secret-key": "django", "field-encryption-key": "fields"},
        label=APP_SECRET_LABEL,
        owner="app",
    )
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.start(), testing.State(leader=False, secrets={django_secret}))

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    assert workload.prepare.call_args.kwargs["leader"] is False


def test_missing_database_blocks_and_stops(workload: MagicMock):
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.start(), testing.State(leader=True))

    assert state_out.unit_status == testing.BlockedStatus(
        "integrate with Charmed PostgreSQL: database"
    )
    workload.stop.assert_called_once_with()


def test_missing_ingress_blocks(monkeypatch: pytest.MonkeyPatch, workload: MagicMock):
    monkeypatch.setattr(PinotNoirCharm, "_database_environment", lambda _: DATABASE_ENV.copy())
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.start(), testing.State(leader=True))

    assert state_out.unit_status == testing.BlockedStatus(
        "integrate with an ingress provider: ingress"
    )


def test_incomplete_database_waits(monkeypatch: pytest.MonkeyPatch, workload: MagicMock):
    monkeypatch.setattr(
        PinotNoirCharm,
        "_database_environment",
        lambda _: (_ for _ in ()).throw(
            __import__("charm").RelationNotReadyError("waiting for PostgreSQL credentials")
        ),
    )
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.start(), testing.State(leader=True))

    assert state_out.unit_status == testing.WaitingStatus("waiting for PostgreSQL credentials")


def test_invalid_worker_count_blocks(workload: MagicMock):
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(
        ctx.on.config_changed(),
        testing.State(leader=True, config={"gunicorn-workers": 0}),
    )

    assert state_out.unit_status == testing.BlockedStatus("gunicorn-workers must be at least 1")
    workload.stop.assert_called_once_with()


def test_database_relation_writes_v0_request(workload: MagicMock):
    database = testing.Relation(
        endpoint="database",
        interface="postgresql_client",
        remote_app_name="postgresql",
    )
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(
        ctx.on.relation_created(database),
        testing.State(leader=True, relations={database}),
    )

    local_data = state_out.get_relation(database.id).local_app_data
    assert local_data["database"] == "pinot_noir"


def test_existing_v1_relation_is_upgraded_to_v0_request(workload: MagicMock):
    database = testing.Relation(
        endpoint="database",
        interface="postgresql_client",
        remote_app_name="postgresql",
        local_app_data={"version": "v1", "requests": "[]"},
    )
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(
        ctx.on.start(),
        testing.State(leader=True, relations={database}),
    )

    local_data = state_out.get_relation(database.id).local_app_data
    assert local_data["database"] == "pinot_noir"


def test_database_relation_data_is_mapped_to_paas_environment(
    monkeypatch: pytest.MonkeyPatch, workload: MagicMock
):
    monkeypatch.setattr(PinotNoirCharm, "_ingress_url", lambda _: "https://pinot.example.com")
    database_secret = testing.Secret(
        tracked_content={"username": "relation-user", "password": "relation-password"},
        owner=None,
    )
    database = testing.Relation(
        endpoint="database",
        interface="postgresql_client",
        remote_app_name="postgresql",
        remote_app_data={
            "database": "pinot_noir",
            "endpoints": "10.20.30.40:5432",
            "secret-user": database_secret.id,
        },
    )
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(
        ctx.on.start(),
        testing.State(leader=True, relations={database}, secrets={database_secret}),
    )

    assert isinstance(state_out.unit_status, testing.ActiveStatus)
    environment = workload.configure.call_args.args[0]
    assert environment["POSTGRESQL_DB_USERNAME"] == "relation-user"
    assert environment["POSTGRESQL_DB_PASSWORD"] == "relation-password"
    assert environment["POSTGRESQL_DB_HOSTNAME"] == "10.20.30.40"
    assert environment["POSTGRESQL_DB_PORT"] == "5432"


def test_google_oauth_secret_is_mapped_to_environment(
    monkeypatch: pytest.MonkeyPatch, workload: MagicMock
):
    make_ready(monkeypatch)
    oauth_secret = testing.Secret(
        tracked_content={"client-id": "client.example", "client-secret": "oauth-secret"},
        owner=None,
    )
    ctx = testing.Context(PinotNoirCharm)

    ctx.run(
        ctx.on.config_changed(),
        testing.State(
            leader=True,
            config={"google-oauth-secret": oauth_secret.id},
            secrets={oauth_secret},
        ),
    )

    environment = workload.configure.call_args.args[0]
    assert environment["GOOGLE_OAUTH_CLIENT_ID"] == "client.example"
    assert environment["GOOGLE_OAUTH_CLIENT_SECRET"] == "oauth-secret"


def test_incomplete_google_oauth_secret_blocks(
    monkeypatch: pytest.MonkeyPatch, workload: MagicMock
):
    make_ready(monkeypatch)
    oauth_secret = testing.Secret(tracked_content={"client-id": "client.example"}, owner=None)
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(
        ctx.on.config_changed(),
        testing.State(
            leader=True,
            config={"google-oauth-secret": oauth_secret.id},
            secrets={oauth_secret},
        ),
    )

    assert state_out.unit_status == testing.BlockedStatus(
        "google-oauth-secret must contain non-empty client-id and client-secret keys"
    )
    workload.stop.assert_called_once_with()


def test_create_superuser_uses_secret_password_without_exposing_it(
    monkeypatch: pytest.MonkeyPatch, workload: MagicMock
):
    make_ready(monkeypatch)
    password_secret = testing.Secret(
        tracked_content={"password": "super-secret-password"},
        owner=None,
    )
    ctx = testing.Context(PinotNoirCharm)

    ctx.run(
        ctx.on.action(
            "create-superuser",
            params={
                "username": "admin",
                "email": "admin@example.com",
                "password-secret": password_secret.id,
            },
        ),
        testing.State(leader=True, secrets={password_secret}),
    )

    workload.manage.assert_called_once_with(
        "createsuperuser",
        "--noinput",
        "--username",
        "admin",
        "--email",
        "admin@example.com",
        environment=workload.manage.call_args.kwargs["environment"],
    )
    environment = workload.manage.call_args.kwargs["environment"]
    assert environment["DJANGO_SUPERUSER_PASSWORD"] == "super-secret-password"
    assert ctx.action_results == {
        "username": "admin",
        "email": "admin@example.com",
        "result": "superuser created",
    }
    assert "super-secret-password" not in str(ctx.action_results)


def test_create_superuser_rejects_secret_without_password(workload: MagicMock):
    password_secret = testing.Secret(tracked_content={"not-password": "value"}, owner=None)
    ctx = testing.Context(PinotNoirCharm)

    with pytest.raises(testing.ActionFailed, match="must contain a non-empty password key"):
        ctx.run(
            ctx.on.action(
                "create-superuser",
                params={
                    "username": "admin",
                    "email": "admin@example.com",
                    "password-secret": password_secret.id,
                },
            ),
            testing.State(leader=True, secrets={password_secret}),
        )

    workload.manage.assert_not_called()


def test_pause_action_stops_services(workload: MagicMock):
    ctx = testing.Context(PinotNoirCharm)

    state_out = ctx.run(ctx.on.action("pause"), testing.State())

    assert state_out.unit_status == testing.MaintenanceStatus(
        "paused: run the resume action to restart"
    )
    workload.stop.assert_called_once_with()
