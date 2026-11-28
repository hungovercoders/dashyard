# Tutorial: host an existing container

You will take a container that already exists and knows nothing about dashyard, give it
its own address behind sign-in, then do the same for a dashboard that reads data from S3.
Everything runs on your machine. About 15 minutes.

You need Docker, [uv](https://docs.astral.sh/uv/) and [Task](https://taskfile.dev)
(`mise install` gets the last two).

## 1. Start dashyard

```sh
task up
```

This builds and starts the AWS Emulator (local S3) and runs dashyard on port 8000. Leave
it running and use a second terminal for the rest.

Open <http://admin.localhost:8000>. You are signed in as `dev@localhost`: with no sign-in
provider configured, dashyard signs everyone in as one made-up person who is in the groups
`admins` and `analysts`. The list is empty.

## 2. Describe a container you did not build

Grafana publishes an image that listens on port 3000 and serves at `/`. That is all
dashyard needs from a container. Save this as `metrics.yaml`:

```yaml
name: metrics
image: grafana/grafana:11.4.0
port: 3000                       # the port Grafana listens on
access:
  groups: [analysts]
env:
  # Grafana's own settings: no second sign-in behind dashyard's, and no news feed.
  GF_AUTH_ANONYMOUS_ENABLED: "true"
  GF_AUTH_ANONYMOUS_ORG_ROLE: Viewer
  GF_AUTH_DISABLE_LOGIN_FORM: "true"
  GF_NEWS_NEWS_FEED_ENABLED: "false"
```

`name` becomes the address. `port` is whatever the image already uses. `access.groups`
says who may look. `env` is passed to the container as it is; these four are Grafana's
own settings and mean nothing to dashyard.

## 3. Deploy it

```sh
uv run dashyard deploy metrics.yaml
```

```
deployed 'metrics' (grafana/grafana:11.4.0) using the local dev sign-in
it is at http://metrics.localhost:8000/
```

Nothing is running yet. Open <http://metrics.localhost:8000/>. You see "starting" for a
few seconds (longer the first time, while Docker pulls the image), then Grafana.

What happened: your browser had no session for `metrics`, so it was sent to
`login.localhost:8000`, which checked that you are in `analysts` and sent you back with a
one-minute ticket. `metrics.localhost:8000` swapped the ticket for its own cookie, started
the container, and began forwarding. Grafana never saw that cookie.

Look at <http://admin.localhost:8000/dashboards/metrics>: the state is `running`, with
Stop, Edit YAML and Remove.

## 4. Watch it scale to zero

A dashboard runs only while someone uses it. Lower the idle timeout to see it. Add this
line to `metrics.yaml`:

```yaml
idle_timeout_seconds: 60
```

```sh
uv run dashyard deploy metrics.yaml
```

Saving a changed definition stops the running container; the next visit starts the new
one. Open the dashboard again, then close the tab (Grafana keeps a WebSocket open, and an
open WebSocket counts as use). Within about 75 seconds:

```sh
docker ps --filter label=dashyard.dashboard=metrics
```

shows nothing, and the admin page says `stopped`. Open the address again and it wakes.

## 5. A dashboard that reads your data

The repository has an ordinary Streamlit app in `examples/sales` that charts Parquet files
from S3. Build its image and put some example data in the emulator's S3:

```sh
task seed-example
```

```
wrote 5000 rows to s3://dashyard-demo/sales/sales.parquet
```

Its `dashboard.yaml` (`examples/sales/dashboard.yaml`) has two things `metrics.yaml` did
not:

```yaml
name: sales
image: dashyard-example-sales:latest
port: 8501
data:
  - s3://dashyard-demo/sales/     # the only S3 location it may read
access:
  groups: [analysts]
env:
  DATA_URI: s3://dashyard-demo/sales/   # where app.py looks; its own setting
  REGION_FILTER: EMEA
```

`data` lists the S3 locations the container may read. dashyard gives it AWS credentials
for those and nothing else, in the way the AWS SDKs already look for them, so the app's
`boto3.client("s3")` needs no configuration. (Locally the emulator stands in for S3 and
has no IAM, so the limit is only enforced once you deploy to AWS.)

```sh
uv run dashyard deploy examples/sales/dashboard.yaml
```

Open <http://sales.localhost:8000/>. It shows EMEA orders, and "Signed in as
dev@localhost": dashyard tells the container who is looking in a signed header, which
this app chooses to read. See [sign-in](sign-in.md#telling-the-container-who-is-looking).

Both dashboards are running now, each on its own address, and they cannot reach each
other through your browser: each has its own cookie, and dashyard refuses requests that
one dashboard's pages make to another.

## 6. Shut someone out

Change who may view `sales`. In `examples/sales/dashboard.yaml`:

```yaml
access:
  groups: [finance]
```

```sh
uv run dashyard deploy examples/sales/dashboard.yaml
```

Reload <http://sales.localhost:8000/>. You are refused: `dev@localhost` is not in
`finance`, and the session you already had stopped counting the moment the groups
changed. Put `analysts` back and deploy again to get back in.

## 7. Get it wrong on purpose

Set `port: 0` and `name: admin` in a copy of the file and deploy it:

```
not deployed (422), using the local dev sign-in:
  name: 'admin' is reserved by dashyard; choose another name
  port: Input should be greater than or equal to 1
```

Every problem is reported at once, and nothing is saved.

## 8. Clean up

```sh
task down
```

stops the dashboards and the emulator. The emulator keeps everything in memory, so this
also forgets the dashboards you registered.

## Where next

- [The dashboard contract](dashboard-contract.md): every field and rule.
- [Sign-in](sign-in.md): using your own OpenID Connect provider.
- [Deploying to AWS](deploy-aws.md), and deploying dashboards from GitHub Actions.
