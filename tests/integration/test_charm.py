# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

import os
import pathlib

import jubilant
import pytest

SOURCE = os.environ.get("PINOT_NOIR_SOURCE")
INGRESS_OFFER = os.environ.get("PINOT_NOIR_INGRESS_OFFER")

pytestmark = pytest.mark.skipif(
    not SOURCE or not INGRESS_OFFER,
    reason="set PINOT_NOIR_SOURCE and PINOT_NOIR_INGRESS_OFFER to run deployment tests",
)


@pytest.mark.juju_setup
def test_deploy_with_postgresql_and_ingress(charm: pathlib.Path, juju: jubilant.Juju):
    """Deploy a fully related application and wait for its URL to become active."""
    assert SOURCE is not None
    assert INGRESS_OFFER is not None
    juju.deploy(
        charm,
        app="pinot-noir",
        resources={"pinot-noir-source": SOURCE},
    )
    juju.deploy("postgresql", app="postgresql", channel="16/stable")
    juju.integrate("pinot-noir:database", "postgresql:database")
    juju.integrate("pinot-noir:ingress", INGRESS_OFFER)
    juju.wait(jubilant.all_active, timeout=1800)

    status = juju.status()
    assert status.apps["pinot-noir"].app_status.message.startswith("Serving http")
