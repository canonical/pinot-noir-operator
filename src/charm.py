#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Deploy and operate Pinot Noir on a Juju machine."""

import json
import logging
import re
import secrets
import subprocess
from dataclasses import dataclass
from urllib.parse import urlsplit

import ops
from charmlibs import snap, systemd
from charms.traefik_k8s.v2.ingress import IngressPerAppRequirer
from dpcharmlibs.interfaces import (
    RequirerCommonModel,
    ResourceProviderModel,
    ResourceRequirerEventHandler,
)
from pydantic import ValidationError

import pinot_noir

logger = logging.getLogger(__name__)

APP_SECRET_LABEL = "pinot-noir-django"
LOG_LEVELS = {"debug", "info", "warning", "error", "critical"}
QUEUE_PATTERN = re.compile(r"(?:\*|[A-Za-z0-9_-]+(?:,[A-Za-z0-9_-]+)*)\Z")


@dataclass(frozen=True)
class CharmSettings:
    """Validated workload settings from Juju config."""

    port: int
    workers: int
    timeout: int
    log_level: str
    task_queues: str


class ConfigurationError(Exception):
    """Report invalid charm configuration."""


class RequiredRelationError(Exception):
    """Report a missing required relation."""


class RelationNotReadyError(Exception):
    """Report an established relation without complete data."""


