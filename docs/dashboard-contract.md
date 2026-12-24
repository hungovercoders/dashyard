# The dashboard contract

A dashboard is a container image that already works: it listens on a port and serves a web
app at `/`. dashyard runs it **unmodified**. You describe it in a `dashboard.yaml`, and
that file is the whole agreement between your container and dashyard.

```yaml
name: sales                      # becomes the subdomain: sales.<apps domain>
image: 123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards@sha256:e1ae...4c51
port: 8501                       # the port the container already listens on
data:                            # S3 locations it may read; nothing else
  - s3://my-bucket/sales/
access:
  groups: [analysts]             # who may view it, from the sign-in token's groups claim
cpu: 256
memory: 512
idle_timeout_seconds: 300
always_on: false
env: { REGION_FILTER: "EMEA" }   # plain settings, stored and shown as text
secrets:                         # names of secrets in AWS Secrets Manager, never values
  DB_PASSWORD: dashyard/sales/db:password
```

## Fields

| Field | Required | Default | Rules |
| --- | --- | --- | --- |
| `name` | yes | | 1-40 characters: lowercase letters, digits and hyphens; starts with a letter, does not end with a hyphen. Not one of the reserved names `login`, `auth`, `admin`, `www`, `api`. |
| `image` | yes | | An image the runner can pull: a local Docker image, or an ECR URI in AWS. No spaces. Must come from a registry this dashyard allows (see below). |
| `port` | yes | | 1-65535. The port the container listens on. |
| `data` | no | `[]` | Up to 20 S3 locations, each `s3://bucket/` or `s3://bucket/folder/`. A folder must end with `/`. No wildcards. Not dashyard's own bucket. Only buckets this dashyard allows (see below). |
| `access.groups` | yes | | At least one group. A person may view the dashboard if their sign-in token lists any of them. There are no public dashboards. |
| `cpu` | no | `256` | Fargate CPU units: 256, 512, 1024, 2048 or 4096. |
| `memory` | no | `512` | MiB, and a size Fargate allows for that `cpu` (see below). |
| `idle_timeout_seconds` | no | `300` | 60-86400. The container is stopped after this long with no request and no open WebSocket. |
| `always_on` | no | `false` | `true` keeps one container running whether or not anyone is looking. |
| `keep_warm` | no | `[]` | Times of the week to keep it running without a visitor; see below. |
| `health_path` | no | | A path starting with `/`. dashyard requests it to decide the container is ready, and only a 2xx or 3xx answer counts. Without it, any answer to `/` counts. |
| `start_timeout_seconds` | no | `300` | 10-3600. How long the container may take to become ready before it is stopped as failed. |
| `env` | no | `{}` | Environment variables, as text. Names may not start with `AWS_` or `DASHYARD_`, and may not look like secrets (see below). |
| `secrets` | no | `{}` | Environment variable to the **name** of a secret in AWS Secrets Manager, optionally `:field` for one field of a JSON secret. Up to 20. Only the dashboard's own: names starting `<prefix><dashboard name>/`. See [secrets](#secrets). |

Unknown fields are an error, so a typo is caught rather than ignored.

Valid sizes (enforced locally too, so what validates on a laptop runs in AWS):

| `cpu` | `memory` (MiB) |
| --- | --- |
| 256 | 512, 1024, 1536, 2048 |
| 512 | 1024 to 4096, in steps of 1024 |
| 1024 | 2048 to 8192, in steps of 1024 |
| 2048 | 4096 to 16384, in steps of 1024 |
| 4096 | 8192 to 30720, in steps of 1024 |

## What a deployment allows

Three settings are made where dashyard is deployed, not in `dashboard.yaml`, and apply
to everyone: administrators and deploying repositories alike.

| Setting | Limits | Example |
| --- | --- | --- |
| `DASHYARD_DATA_BUCKETS` | The buckets `data` may name. | `sales-data,shared-data` |
| `DASHYARD_IMAGE_REGISTRIES` | Where `image` may come from. | `123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards,grafana/` |
| `DASHYARD_REQUIRE_DIGESTS` | `image` must be named by digest. | `true` |

The first two are comma-separated allowlists. Empty or `*` means no restriction, which
is the default locally. The AWS stack always sets both: you must name the data buckets,
and images default to the stack's own ECR repository only (see
[deploying to AWS](deploy-aws.md)).

With `DASHYARD_REQUIRE_DIGESTS=true`, an image must end in `@sha256:` and 64 hex digits:
`.../dashboards@sha256:e1ae...4c51`, or `.../dashboards:sales-1.4@sha256:e1ae...4c51` if
you want a tag in there for people to read. A tag alone is refused, because a tag can be
pointed at different code later and a digest cannot: what was registered is exactly what
runs, every time it starts. `docker push` prints the digest. It is off by default
locally, where images built in place have no digest, and on by default in the AWS stack.

