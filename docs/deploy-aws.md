# Deploying to AWS

One CDK stack, in your own account: `infra/stack.py`.

## Status

**This stack has not yet been deployed to a real AWS account.** It has been deployed,
whole, into the AWS Emulator, and `task test` does so on every run
(`tests/test_emulator_stack.py`). That is not the same thing, so here is exactly what it
covers.

Proven against the emulator:

- **The released template deploys**: the one template with every option a parameter is
  what the tests launch, with different parameters each time: your own provider, with
  `private_dashboards=true`, and with `cognito=true` plus a GitHub push role and secrets.
  Parameters the stack would refuse do not deploy.
  CloudFormation resolves every reference, and the settings dashyard's task receives are
  read back and checked.
- **dashyard runs in AWS mode against what was deployed**, with its real Fargate runner:
  registering a dashboard creates its IAM role under `/dashyard/` with the permissions
  boundary; starting it registers a task definition and runs a task with that role, in the
  dashboards' subnets, with no AWS keys in its environment; removing it removes the role.
- **IAM's own answer** about a dashboard's role: it may read and list its declared
  folder, and may not read elsewhere in that bucket, write, read another allowed bucket
  it did not declare, read dashyard's bucket, or do anything outside S3.
- **Cognito**, when the stack makes the pool: see [sign-in](sign-in.md#a-cognito-user-pool-of-dashyards-own).

Deploying there found two things that would have failed a first real deploy: a
security-group rule description with an apostrophe in it (EC2 refuses the character),
and that a certificate which has only been requested, not issued, is refused by the load
balancer's listener.

Not proven, because the emulator cannot do it:

- **A dashboard's container actually running in AWS.** The emulator's registry accepts
  no image pushes, so a task stops at the image pull. Everything after that is unproven
  on AWS: the container starting, dashyard reaching it on its private address, the
  credentials ECS hands it actually reading S3, its logs arriving in CloudWatch.
- **Whether IAM enforces what it says.** The emulator answers policy questions; it does
  not police API calls made with a role's credentials.
- **Anything about real networking**: DNS, the load balancer serving HTTPS on your
  domain, WebSockets through it, whether tasks in private subnets can pull images through
  the VPC endpoints.
- **Timings and limits**: cold start, IAM's delay before a new role is usable, quotas.
- **The timeout sidecar's image in the private layout.** There it comes through an ECR
  pull-through cache, so that nothing has to be built into your account's registry
  first. The emulator accepts the rule; whether a task in an isolated subnet really gets
  the image that way, with the permissions the stack gives, is untried.

One caveat about the emulator itself: it is installed from AWS's "latest" package, which
cannot be pinned to a version and changes often. CI runs daily on `main` and prints the
emulator's version, so that when a new emulator changes something under the tests it is
seen there rather than in an unrelated pull request.

`task verify-aws` (below) checks a real deployment. Please report what breaks.

## What you need first

1. **A domain for apps**, such as `dash.example.com`. Every dashboard is served at
   `<name>.dash.example.com`.
2. **A wildcard certificate** for `*.dash.example.com` in ACM, in the region you deploy
   to. Its ARN is a required setting.
3. **An OpenID Connect provider** with a client registered for dashyard, whose redirect
   URI is `https://login.dash.example.com/auth/callback`. See [sign-in](sign-in.md). If
   you have none, `-c cognito=true` makes a Cognito user pool for dashyard instead.
4. **The names of the S3 buckets** dashboards may read. Nothing outside this list can be
   given to a dashboard, by anyone.
5. Docker, Node (for the CDK CLI) and AWS credentials. `mise install` gets the tools.

The stack refuses to synthesize without the first four, and says which are missing.

## Deploy

There are two ways. They create the same thing: the template in the first is generated
from the stack in the second, and a test checks that for every combination of options
the two are identical.

### From the released template

Each [release](https://github.com/hungovercoders/dashyard/releases) has a
`dashyard.template.json`: one CloudFormation template with every option below as a
parameter. Launch it from the CloudFormation console (Create stack, upload the file) or:

```sh
aws cloudformation deploy --stack-name dashyard --template-file dashyard.template.json \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides Domain=dash.example.com \
    CertificateArn=arn:aws:acm:eu-west-1:123456789012:certificate/... \
    DataBuckets=sales-data,shared-data Cognito=true
```

Nothing is built and no CDK is needed: it runs the release's published image. The
parameters are the options listed below under other names (`-c data_buckets=` is
`DataBuckets`, and so on); the console describes each. Lists are separated by commas
with no spaces. A combination that makes no sense, such as Cognito together with a
provider of your own, is refused at launch with the reason.

### From a checkout

Builds dashyard's image from this source; for trying changes to dashyard itself.

```sh
task bootstrap          # once per account and region
task deploy -- \
  -c domain=dash.example.com \
  -c certificate_arn=arn:aws:acm:eu-west-1:123456789012:certificate/... \
  -c oidc_issuer=https://id.example.com \
  -c oidc_client_id=dashyard \
  -c data_buckets=sales-data,shared-data
```

Optional:

- `-c image_registries=public.ecr.aws/my-org/,grafana/`: more places images may come
  from. Without it, only the stack's own ECR repository. See
  [what a deployment allows](dashboard-contract.md#what-a-deployment-allows).
- `-c require_digests=false`: accept images named by tag. By default the stack only runs
  images named by digest (`...@sha256:...`), so what runs cannot change unless the
  definition does.
- `-c cognito=true`, in place of `oidc_issuer` and `oidc_client_id`: the stack makes a
  Cognito user pool for dashyard, with a group for the first of `admin_groups`. See
  [sign-in](sign-in.md#a-cognito-user-pool-of-dashyards-own).
- `-c secrets_prefix=dashyard/`: let dashboards be given secrets from AWS Secrets Manager
  named `dashyard/<dashboard name>/...`. Without it, none. ECS may then read secrets
  under that prefix for a dashboard's container, and dashyard may look them up by name
  but not read them. See [secrets](dashboard-contract.md#secrets).
- `-c dashyard_instances=2`: run two dashyard tasks behind the load balancer (up to 4),
  so that dashboards stay reachable when one dies or is being replaced. See
  [more than one dashyard](#more-than-one-dashyard).
- `-c private_dashboards=true`: run dashboard tasks in subnets with no route to the
  internet. See [private dashboards](#private-dashboards).
- `-c github_repositories=my-org/sales-dashboard,my-org/ops`: create a role those
  repositories' workflows can assume to push images. See
  [deploying from GitHub Actions](#deploying-dashboards-from-github-actions).
- `-c oidc_groups_claim=...` (default `groups`) and `-c admin_groups=a,b` (default
  `admins`).

`data_buckets=*` and `image_registries=*` lift a restriction; you have to ask for that by
name. Changing either list is a redeploy.

Then **point `*.dash.example.com` at the load balancer**: a wildcard CNAME (or a Route 53
alias) to the `LoadBalancerDnsName` output. The stack does not manage DNS.

`task outputs` prints the outputs. Open the `AdminUrl`.

## What gets created

| | |
| --- | --- |
| S3 bucket | dashyard's own state, and its audit log (kept one year). Retained if the stack is destroyed. |
| ECR repository | For dashboard images. Retained. |
| VPC | Two public subnets. No NAT gateway. With `private_dashboards`, two more subnets with no route out, and four VPC endpoints. |
| ECS cluster | Fargate. |
| dashyard | One Fargate task (more with `dashyard_instances`) behind an Application Load Balancer: HTTPS with your certificate, HTTP redirected, idle timeout 10 minutes so quiet WebSockets survive. |
| Task template | Copied for each dashboard, with its image, port, size and role. Includes a sidecar that stops a task after 12 hours as a backstop (not for `always_on`). |
| Security groups | Dashboard tasks accept connections from dashyard's tasks only. No address range is allowed in. |
| Permissions boundary | The most any dashboard's role can be allowed: read-only S3, in the buckets you named, never dashyard's bucket. |
| Cognito user pool | Only with `cognito=true`: the pool, a public app client, a hosted sign-in domain, and a group for each admin group. Retained if the stack is destroyed. |
| Log group | Dashboard containers' output, kept one month. dashyard may read it (and no other log group) to show a dashboard's output on its admin page. |

## How a dashboard gets its S3 access

When a dashboard is registered, dashyard creates an IAM role for it,
`/dashyard/dashyard-<name>`, with a policy for exactly its `data` locations:
`s3:GetObject` under each folder, and `s3:ListBucket` limited to those folders. The
dashboard's task runs with that role. ECS supplies and refreshes its credentials, so
there is no time limit on how long a container runs, and no keys are passed as
environment variables. Removing the dashboard removes the role.

This means **dashyard can create IAM roles**. What limits that:

- only roles under the path `/dashyard/`;
- only with the stack's permissions boundary attached, and it cannot remove or replace
  the boundary, attach managed policies, or change who may assume a role afterwards;
- the boundary allows `s3:GetObject`, `s3:ListBucket` and `s3:GetBucketLocation` and
  nothing else, only in the buckets named in `data_buckets`, and denies dashyard's own
  bucket.

So the worst a compromised dashyard could arrange is read access to the buckets you
listed at deploy time. Changing that list takes a deploy of the stack, which dashyard
cannot do. (With `data_buckets=*` the limit is read access to any S3 this account can
reach, including other accounts' buckets that trust it.)

The registry allowlist is different: IAM cannot say which public images a task may
pull, so it is enforced by dashyard's validation only. It stops an administrator or a
deploying repository from running an arbitrary image; it would not stop a compromised
dashyard.

dashyard's own role can read and write its state bucket, run and stop tasks in its
cluster, and manage those roles. It has no access to any dashboard's data.

Dashboard images must be in the stack's ECR repository (`EcrRepositoryUri`), or public
and under an entry of `image_registries`.

## More than one dashyard

By default there is one dashyard task. If it stops, every dashboard is unreachable until
ECS has replaced it. `-c dashyard_instances=2` runs two.

They share nothing but the state bucket, and every change to a dashboard's record there
is a conditional write: S3 refuses a write based on a stale read, and dashyard redoes it
on what is really there. What that guarantees, each with a test that runs two dashyards
against one bucket (`tests/test_concurrency.py`):

- two first visits arriving at different tasks start one container, not two: a task
  claims the dashboard in the record before launching anything, and the loser waits for
  the winner's container;
- a stop or a failure recorded by one task is not overwritten by the other;
- a dashboard being used through one task is not idle to the other;
- a container's stop is recorded, and its running time counted, once;
- if a task dies half-way through starting a dashboard, the claim is given up after five
  minutes and the dashboard can be started again.

What it does not give you: an open WebSocket belongs to the task that accepted it, so
when a task dies the dashboards open through it reconnect (browsers do this themselves).
A newly registered dashboard is known to the other task within 15 seconds. Signing
someone out everywhere reaches the other task within 30 seconds.

**Status:** tested with two dashyard processes on one bucket in the AWS Emulator. Not run
as two real tasks behind a load balancer.

## Private dashboards

By default dashboard tasks sit in public subnets with a public address and open egress:
nothing can connect in, but a container can send what it reads anywhere. With
`-c private_dashboards=true` they run in subnets that have no internet gateway and no
NAT gateway, and reach only what they need, through VPC endpoints:

| Endpoint | For |
| --- | --- |
| ECR (API and Docker) | pulling the dashboard's image |
| CloudWatch Logs | the container's output |
| S3 (gateway) | the dashboard's data, and the image layers ECR keeps there |

The S3 endpoint carries a policy: only the buckets in `data_buckets` can be reached, and
only to read. S3 is one service for every AWS account, so without that a container could
upload what it read to a bucket of its author's, using keys baked into the image. (With
`data_buckets=*` there is nothing to restrict it to, and that path stays open.)

What changes for you:

- **Images must be in the stack's ECR repository.** A public registry is out of reach, so
  this cannot be combined with `image_registries`.
- **Dashboards cannot call anything on the internet**: no external APIs, no package
  downloads at start-up, no telemetry.
- **Cost.** Three interface endpoints across two availability zones are billed by the
  hour whether or not any dashboard runs. Check current VPC endpoint pricing for your
  region; this fixed cost is why it is not the default.

dashyard's own task stays in the public subnets: it has to reach your sign-in provider
and GitHub's signing keys.

**Status:** asserted on in the synthesized template only. It has not run in a real
account; in particular, whether a task in these subnets starts at all (image pull and
log delivery through the endpoints) is unproven. `task verify-aws` checks that the task
has no public address and that its subnet has no route out.

## Check a real deployment

```sh
task push-example                       # the example image, into the stack's ECR; prints its digest
export DASHYARD_TOKEN=...               # an ID token of someone in the admin groups
task verify-aws -- --data s3://your-bucket/some/folder/
```

It registers a throwaway dashboard, starts it, and checks from the outside: that
dashboard tasks accept connections from one security group only; that IAM itself says
the dashboard's role can read its location and cannot read elsewhere, write, or touch
dashyard's bucket; that a bucket or image outside the allowlists, or an image named by tag, is refused; that the task runs with that role and no keys in its environment;
that nothing is served without signing in; and that removing the dashboard removes its
role. It prints each check and exits non-zero if any fails.

## Deploying dashboards from GitHub Actions

A repository can build, push and register its dashboard with no stored secrets. The
workflow proves which repository it is with GitHub's own OpenID Connect token, twice:
to AWS for the push, and to dashyard for the deploy.

**1. Allow the repository in dashyard.** In the admin UI, under Deployers (or
`PUT /api/deployers`):

```yaml
sales:
  - repository: my-org/sales-dashboard
    ref: refs/heads/main       # optional: only this branch
```

A workflow from that repository can then register or replace the dashboard `sales`, and
nothing else: it cannot list, stop or remove dashboards, or change this list. dashyard
only accepts a GitHub token issued for its own admin address.

**2. Let the repository push to ECR.** The workflow needs an IAM role that trusts
GitHub's OIDC provider for your repository and may push to the stack's ECR repository.
The stack creates one if you name the repositories:

```sh
task deploy -- ... -c github_repositories=my-org/sales-dashboard,my-org/ops
```

Its ARN is the `GitHubPushRoleArn` output; use it as `aws-role-arn` below. It trusts
exactly those repositories (any branch or tag; no wildcards for the owner or the name)
and can push to the stack's repository and nothing else. An account can hold only one
OIDC provider for GitHub: if yours already has it, pass its ARN as
`-c github_oidc_provider_arn=arn:aws:iam::...:oidc-provider/token.actions.githubusercontent.com`,
otherwise the stack creates it. This list says who may push images; dashyard's Deployers
list (step 1) says who may deploy them. A repository needs to be on both.

**3. The workflow:**

```yaml
name: Deploy dashboard
on:
  push:
    branches: [main]

permissions:
  id-token: write    # lets the job ask GitHub for its OIDC token
  contents: read

jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: hungovercoders/dashyard@main
        with:
          dashyard-url: https://admin.dash.example.com
          image-repository: 123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashyard-dashboards...
          aws-role-arn: arn:aws:iam::123456789012:role/github-sales-dashboard
          aws-region: eu-west-1
          dashboard: dashboard.yaml
```

The action builds the image from the repository, pushes it tagged with the commit, and
runs `dashyard deploy dashboard.yaml --image <repository>@sha256:<digest of that push>`.
The `image:` line in your `dashboard.yaml` is replaced, so it can stay a placeholder. Saving a changed definition
stops the running container, so the next visit gets the new image.

**Names can change hands, ids cannot.** The allowlist names repositories, but a name
can be taken over: a repository is renamed or deleted and someone else creates one with
the old name. GitHub's token also carries the repository's permanent id, so dashyard pins
the id of the first repository to deploy under each entry and refuses a different
repository that turns up with the same name. To accept a new repository under an old
name on purpose, remove the entry, save, and add it again. You can also state the id up
front, in which case nothing is left to the first deploy:

```yaml
sales:
  - repository: my-org/sales-dashboard
    repository_id: 123456789     # gh api repos/my-org/sales-dashboard --jq .id
```

From a laptop, the same command works with an ID token:

```sh
DASHYARD_TOKEN=... uv run dashyard deploy dashboard.yaml --url https://admin.dash.example.com \
  --image 123456789012.dkr.ecr.eu-west-1.amazonaws.com/dashboards@sha256:...
```

`docker push` prints the digest, and so does
`docker inspect --format '{{index .RepoDigests 0}}' <image>` after a push.

## Upgrading

Deploy the new release over the old one (`task deploy`, or update the stack). ECS starts
the new dashyard task, waits for it to be healthy, then stops the old one.

- **Registrations, pins, usage and the audit log are kept.** They are objects in the
  state bucket, which the stack retains.
- **People stay signed in.** The secret that signs sessions is in the bucket too.
- **Running dashboards keep running.** Their containers are not dashyard's task. Open
  WebSockets through the old task drop when it stops, and browsers reconnect.
- **The stored format is versioned.** At start dashyard checks a marker in the bucket
  (`system/format.json`). Older state is brought up to date first, one step at a time,
  safely if two tasks start together or one dies half-way. Releases that change the
  format say so in the changelog.
- **Rolling back.** To a release with the same format: just deploy it. To one from
  before a format change: that older dashyard refuses to start and says why, rather than
  misread newer records. Put the bucket back first; the stack keeps earlier versions of
  every object for 30 days.
- **While old and new run side by side** (a few minutes), the old one ignores fields it
  does not know in instance and usage records. A dashboard *definition* using a field
  only the new release understands cannot be read by the old task, so register such
  definitions once the deploy has finished.

**Status:** the format check, migrations and old-beside-new reading are tested against
the emulator. No upgrade has been done on a real deployment, and there has been no
format change yet, so no real migration has run.

## Cost and clean-up

Idle, the stack is one small Fargate task and one load balancer. Dashboards cost Fargate
time only while running.

`task destroy` removes the stack. The state bucket and ECR repository are kept; delete
them by hand. Remove dashboards first (their roles under `/dashyard/` are created by
dashyard, not by the stack, and are deleted when a dashboard is removed).
