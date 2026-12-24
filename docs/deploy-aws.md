# Deploying to AWS

One CDK stack, in your own account: `infra/stack.py`.

## Status

**This stack has not yet been deployed to a real AWS account.** It was built in an
environment with no AWS credentials. What has been checked: `cdk synth` succeeds, the
template is asserted on in `tests/test_aws.py` (ingress, IAM, the boundary), and the
Fargate runner is tested against stand-ins for ECS and IAM. What has not: everything
only a real account can show. Expect to find things; `task verify-aws` (below) is there
to find them quickly. Please report what breaks.

## What you need first

1. **A domain for apps**, such as `dash.example.com`. Every dashboard is served at
   `<name>.dash.example.com`.
2. **A wildcard certificate** for `*.dash.example.com` in ACM, in the region you deploy
   to. Its ARN is a required setting.
3. **An OpenID Connect provider** with a client registered for dashyard, whose redirect
   URI is `https://login.dash.example.com/auth/callback`. See [sign-in](sign-in.md).
4. **The names of the S3 buckets** dashboards may read. Nothing outside this list can be
   given to a dashboard, by anyone.
5. Docker, Node (for the CDK CLI) and AWS credentials. `mise install` gets the tools.

The stack refuses to synthesize without the first four, and says which are missing.

## Deploy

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
| VPC | Two public subnets. No NAT gateway. |
| ECS cluster | Fargate. |
| dashyard | One Fargate task behind an Application Load Balancer: HTTPS with your certificate, HTTP redirected, idle timeout 10 minutes so quiet WebSockets survive. |
| Task template | Copied for each dashboard, with its image, port, size and role. Includes a sidecar that stops a task after 12 hours as a backstop (not for `always_on`). |
| Security groups | Dashboard tasks accept connections from dashyard's tasks only. No address range is allowed in. |
| Permissions boundary | The most any dashboard's role can be allowed: read-only S3, in the buckets you named, never dashyard's bucket. |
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

**2. Let the repository push to ECR.** This part is AWS's, not dashyard's: an IAM role
that trusts GitHub's OIDC provider for your repository and may push to the stack's ECR
repository. The stack does not create it (an account can have only one GitHub OIDC
provider, and you may already have it). AWS documents the set-up under "Use IAM roles to
connect GitHub Actions to actions in AWS".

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

## Cost and clean-up

Idle, the stack is one small Fargate task and one load balancer. Dashboards cost Fargate
time only while running.

`task destroy` removes the stack. The state bucket and ECR repository are kept; delete
them by hand. Remove dashboards first (their roles under `/dashyard/` are created by
dashyard, not by the stack, and are deleted when a dashboard is removed).