An image is compared with each registry entry **as it is written**, up to a boundary: the
entry `example.com/team` allows `example.com/team:v1`, `example.com/team@sha256:...` and
`example.com/team/app:v1`, but not `example.com/team-other:v1`. An entry ending in `/`
allows everything under it. Docker's shorthand is not expanded: `grafana/` allows
`grafana/grafana:11` and not `docker.io/grafana/grafana:11`.

All three are checked when a dashboard is registered and again each time it starts, so
tightening one stops dashboards that no longer fit (they show the reason on their admin
page). In AWS the bucket list is also built into the permissions boundary of every
dashboard's role, so IAM enforces it whatever dashyard does. The registry list and the
digest rule are enforced by dashyard alone.

## Validation

A `dashboard.yaml` is checked when it is registered, and everything wrong with it is
reported at once:

```
name: 'login' is reserved by dashyard; choose another name
port: Input should be less than or equal to 65535
data: 's3://bucket/sales' must end with '/': a location is a folder, so that 'sales/' does not also cover 'sales-private/'
access.groups: List should have at least 1 item after validation, not 0
data: the bucket 'payroll' is not one this dashyard lets dashboards read. Allowed: sales-data, shared-data
image: 'nginx:latest' is named by tag, and a tag can be moved to different code later. This dashyard only runs images named by digest: <repository>@sha256:<64 hex digits> (docker push prints it)
image: 'nginx:latest' is not from a registry this dashyard runs images from. Allowed: 123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards
env: DB_PASSWORD looks like a secret, and env values are stored and shown as plain text. Put it in Secrets Manager and name it under 'secrets' instead
secrets.DB_PASSWORD: 'dashyard/ops/db' is not one of this dashboard's own secrets. They are the ones whose names start with 'dashyard/sales/'
secrets.DB_PASSWORD: the secret 'dashyard/sales/db' does not exist in Secrets Manager. Create it there first; dashyard only ever holds its name
colour: Extra inputs are not permitted
```

The rules live in one place, `src/dashyard/contract.py`.

## What the container gets

- **Its own address.** `https://<name>.<apps domain>/`, the whole host. Every path and
  every WebSocket on that host is forwarded to the container exactly as the browser sent
  it, except paths under `/_dashyard/`, which dashyard keeps for itself. There is no URL
  prefix to configure.
- **Its `env`**, plus `AWS_REGION`, `AWS_DEFAULT_REGION`, `DASHYARD_NAME` and
  `DASHYARD_VIEWER_PUBLIC_KEY`.
