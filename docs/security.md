# Security: what dashyard can do in your account

For whoever decides whether dashyard may be deployed. It says what the stack creates, what
each part is allowed, and what has and has not been verified. Each claim names the test
that backs it, as `file::test`; a test in this repository checks that those tests exist
and that the roles listed here are exactly the ones the stack creates.

Nothing here has been verified in a real AWS account yet. "Emulator" below means the
[AWS Emulator](deploy-aws.md#status), which the whole stack is deployed into on every
test run; "template" means an assertion on the CloudFormation template.

## The short version

- dashyard runs **other people's containers** in your account, in front of **your data**.
  Its job is to make sure a container reads only the S3 locations its definition names,
  and that only signed-in people in the right groups reach it.
- The strongest control is in IAM, not in dashyard's code: a **permissions boundary**
  that no dashboard's role can exceed, whatever dashyard itself is told to do.
- By default containers **can reach the internet**. If that is not acceptable, deploy
  with `private_dashboards=true`.
- An **administrator** is fully trusted within those limits, and so is the image they
  choose to run.

## IAM roles the stack creates

| Role | Used by | Allowed |
| --- | --- | --- |
| `DashyardTaskDefTaskRole` | dashyard itself | Read and write its own state bucket. Run, describe and stop tasks in its own cluster; register task definitions. Create, tag and delete IAM roles **only under `/dashyard/` and only with the boundary attached**. Pass those roles, and the dashboard execution role, to ECS only. Read the dashboards' log group. With `secrets_prefix`: look up (not read) secrets under the prefix. |
| `DashyardTaskDefExecutionRole` | ECS, to start dashyard | Pull dashyard's image, write its logs. |
| `DashboardExecutionRole` | ECS, to start a dashboard | Pull images from the stack's repository, write the dashboards' logs. With `secrets_prefix`: read secrets under the prefix. With `private_dashboards`: have this account's registry fetch and keep the timeout sidecar's public image. |
| `TemplateTaskRole` | nothing | A placeholder with no permissions; each dashboard runs with its own role instead. |
| `GitHubPushRole` | GitHub Actions, only with `github_repositories` | Push images to the stack's repository. Assumable only by the named repositories. |

Plus, made by dashyard at run time, **one role per dashboard**, `/dashyard/dashyard-<name>`:
read-only access to exactly the S3 locations in that dashboard's `data`, under the boundary.

dashyard's own role has no access to dashboard data
(`tests/test_aws.py::test_dashyard_can_only_create_bounded_roles_and_reads_no_data`).

## The permissions boundary

A managed policy the stack creates. Every dashboard role must carry it, and IAM refuses
dashyard's request to create or change a role without it.

- It allows `s3:GetObject`, `s3:ListBucket` and `s3:GetBucketLocation` on the buckets
  named in `data_buckets`, and denies everything on dashyard's own state bucket.
- So a dashboard's role can never write, never reach another service, and never read a
  bucket you did not name at deploy time, even if dashyard were compromised or a
  definition were crafted to ask for more.

Backed by: `tests/test_aws.py::test_the_boundary_caps_dashboards_at_read_only_s3_in_the_allowed_buckets`
(template), and IAM's own evaluation in the emulator,
`tests/test_emulator_stack.py::test_iam_itself_says_the_role_reads_its_data_and_nothing_else`.

## What a dashboard's container can and cannot reach

| | |
| --- | --- |
| Its declared S3 locations, read-only | Yes |
| Other buckets, other prefixes, any write | No (IAM) |
| dashyard's state bucket (sessions' signing secret, definitions, audit log) | No (IAM, explicit deny) |
| Its own secrets, as environment variables | Yes, if the deployment has a `secrets_prefix` |
| Other dashboards' secrets; Secrets Manager's API | No |
| The viewer's dashyard session or any `Authorization` header | No: stripped before the request is forwarded |
| Who the viewer is | Yes: a signed header it can verify |
| Other dashboards' containers | Not by address: tasks accept connections from dashyard only |
| The internet | **Yes by default.** No with `private_dashboards=true` |

Backed by: `tests/test_security.py::test_the_container_never_receives_the_session_or_an_authorization_header`,
`tests/test_security.py::test_cookies_set_for_a_parent_domain_are_stripped`,
`tests/test_aws.py::test_dashboard_tasks_accept_connections_from_dashyard_only`,
`tests/test_emulator_stack.py::test_a_dashboards_secrets_reach_ecs_by_name_and_only_ecs_may_read_them`.

## Network

- **Default.** dashyard and dashboards run in public subnets with public addresses and no
  NAT gateway. Inbound, a dashboard accepts connections from dashyard's security group
  only. Outbound is open: a container can send what it reads anywhere.