class PinotNoirCharm(ops.CharmBase):
    """Manage Pinot Noir's code, configuration, and machine services."""

    _stored = ops.StoredState()

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self.workload = pinot_noir.PinotNoirWorkload()
        self.database = ResourceRequirerEventHandler(
            self,
            relation_name="database",
            requests=[RequirerCommonModel(resource="pinot_noir")],
            response_model=ResourceProviderModel,
        )
        self.ingress = IngressPerAppRequirer(
            self,
            relation_name="ingress",
            port=self._config_int("port"),
            strip_prefix=True,
        )
        self._stored.set_default(paused=False, listen_port=None)

        for event in (self.on.start, self.on.config_changed, self.on.update_status):
            framework.observe(event, self._reconcile)
        framework.observe(self.on.install, self._on_install)
        framework.observe(self.on.upgrade_charm, self._on_install)
        framework.observe(self.on.stop, self._on_stop)
        framework.observe(self.database.on.resource_created, self._reconcile)
        framework.observe(self.database.on.endpoints_changed, self._reconcile)
        framework.observe(self.database.on.authentication_updated, self._reconcile)
        framework.observe(self.on.database_relation_changed, self._reconcile)
        framework.observe(self.on.database_relation_broken, self._reconcile)
        framework.observe(self.ingress.on.ready, self._reconcile)
        framework.observe(self.ingress.on.revoked, self._reconcile)
        framework.observe(self.on.ingress_relation_broken, self._reconcile)
        framework.observe(self.on.secret_changed, self._reconcile)
        framework.observe(self.on["create-superuser"].action, self._on_create_superuser)
        framework.observe(self.on["pause"].action, self._on_pause_action)
        framework.observe(self.on["resume"].action, self._on_resume_action)

    def _on_install(self, event: ops.EventBase) -> None:
        """Install or replace the immutable application source release."""
        self.unit.status = ops.MaintenanceStatus("installing Pinot Noir source")
        try:
            archive = self.model.resources.fetch("pinot-noir-source")
            self.workload.install(archive)
        except ops.ModelError:
            self.unit.status = ops.BlockedStatus("attach the pinot-noir-source file resource")
            return
        except (OSError, subprocess.CalledProcessError, snap.Error, ValueError) as error:
            logger.error("Pinot Noir installation failed: %s", error)
            self.unit.status = ops.WaitingStatus("installation failed; retrying")
            event.defer()
            return
        version = self.workload.version()
        if version is not None:
            self.unit.set_workload_version(version)
        self._reconcile(event)

    def _reconcile(self, event: ops.EventBase) -> None:
        """Render current relation data and converge both services."""
        if self._stored.paused:
            self.unit.status = ops.MaintenanceStatus("paused: run the resume action to restart")
            return
        if not self.workload.installed:
            self.unit.status = ops.WaitingStatus("waiting for source installation")
            return

        try:
            settings = self._validated_config()
            self._open_port(settings.port)
            self.ingress.provide_ingress_requirements(port=settings.port)
            database = self._database_environment()
            base_url = self._ingress_url()
            environment = self._environment(database, base_url)
            self.unit.status = ops.MaintenanceStatus("configuring Pinot Noir")
            changed, revision = self.workload.configure(
                environment,
                port=settings.port,
                workers=settings.workers,
                timeout=settings.timeout,
                log_level=settings.log_level,
                task_queues=settings.task_queues,
            )
            preparing = self.workload.needs_preparation(revision)
            if preparing:
                self.unit.status = ops.MaintenanceStatus("preparing Pinot Noir release")
                self.workload.prepare(environment, revision, leader=self.unit.is_leader())
            self.workload.start(restart=changed or preparing)
            if not self.workload.services_running():
                raise RelationNotReadyError("waiting for systemd services to start")
        except RequiredRelationError as error:
            self.workload.stop()
            self.unit.status = ops.BlockedStatus(str(error))
            return
        except ConfigurationError as error:
            self.workload.stop()
            self.unit.status = ops.BlockedStatus(str(error))
            return
        except RelationNotReadyError as error:
            self.unit.status = ops.WaitingStatus(str(error))
            return
        except (OSError, subprocess.CalledProcessError, systemd.SystemdError) as error:
            logger.error("Pinot Noir reconciliation failed: %s", error)
            self.workload.stop()
            self.unit.status = ops.BlockedStatus(
                "workload reconciliation failed; check juju debug-log"
            )
            return
        except ops.ModelError as error:
            logger.info("Juju relation data is not ready: %s", error)
            self.unit.status = ops.WaitingStatus("waiting for Juju relation data")
            return

        self.unit.status = ops.ActiveStatus(f"Serving {base_url}")

    def _validated_config(self) -> CharmSettings:
        settings = CharmSettings(
            port=self._config_int("port"),
            workers=self._config_int("gunicorn-workers"),
            timeout=self._config_int("gunicorn-timeout"),
            log_level=str(self.config.get("log-level", "info")),
            task_queues=str(self.config.get("task-queues", "*")).strip(),
        )
        if not 1 <= settings.port <= 65535:
            raise ConfigurationError("port must be between 1 and 65535")
        if settings.workers < 1:
            raise ConfigurationError("gunicorn-workers must be at least 1")
        if settings.timeout < 1:
            raise ConfigurationError("gunicorn-timeout must be at least 1")
        if settings.log_level not in LOG_LEVELS:
            raise ConfigurationError(f"log-level must be one of {', '.join(sorted(LOG_LEVELS))}")
        if not QUEUE_PATTERN.fullmatch(settings.task_queues):
            raise ConfigurationError("task-queues must be '*', or a comma-separated queue list")
        return settings

    def _config_int(self, name: str) -> int:
        value = self.config.get(name)
        if not isinstance(value, int):
            raise ConfigurationError(f"{name} must be an integer")
        return value

    def _open_port(self, port: int) -> None:
        previous = self._stored.listen_port
        if previous == port:
            return
        if isinstance(previous, int):
            self.unit.close_port("tcp", previous)
        self.unit.set_ports(port)
        self._stored.listen_port = port

    def _database_environment(self) -> dict[str, str]:
        relation = self.model.get_relation("database")
        if relation is None:
            raise RequiredRelationError("integrate with Charmed PostgreSQL: database")
        if relation.app is None:
            raise RelationNotReadyError("waiting for the PostgreSQL application")
        try:
            responses = self.database.interface.build_model(
                relation.id, component=relation.app
            ).requests
        except ValidationError as error:
            raise RelationNotReadyError("waiting for valid PostgreSQL relation data") from error
        for response in responses:
            resource = response.resource
            endpoints = response.endpoints
            username = response.username
            password = response.password
            if not resource or not endpoints or not username or not password:
                continue
            endpoint = endpoints.split(",", 1)[0]
            try:
                hostname, port = endpoint.rsplit(":", 1)
            except ValueError as error:
                raise RelationNotReadyError("waiting for a valid PostgreSQL endpoint") from error
            return {
                "POSTGRESQL_DB_NAME": resource,
                "POSTGRESQL_DB_USERNAME": username,
                "POSTGRESQL_DB_PASSWORD": password,
                "POSTGRESQL_DB_HOSTNAME": hostname.removeprefix("[").removesuffix("]"),
                "POSTGRESQL_DB_PORT": port,
            }
        raise RelationNotReadyError("waiting for PostgreSQL credentials")

    def _ingress_url(self) -> str:
        if self.model.get_relation("ingress") is None:
            raise RequiredRelationError("integrate with an ingress provider: ingress")
        url = self.ingress.url
        if not url:
            raise RelationNotReadyError("waiting for ingress URL")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise RelationNotReadyError("waiting for a valid ingress URL")
        return url.rstrip("/")

    def _environment(self, database: dict[str, str], base_url: str) -> dict[str, str]:
        django = self._django_secrets()
        hostname = urlsplit(base_url).hostname
        if hostname is None:  # Guarded by _ingress_url; keeps static type checking precise.
            raise RelationNotReadyError("waiting for a valid ingress hostname")
        environment = {
            "DJANGO_SETTINGS_MODULE": "pinot_noir.settings.production",
            "DJANGO_SECRET_KEY": django["secret-key"],
            "DJANGO_FIELD_ENCRYPTION_KEY_VALUE": django["field-encryption-key"],
            "DJANGO_ALLOWED_HOSTS": json.dumps([hostname]),
            "DJANGO_BASE_URL": base_url,
            "HOME": str(self.workload.data_dir),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(self.workload.current),
            **database,
        }
        environment.update(self._google_oauth_environment())
        return environment

    def _google_oauth_environment(self) -> dict[str, str]:
        """Read optional Google OIDC credentials from a user-owned Juju secret."""
        secret_id = self.config.get("google-oauth-secret")
        if not secret_id:
            return {}
        try:
            content = self.model.get_secret(id=str(secret_id)).get_content(refresh=True)
        except ops.ModelError as error:
            raise ConfigurationError(
                "google-oauth-secret was not found or is not granted to pinot-noir"
            ) from error
        if not all(content.get(key) for key in ("client-id", "client-secret")):
            raise ConfigurationError(
                "google-oauth-secret must contain non-empty client-id and client-secret keys"
            )
        return {
            "GOOGLE_OAUTH_CLIENT_ID": content["client-id"],
            "GOOGLE_OAUTH_CLIENT_SECRET": content["client-secret"],
        }

    def _django_secrets(self) -> dict[str, str]:
        try:
            secret = self.model.get_secret(label=APP_SECRET_LABEL)
        except ops.SecretNotFoundError:
            if not self.unit.is_leader():
                raise RelationNotReadyError("waiting for the leader's Django secret") from None
            secret = self.app.add_secret(
                {
                    "secret-key": secrets.token_urlsafe(48),
                    "field-encryption-key": secrets.token_urlsafe(48),
                },
                label=APP_SECRET_LABEL,
                description="Pinot Noir Django and field-encryption keys",
            )
        content = (
            secret.peek_content() if self.unit.is_leader() else secret.get_content(refresh=True)
        )
        if not all(content.get(key) for key in ("secret-key", "field-encryption-key")):
            raise RelationNotReadyError("waiting for complete Django secrets")
        return content

    def _on_create_superuser(self, event: ops.ActionEvent) -> None:
        """Create a superuser without exposing its password in action data."""
        if not self.workload.installed:
            event.fail("Pinot Noir source is not installed")
            return
        username = str(event.params.get("username", "")).strip()
        email = str(event.params.get("email", "")).strip()
        if not username or not email:
            event.fail("username and email must not be empty")
            return
        secret_id = str(event.params.get("password-secret", ""))
        try:
            secret = self.model.get_secret(id=secret_id)
            password = secret.get_content(refresh=True).get("password", "")
        except ops.ModelError as error:
            logger.info("Could not read the superuser password secret: %s", error)
            event.fail("password-secret was not found or is not granted to pinot-noir")
            return
        if not password:
            event.fail("password-secret must contain a non-empty password key")
            return

        try:
            environment = self._environment(self._database_environment(), self._ingress_url())
            environment["DJANGO_SUPERUSER_PASSWORD"] = password
            self.workload.manage(
                "createsuperuser",
                "--noinput",
                "--username",
                username,
                "--email",
                email,
                environment=environment,
            )
        except (
            ops.ModelError,
            ConfigurationError,
            RequiredRelationError,
            RelationNotReadyError,
        ) as error:
            event.fail(f"could not create superuser: {error}")
            return
        except (OSError, subprocess.CalledProcessError) as error:
            logger.error("Django createsuperuser failed: %s", error)
            event.fail("could not create superuser; check juju debug-log")
            return
        event.set_results({"username": username, "email": email, "result": "superuser created"})

    def _on_pause_action(self, event: ops.ActionEvent) -> None:
        """Stop both services until the resume action is run."""
        try:
            self.workload.stop()
        except systemd.SystemdError as error:
            event.fail(f"could not stop Pinot Noir: {error}")
            return
        self._stored.paused = True
        self.unit.status = ops.MaintenanceStatus("paused: run the resume action to restart")

    def _on_resume_action(self, event: ops.ActionEvent) -> None:
        """Resume normal reconciliation."""
        self._stored.paused = False
        self._reconcile(event)

    def _on_stop(self, _: ops.StopEvent) -> None:
        """Stop local services while Juju removes the unit."""
        try:
            self.workload.stop()
        except systemd.SystemdError as error:
            logger.warning("could not stop Pinot Noir cleanly: %s", error)


if __name__ == "__main__":  # pragma: nocover
    ops.main(PinotNoirCharm)