- **Its `secrets`**, as environment variables, read from Secrets Manager when the
  container starts. See [secrets](#secrets).
- **Read-only AWS credentials limited to its `data` locations**, supplied the way the AWS
  SDKs already look for them, so `boto3.client("s3")` and its equivalents just work.
  Locally the credentials are for the AWS Emulator, which also needs `AWS_ENDPOINT_URL`
  and `AWS_CA_BUNDLE`; dashyard sets both. (The emulator has no IAM, so the limit to
  `data` is only enforced in AWS.)
- **The original `Host` header**, and `X-Forwarded-Host` / `X-Forwarded-Proto`.
- **Who is looking**, in an `X-Dashyard-Viewer` header on every request: a short-lived
  signed token (JWT, ES256) with the viewer's `sub`, `email` and `groups`. The key to
  check it with is in `DASHYARD_VIEWER_PUBLIC_KEY`. Using it is optional; see
  [sign-in](sign-in.md#telling-the-container-who-is-looking).
- **A writable, throwaway filesystem.** Nothing written in the container survives a stop.

## Secrets

A dashboard that needs a database password or an API key names it; it never contains it.

```yaml
secrets:
  DB_PASSWORD: dashyard/sales/db:password   # the "password" field of a JSON secret
  API_TOKEN: dashyard/sales/api             # the whole secret, as text
```

1. Create the secret in AWS Secrets Manager yourself, named
   `<prefix><dashboard name>/<anything>`. The prefix is the deployment's (`dashyard/`
   locally; in AWS whatever `-c secrets_prefix=` was given, and without it dashboards
   get no secrets at all).
2. Name it in `dashboard.yaml`. Registration is refused if it is not there, or is not
   the dashboard's own.
3. When the container starts, the variable holds the secret's value.

What this does and does not protect:

- **dashyard holds names, not values.** In AWS it is ECS that reads the secret and puts
  it in the container's environment; dashyard's own role may look a secret up by name
  and may not read one. Definitions, the audit log and the admin UI show the name only.
- **A secret belongs to a dashboard name.** `sales` cannot be given `dashyard/ops/...`.
  So whoever may register a dashboard called `sales` (an administrator, or a repository
  allowed to deploy that name) can have its secrets handed to an image of their choosing.
  Decide who may deploy a name with that in mind.
- **The container can read its own secrets, and so can its code.** They are environment
  variables. A changed secret is picked up at the container's next start, not before.
- The container's AWS credentials are unchanged: read-only S3. It cannot call Secrets
  Manager itself.
- Secrets encrypted with a KMS key of your own need that key to allow the stack's
  dashboard execution role; the stack does not arrange that. The default key works.

Locally there is no ECS, so dashyard itself reads the secret from the AWS Emulator and
passes it on. That is a stand-in for trying a dashboard out, with the emulator's
secrets (`aws secretsmanager create-secret` against it), not the arrangement above.

## What the container never gets

- The viewer's dashyard session, or any `Authorization` header. Cookies whose names start
  with `dashyard` (or `__Host-dashyard`) are dashyard's and are removed.
- Any header starting with `X-Dashyard-` that the browser sent.
- Requests made by a page on another origin, such as another dashboard. dashyard refuses
  them (by `Origin` and `Sec-Fetch-Site`) before they reach the container. Following a
  link to the dashboard is fine; framing it in another site's page is not.
- A WebSocket without an `Origin` header. Browsers always send one.
- Access to S3 locations it did not declare, or to dashyard's own bucket.
- Inbound connections from anything but dashyard.

## What dashyard expects of the container

- It answers HTTP on `port` within five minutes of starting (or `start_timeout_seconds`).
  dashyard decides "ready" by making an HTTP request to `/`; any response counts, whatever
  its status, and so does a page that is slow to build. If that is too generous for your
  app (it answers before it can serve, or `/` is a slow page), set `health_path` to
  something cheap that says "ready": then only a 2xx or 3xx answer from that path counts.
  Viewers see the "starting" page until it does.
- A single request may take up to ten minutes. After that the viewer gets a 504.
- It serves at `/`.
- It copes with being stopped at any moment and started again later. With
  `always_on: false` that happens whenever nobody has used it for `idle_timeout_seconds`.
- It does not set cookies for a parent domain. dashyard drops any `Set-Cookie` whose
  `Domain` is not the dashboard's own host.

Frameworks that check a request's origin themselves normally need no special settings:
the container sees the same `Host` the browser used, on WebSockets too, so its own checks
pass. Streamlit runs with its CORS and XSRF protection left on (the example does, file
uploads included); it only needs `$HOME` to be writable. If a framework compares against
a fixed address of its own instead, tell it the dashboard's address or switch that check
off; dashyard has already refused requests from other origins.

## Life cycle

| State | Meaning |
| --- | --- |
| `stopped` | No container. Opening the dashboard's address starts one. |
| `starting` | The container has been started and has not answered HTTP yet. Visitors see a page that reloads itself. |
| `running` | Requests are forwarded. |

- **Scale to zero.** A request or an open WebSocket counts as use. After
  `idle_timeout_seconds` without either, the container is stopped. dashyard looks every
  15 seconds.
- **Wake on open.** Opening the address of a stopped dashboard starts it.
- **Failures.** If the container exits, or never answers, the dashboard is `stopped` with
  an error that is shown on its admin page, along with the last 200 lines the container
  wrote (also for a running one). That output is for administrators only. Visitors see a short page with a "Try again"
  button rather than the logs. A failed dashboard is not restarted just because someone
  reloads the page.
- **`always_on`.** dashyard starts it without waiting for a visitor, never stops it for
  being idle, and restarts it after a failure (waiting a minute between attempts).
  Stopping it from the admin UI holds it stopped until someone starts or opens it.
- **`keep_warm`.** A stopped dashboard takes as long to come back as a container takes to
  start. To spare people that wait when they are most likely to look, without paying for
  `always_on`, list the times to keep it up:

  ```yaml
  keep_warm:
    - days: [mon, tue, wed, thu, fri]   # left out: every day
      from: "08:30"                      # in quotes: YAML reads a bare 08:30 as a number
      to: "18:00"
      timezone: Europe/London            # left out: UTC
  ```

  Inside a window dashyard starts it without waiting for a visitor, does not stop it for
  being idle, and restarts it after a failure, exactly as for `always_on`. Outside every
  window it scales to zero as usual. A window is within one day; for one that runs past
  midnight, write two. Daylight saving is followed, because the times are local to
  `timezone`. dashyard looks every 15 seconds, so a window opens and closes to within
  that.
- **Changes.** Saving a changed `dashboard.yaml` stops the running container; the next
  start uses the new definition. If two people edit the same dashboard in the admin UI
  at once, the second save is refused and says so, rather than overwriting the first. A
  deploy (the API, the CLI, the GitHub Action) always wins: it means "make it this".

## Not in the contract yet

More than one instance, custom domains, and public dashboards. See the "Not yet" list in the README.
