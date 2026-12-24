# dashyard

Hosts "bring your own dashboard" containers against "bring your own data" in S3.

You have a container image that is already a working dashboard: Streamlit, Dash, Shiny,
Grafana, anything that serves HTTP. You tell dashyard which image, which port, which S3
locations it may read and which groups may see it. dashyard runs it **unmodified**, gives
it its own address, puts it behind your organisation's sign-in, and stops it when nobody
is looking.

![Registering a dashboard, opening its address, and the dashboard waking up](docs/demo.gif)

```yaml
name: sales                      # becomes the address: sales.<your apps domain>
image: 123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards@sha256:e1ae...4c51
port: 8501                       # the port the container already listens on
data:
  - s3://my-bucket/sales/        # the only S3 it can read
access:
  groups: [analysts]             # who may view it
```

v0 is single-tenant: you deploy it into your own AWS account. There are no pipelines,
datasets or lineage here; that is [pipeyard](https://github.com/hungovercoders/pipeyard).

## Quickstart (5 minutes)

You need Docker, [uv](https://docs.astral.sh/uv/) and [Task](https://taskfile.dev).
`mise install` gets the last two.

```sh
task up      # builds and starts the AWS Emulator (local S3) and dashyard
```

In another terminal:

```sh
task demo    # builds an example Streamlit dashboard, seeds Parquet data, registers it
```

Then open:

- <http://sales.localhost:8000> - the dashboard. It starts when you open it.
- <http://admin.localhost:8000> - the admin UI: state, start, stop, edit, register.

Browsers resolve `*.localhost` to your own machine, so there is nothing to configure.
Locally you are signed in as a made-up person, `dev@localhost`; see
[sign-in](docs/sign-in.md) for the real thing.

Leave the dashboard alone for five minutes and its container is stopped. Open it again
and it comes back. `task down` stops everything.

Behind a proxy, or rate-limited by Docker Hub? `BASE_IMAGE`, `EMULATOR_BASE_IMAGE` and
`DOCKER_BUILD_FLAGS` are passed to every `docker build` (see `Taskfile.yml`).

## How it works

One small FastAPI app. The `Host` header decides which part of it answers:

| Host | What |
| --- | --- |
| `<name>.<domain>` | A dashboard. Every request and WebSocket is forwarded to its container. |
| `admin.<domain>` | The admin UI and the JSON API. |
| `login.<domain>` | Sign-in. The only host that talks to your OpenID Connect provider. |

- **Storage is S3 and nothing else.** Dashboard definitions and state are objects in one
  bucket. There is no database.
- **One container per dashboard**, run by Docker locally and by ECS Fargate in AWS,
  through the same interface.
- **Scale to zero.** A request or an open WebSocket counts as use. After
  `idle_timeout_seconds` without either, the container is stopped; opening the address
  starts it again. `always_on: true` keeps one running.
- **Each dashboard is its own origin with its own session.** A session for one dashboard
  is useless on another, the container never sees it, and dashyard refuses requests one
  dashboard's pages make to another.
- **Each dashboard reads only its own data.** In AWS it runs with an IAM role of its own
  that can read its declared S3 locations and nothing else.
- **What happens is written down.** Sign-ins, refusals, registrations, deploys, and
  every container start and stop go to an audit log in the same bucket.
- **You can see what is used.** The admin UI shows, per dashboard, when it was last
  opened, how many people opened it in 30 days and how long its container ran: enough to
  spot the ones nobody uses and to judge what `always_on` or a `keep_warm` window costs.
- **The deployment decides what is allowed at all.** Set at deploy time: which buckets
  any dashboard may read, which registries images may come from, and whether images must
  be named by digest (in AWS they must, by default). Nobody can register a dashboard
  outside that.

## Documentation

- [Tutorial: host an existing container](docs/tutorial.md), step by step.
- [The dashboard contract](docs/dashboard-contract.md): `dashboard.yaml`, field by field,
  and what a container gets and must do.
- [Sign-in](docs/sign-in.md): OpenID Connect, sessions, and what protects dashboards from
  each other.
- [Deploying to AWS](docs/deploy-aws.md), and deploying dashboards from GitHub Actions.
- [Security](docs/security.md): what dashyard can do in your account, for whoever decides
  whether to deploy it. To report a vulnerability, see [SECURITY.md](SECURITY.md).
- [Contributing](CONTRIBUTING.md), [releasing](docs/releasing.md) and the [changelog](CHANGELOG.md).

## Commands

```
task up            start the emulator and dashyard          task lint     ruff
task demo          register and open the example            task test     pytest (needs Docker)
task down          stop everything                          task deploy   deploy the AWS stack
uv run dashyard deploy dashboard.yaml [--url ...]           task verify-aws   check a real deployment
```

## Not yet

v0 leaves these out on purpose:

- **Secrets beyond naming them.** A dashboard can be given secrets from AWS Secrets
  Manager by name ([how](docs/dashboard-contract.md#secrets)); dashyard does not create,
  rotate or show them.
- **Egress controls by default.** Out of the box, tasks run in public subnets with
  public addresses and open egress: nothing can connect in, but a container can call out
  anywhere. `-c private_dashboards=true` puts them in subnets with no route out; it is
  written and tested against the template, not yet run in a real account, and has a
  fixed monthly cost.
- **Multi-tenant hosting.** One organisation per deployment.
- **Public (unauthenticated) dashboards.** Every dashboard needs `access.groups`.
- **Autoscaling.** One container per dashboard. dashyard itself can run as several tasks
  (`-c dashyard_instances=2`) so that one dying does not take dashboards offline, but it
  does not scale itself with load.
- **Custom domains per dashboard.** Addresses are always `<name>.<apps domain>`.
- **Billing.** dashyard shows who opened each dashboard and how long it ran (below), but
  it does not meter usage for charging anyone.

Also not there: a confidential OIDC client (use a public client with PKCE).

## Status

Built and exercised locally, end to end, in a real browser. The AWS stack **has not yet
been deployed to a real account**. It is deployed, whole, into the AWS Emulator on every
test run, and dashyard is run in AWS mode against it: that proves the template, the IAM
roles and policies, the ECS calls and Cognito sign-in tokens, and stops where a
dashboard's container would start. `task verify-aws` exists to check a real deployment.
The GitHub Action has not yet run on GitHub. See
[deploying to AWS](docs/deploy-aws.md#status).

## Licence

[Apache-2.0](LICENSE). You may use, change and redistribute dashyard, including
commercially; see the licence for the terms. [NOTICE](NOTICE) lists what it bundles.
