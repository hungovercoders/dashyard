"""CDK entry point. Context is passed as -c name=value; see docs/deploy-aws.md.

Required: domain, certificate_arn, oidc_issuer, oidc_client_id, data_buckets.
Optional: image_registries, require_digests, oidc_groups_claim, admin_groups,
github_repositories, github_oidc_provider_arn, private_dashboards.
In place of oidc_issuer and oidc_client_id: cognito=true (and cognito_domain_prefix).
dashyard_instances=2 runs two dashyard tasks. secrets_prefix=dashyard/ lets dashboards be
given Secrets Manager secrets named dashyard/<dashboard>/...
"""

import sys

import aws_cdk as cdk
from stack import DashyardStack, StackConfigError

app = cdk.App()
context = app.node.try_get_context
try:
    DashyardStack(
        app,
        "dashyard",
        domain=context("domain"),
        certificate_arn=context("certificate_arn"),
        oidc_issuer=context("oidc_issuer"),
        oidc_client_id=context("oidc_client_id"),
        data_buckets=context("data_buckets"),
        image_registries=context("image_registries"),
        require_digests=context("require_digests"),
        oidc_groups_claim=context("oidc_groups_claim"),
        admin_groups=context("admin_groups"),
        github_repositories=context("github_repositories"),
        github_oidc_provider_arn=context("github_oidc_provider_arn"),
        private_dashboards=context("private_dashboards"),
        cognito=context("cognito"),
        cognito_domain_prefix=context("cognito_domain_prefix"),
        dashyard_instances=context("dashyard_instances"),
        secrets_prefix=context("secrets_prefix"),
        image=context("image"),
    )
except StackConfigError as e:
    sys.exit(f"\ndashyard cannot be deployed yet:\n{e}\n")
app.synth()