- **`private_dashboards=true`.** Dashboards run in subnets with no route to the internet.
  They reach ECR, CloudWatch Logs, S3 (and Secrets Manager if enabled) through VPC
  endpoints, and the S3 endpoint allows only the named buckets, so data cannot be copied
  to a bucket elsewhere. Images must come from this account's repository.
  `tests/test_aws.py::test_private_dashboards_run_in_subnets_with_no_route_out`,
  `tests/test_aws.py::test_private_dashboards_reach_only_ecr_logs_and_the_allowed_buckets`.
- The load balancer is the only thing that accepts connections from the internet, on 443.

## Who can do what

| Who | Can |
| --- | --- |
| Anyone on the internet | Reach the sign-in redirect and `/healthz`. Nothing reaches a container, and no container starts, without a session. |
| A signed-in viewer | Open the dashboards whose `access.groups` include one of their groups. |
| An administrator (a group you name) | Register, change, start, stop and remove dashboards; read container logs and the audit log; sign people out; manage the deployers list. |
| A repository on the deployers list | Replace the definition of the dashboards it is listed for, and nothing else. |

What an administrator can do deserves saying plainly: **run any image from an allowed
registry, give it read access to any allowed bucket, and give it that dashboard name's
secrets.** The allowlists (`data_buckets`, `image_registries`, `require_digests`,
`secrets_prefix`) are set at deploy time and cannot be changed from inside dashyard:
`tests/test_hardening.py::test_nobody_can_register_outside_the_allowlists`.

Backed by: `tests/test_security.py::test_an_unauthenticated_request_never_reaches_a_container`,
`tests/test_security.py::test_an_unauthenticated_visit_does_not_start_a_container`,
`tests/test_security.py::test_a_person_outside_the_groups_is_refused`,
`tests/test_security.py::test_the_admin_ui_and_api_need_an_administrator`,
`tests/test_security.py::test_a_session_for_one_dashboard_is_useless_on_another`,
`tests/test_security.py::test_a_dashboard_cannot_drive_the_admin_ui_or_api`,
`tests/test_deploy.py::test_a_repository_can_only_deploy_the_dashboards_it_is_listed_for`,
`tests/test_deploy.py::test_deploying_is_all_a_workflow_can_do`.

## If dashyard itself were compromised

Worth knowing, because dashyard is the part exposed to the internet. With its role an
attacker could:

- read and change everything in the state bucket: definitions, the audit log, and the
  secret that signs sessions (so, sign in as anyone);
- run any image it can pull, with any bounded role, so **read any S3 location in
  `data_buckets`**, and with `secrets_prefix`, have ECS hand any secret under the prefix
  to a container of its choosing.

It could not: write to or read buckets outside `data_buckets`, create a role without the
boundary, reach other services, or read secrets outside the prefix. That is the reason to
keep `data_buckets` and `secrets_prefix` narrow.

## What is recorded

- **Audit log**, in the state bucket, kept a year: sign-ins to a dashboard (once per
  session), refusals, registrations, changes, removals, deploys with the repository and
  commit, container starts and stops with the reason, sessions ended.
  `tests/test_audit.py::test_registering_changing_and_removing_are_recorded_with_who_did_it`,
  `tests/test_aws.py::test_the_audit_log_is_kept_a_year`.
- **Container output**, in CloudWatch Logs, kept a month. It can contain data;
  administrators only.
- Earlier versions of every state object are kept 30 days.
- Not recorded: individual requests to a dashboard, or what a viewer looked at inside it.

## What dashyard does not do

- No web application firewall and no rate limiting in front of the load balancer.
- No scanning of dashboard images. `require_digests` (on by default) pins what runs; it
  does not judge it.
- No outbound restrictions unless you deploy `private_dashboards=true`.
- Sessions end at most one hour after the provider last vouched for the person, not at
  the instant they are removed from a group. An administrator can end someone's sessions
  at once. `tests/test_security.py::test_no_session_outlives_the_providers_word_by_more_than_the_session_length`.
- Secrets encrypted with a KMS key of your own need that key to allow the dashboard
  execution role; the stack does not arrange it.
- No encryption beyond S3's own for the state bucket, and TLS ends at the load balancer:
  traffic from dashyard to a container inside the VPC is plain HTTP.

## What has been verified, and how

| | |
| --- | --- |
| Sign-in, sessions, isolation between dashboards, cross-origin refusal | Tests, and by hand in a real browser, locally |
| The template: roles, boundary, security groups, endpoints | Assertions on the synthesized template |
| The stack deploys; IAM's evaluation of the roles; ECS task definitions; Cognito tokens | AWS Emulator |
| A container running on Fargate with its role's credentials | **Not verified** |
| Real network behaviour: security groups, endpoints, the private layout | **Not verified** |
| Anything at all in a real AWS account | **Not verified** |

## Reporting a vulnerability

See [SECURITY.md](../SECURITY.md).
