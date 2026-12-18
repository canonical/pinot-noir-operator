# Pinot Noir operator

A machine charm for [Pinot Noir](https://github.com/canonical/pinot-noir).

## Build

Install Charmcraft and uv. The application checkout must be clean because the
resource is built from its committed `HEAD`:

```sh
cd /root/code/pdbq/pinot-noir-operator
scripts/build-source-resource.sh ../pinot-noir pinot-noir.tar.gz
uv lock
charmcraft pack
```

The source installer uses `charmlibs.snap.ensure_installed` to install the
classic `astral-uv` snap when it is absent (without refreshing an existing
installation), then uses uv to install Python 3.13 and the application's locked
production dependencies. Units therefore need network
access to the Snap Store, Python distribution sites, and package indexes during
installation. The application's custom `collectstatic` command also downloads
its pinned Vanilla CSS asset during release preparation.

## Deploy

Deploy the packed charm with the source resource and Charmed PostgreSQL:

```sh
juju deploy ./pinot-noir_amd64.charm \
  --resource pinot-noir-source=./pinot-noir.tar.gz
juju deploy postgresql --channel 16/stable
juju integrate pinot-noir:database postgresql:database
```

Offer ingress from a Kubernetes model running `traefik-k8s`, then consume that
offer from the machine model. For example, in the Kubernetes model:

```sh
juju deploy traefik-k8s --trust
juju offer traefik-k8s:ingress
```

Return to the machine model and integrate the resulting offer:

```sh
juju integrate pinot-noir:ingress <ingress-offer>
```

The application becomes active only after PostgreSQL credentials and an
ingress URL are available. Its status then reports `Serving <URL>`. Configure
DNS and TLS at the ingress provider for the desired public URL.

## Configuration and secrets

The charm creates one application-owned Juju secret containing independent
Django and field-encryption keys. These values are shared by all units and are
not automatically rotated; back them up with the Juju model. The environment
file is root-owned and readable only by root and the `pinot-noir` group.

Available configuration:

- `port` (default `8000`): Gunicorn listen and ingress backend port.
- `gunicorn-workers` (default `2`): web worker process count.
- `gunicorn-timeout` (default `120`): web worker timeout in seconds.
- `log-level` (default `info`): Gunicorn log level.
- `task-queues` (default `*`): queues consumed by `manage.py db_worker`.
  Set a comma-separated list such as `default,workshop` to restrict them.

Use `juju run pinot-noir/0 pause` to stop both services and
`juju run pinot-noir/0 resume` to reconcile and restart them.

## Enable Google OAuth login

Create one Juju secret containing both OAuth web-client credentials, grant it to
Pinot Noir, and reference it with the `google-oauth-secret` config option:

```sh
juju add-secret pinot-noir-google-oauth \
  client-id=<google-oauth-client-id> \
  client-secret=<google-oauth-client-secret>
juju grant-secret <secret-uri> pinot-noir
juju config pinot-noir google-oauth-secret=<secret-uri>
```

The charm maps these keys to `GOOGLE_OAUTH_CLIENT_ID` and
`GOOGLE_OAUTH_CLIENT_SECRET` in the service environment. Configure the Google
OAuth client's authorized redirect URI as `<ingress-url>/oidc/callback/`.
Pinot Noir matches Google users to existing active users by verified email; it
does not automatically create users.

Use `juju update-secret <secret-uri> ...` to rotate the credentials. To disable
Google OAuth, run `juju config pinot-noir --reset google-oauth-secret`.

## Create the initial administrator

Create a Juju secret containing the desired password and grant it to the
application.

```sh
juju add-secret pinot-noir-admin password#file=/secure/path/admin-password.txt
juju grant-secret <secret-uri> pinot-noir
juju run pinot-noir/0 create-superuser \
  username=admin \
  email=admin@example.com \
  password-secret=<secret-uri>
```

The action runs `manage.py createsuperuser --noinput` with the password passed
through `DJANGO_SUPERUSER_PASSWORD`. It requires the same installed source,
PostgreSQL relation, and ingress URL as the running workload. Remove the
password secret with `juju remove-secret <secret-uri>` after the account has
been created, unless it is needed again.

## Upgrade

Build a new resource and charm, then attach both during refresh:

```sh
scripts/build-source-resource.sh ../pinot-noir pinot-noir.tar.gz
charmcraft pack
juju refresh pinot-noir \
  --path ./pinot-noir_amd64.charm \
  --resource pinot-noir-source=./pinot-noir.tar.gz
```

The new release is prepared before services restart. The leader runs database
migrations; every unit collects static files and restarts its web and task
worker services. Previous content-addressed releases remain on disk for
inspection, although rollback and release pruning are not automated yet.

## Test

```sh
uvx tox -e lint
uvx tox -e unit
```

The integration test requires a Juju controller, a packed charm and source
archive, and a Traefik offer. Enable it with:

```sh
export PINOT_NOIR_SOURCE="$PWD/pinot-noir.tar.gz"
export PINOT_NOIR_INGRESS_OFFER="<ingress-offer>"
uvx tox -e integration
```
