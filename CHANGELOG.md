# Changelog

What changed in each release, newest first. Changes that alter behaviour for an existing
deployment are marked **Changed**; a release that changes the format of the state bucket
says so under **State format** (see [upgrading](docs/deploy-aws.md#upgrading)).

## 0.1.0

The first release. State format 1.

### What it does

- Hosts unmodified dashboard containers, each at its own address, in front of data in S3.
  A container runs only while someone is using it, unless `always_on` or inside a
  `keep_warm` window.
- Sign-in with any OpenID Connect provider, or a Cognito user pool the stack creates.
  Access per dashboard by group.
- Each dashboard runs with its own IAM role, read-only on exactly the S3 locations its
  `dashboard.yaml` names, under a permissions boundary set at deploy time.
- Deployment allowlists for data buckets and image registries; images by digest only,
  by default.
- Secrets from AWS Secrets Manager, by name.
- Deploying a dashboard from its own GitHub repository with no stored credentials.
- An audit log, usage per dashboard, container logs in the admin UI.
- Several dashyard tasks can share the same dashboards.
- Optional: dashboards with no route to the internet.
- Deployed from one CloudFormation template with every option a parameter, or with the
  CDK from a checkout.

### Not yet

Nothing in this release has run in a real AWS account. It is tested locally, on Docker,
and against the AWS Emulator. See [status](docs/deploy-aws.md#status).
