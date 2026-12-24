"""The whole of dashyard in one stack.

v0 tradeoff: everything runs in public subnets with public IPs, so there is no NAT gateway
and no VPC endpoints to pay for. Nothing can connect in to a dashboard task except
dashyard itself, but egress is open. Private subnets and egress controls are the next step.
"""

import re
from pathlib import Path

from aws_cdk import ArnFormat, CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cognito as cognito_
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_ecs_patterns as ecs_patterns
from aws_cdk import aws_elasticloadbalancingv2 as elbv2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from constructs import Construct

ROOT = str(Path(__file__).parent.parent)
BUSYBOX_PATH = "docker/library/busybox:stable"  # under public.ecr.aws
CACHE_PREFIX = "ecr-public"  # where this account's registry keeps copies of public images
ROLE_PATH = "/dashyard/"  # must match FargateRunner.ROLE_PATH


class StackConfigError(ValueError):
    pass


class DashyardStack(Stack):
    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        domain: str | None,
        certificate_arn: str | None,
        oidc_issuer: str | None,
        oidc_client_id: str | None,
        data_buckets: str | None,
        image_registries: str | None = None,
        require_digests: str | None = None,
        oidc_groups_claim: str | None = None,
        admin_groups: str | None = None,
        github_repositories: str | None = None,
        github_oidc_provider_arn: str | None = None,
        private_dashboards: str | None = None,
        cognito: str | None = None,
        cognito_domain_prefix: str | None = None,
        dashyard_instances: str | None = None,
        secrets_prefix: str | None = None,
        image: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, id, **kwargs)
        missing = []
        if not domain:
            missing.append(
                "  -c domain=dash.example.com\n"
                "       the apps domain: dashboards are served at <name>.dash.example.com"
            )
        if not certificate_arn:
            missing.append(
                "  -c certificate_arn=arn:aws:acm:...\n"
                "       an ACM certificate for *.<domain>, in this region. Every dashboard "
                "gets its own host, so it must be a wildcard"
            )
        if cognito not in (None, "true", "false"):
            raise StackConfigError("cognito: say true or false (the default is false)")
        own_pool = cognito == "true"
        if own_pool and (oidc_issuer or oidc_client_id or oidc_groups_claim):
            raise StackConfigError(
                "cognito=true and oidc_issuer / oidc_client_id / oidc_groups_claim cannot be "
                "combined: either dashyard gets a Cognito user pool of its own, or it uses "
                "your provider"
            )
        if cognito_domain_prefix and not own_pool:
            raise StackConfigError("cognito_domain_prefix needs cognito=true")
        if cognito_domain_prefix and not re.fullmatch(
            r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", cognito_domain_prefix
        ):
            raise StackConfigError(
                "cognito_domain_prefix: lowercase letters, digits and hyphens, at most 63"
            )
        if not own_pool and not oidc_issuer:
            missing.append(
                "  -c oidc_issuer=https://...\n"
                "       your OpenID Connect provider. There is no sign-in without one.\n"
                "       Or -c cognito=true, and the stack makes a Cognito user pool for dashyard"
            )
        if not own_pool and not oidc_client_id:
            missing.append(
                "  -c oidc_client_id=...\n"
                "       the client registered with that provider for dashyard"
            )
        buckets = [b.strip() for b in (data_buckets or "").split(",") if b.strip()]
        if not buckets:
            missing.append(
                "  -c data_buckets=bucket-a,bucket-b\n"
                "       the only S3 buckets dashboards may be given read access to. Say * to "
                "allow any bucket this account can read"
            )
        if missing:
            raise StackConfigError("\n".join(["these are required:", *missing]))
        if require_digests not in (None, "true", "false"):
            raise StackConfigError("require_digests: say true or false (the default is true)")
        if dashyard_instances is not None and dashyard_instances not in ("1", "2", "3", "4"):
            raise StackConfigError("dashyard_instances: a number from 1 to 4 (the default is 1)")
        if secrets_prefix is not None and not re.fullmatch(r"[A-Za-z0-9_+=.@-]+/", secrets_prefix):
            raise StackConfigError(
                "secrets_prefix: a name ending in a slash, like dashyard/. Dashboards may "
                "then be given the Secrets Manager secrets named <prefix><dashboard>/..."
            )
        if private_dashboards not in (None, "true", "false"):
            raise StackConfigError("private_dashboards: say true or false (the default is false)")
        private = private_dashboards == "true"
        registries = [r.strip() for r in (image_registries or "").split(",") if r.strip()]
        if private and registries:
            raise StackConfigError(
                "private_dashboards=true and image_registries cannot be combined: dashboards "
                "without a route to the internet can only pull from this stack's ECR repository"
            )
        pushers = [r.strip() for r in (github_repositories or "").split(",") if r.strip()]
        for repository in pushers:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
                raise StackConfigError(
                    f"github_repositories: '{repository}' is not owner/name (no wildcards)"
                )
        if github_oidc_provider_arn and not pushers:
            raise StackConfigError("github_oidc_provider_arn needs github_repositories")
        any_bucket = "*" in buckets
        for bucket in buckets:
            if bucket != "*" and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
                raise StackConfigError(f"data_buckets: '{bucket}' is not a bucket name")

        vpc = ec2.Vpc(
            self,
            "Vpc",
            max_azs=2,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(name="public", subnet_type=ec2.SubnetType.PUBLIC),
                # With private_dashboards: subnets with no route to the internet at all.
                *(
                    [
                        ec2.SubnetConfiguration(
                            name="dashboards", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED
                        )
                    ]
                    if private
                    else []
                ),
            ],
        )
        # dashyard's own state: dashboard definitions, instance records, its signing secret.
        state = s3.Bucket(
            self,
            "State",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
            # Earlier versions of every object are kept 30 days: enough to put the state
            # back as it was before an upgrade that went wrong.
            versioned=True,
            lifecycle_rules=[
                # The audit log (who viewed, registered, changed or deployed what): a year.
                s3.LifecycleRule(prefix="audit/", expiration=Duration.days(365)),
                s3.LifecycleRule(noncurrent_version_expiration=Duration.days(30)),
            ],
        )
        repo = ecr.Repository(self, "Dashboards", removal_policy=RemovalPolicy.RETAIN)
        cluster = ecs.Cluster(self, "Cluster", vpc=vpc)

        # --- the task template ---------------------------------------------------------
        # dashyard copies this for each dashboard, swapping in the image, port, size and
        # the dashboard's own task role. What is fixed lives here, in IaC.
        dashboard_logs = logs.LogGroup(
            self,
            "DashboardLogs",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        execution_role = iam.Role(
            self,
            "DashboardExecutionRole",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
        )
        repo.grant_pull(execution_role)
        # Optional: secrets for dashboards. ECS itself (with this role) reads a secret and
        # puts it in the container's environment; dashyard may only look one up by name.
        dashboard_secrets = (
            self.format_arn(
                service="secretsmanager",
                resource="secret",
                resource_name=f"{secrets_prefix}*",
                arn_format=ArnFormat.COLON_RESOURCE_NAME,
            )
            if secrets_prefix
            else None
        )
        if dashboard_secrets:
            execution_role.add_to_principal_policy(
                iam.PolicyStatement(
                    actions=["secretsmanager:GetSecretValue"], resources=[dashboard_secrets]
                )
            )
        template = ecs.FargateTaskDefinition(
            self,
            "DashboardTemplate",
            cpu=256,
            memory_limit_mib=512,
            execution_role=execution_role,
            # A placeholder with no permissions; each dashboard runs with its own role.
            task_role=iam.Role(
                self,
                "TemplateTaskRole",
                assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            ),
        )
        template.add_container(
            "dashboard",
            # A placeholder: dashyard puts the dashboard's own image here at each start.
            image=ecs.ContainerImage.from_registry(f"public.ecr.aws/{BUSYBOX_PATH}"),
            essential=True,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="dashboard", log_group=dashboard_logs),
        )
        # A backstop that does not depend on dashyard being alive: an essential sidecar that
        # exits after TIMEOUT_SECONDS, which makes ECS stop the whole task.
        template.add_container(
            "timeout",
            # In private subnets a public registry is out of reach: there the image comes
            # through this account's own registry, which fetches and keeps a copy (below).
            image=ecs.ContainerImage.from_registry(
                f"{self.account}.dkr.ecr.{self.region}.{self.url_suffix}/{CACHE_PREFIX}/{BUSYBOX_PATH}"
                if private
                else f"public.ecr.aws/{BUSYBOX_PATH}"
            ),
            essential=True,
            readonly_root_filesystem=True,
            memory_reservation_mib=16,
            environment={"TIMEOUT_SECONDS": "43200"},
            # The trap lets it stop at once when ECS ends the task; without it, PID 1 ignores
            # SIGTERM and every stop would linger for the 30s stop timeout.
            command=[
                "sh",
                "-c",
                'trap "exit 0" TERM; sleep "$TIMEOUT_SECONDS" & wait $!; exit 124',
            ],
        )
        # No public ingress: the only inbound rule is added below, from dashyard's own group.
        dashboard_security_group = ec2.SecurityGroup(
            self,
            "DashboardSecurityGroup",
            vpc=vpc,
            description="dashyard dashboards: inbound from dashyard only",
            allow_all_outbound=True,
        )

        if private:
            # A pull-through cache: ECR itself fetches the sidecar's public image the first
            # time a task asks for it, so the task needs no route to the internet.
            ecr.CfnPullThroughCacheRule(
                self,
                "PublicImageCache",
                ecr_repository_prefix=CACHE_PREFIX,
                upstream_registry_url="public.ecr.aws",
            )
            execution_role.add_to_principal_policy(
                iam.PolicyStatement(
                    actions=[
                        "ecr:CreateRepository",
                        "ecr:BatchImportUpstreamImage",
                        "ecr:BatchCheckLayerAvailability",
                        "ecr:GetDownloadUrlForLayer",
                        "ecr:BatchGetImage",
                    ],
                    resources=[
                        self.format_arn(
                            service="ecr", resource="repository", resource_name=f"{CACHE_PREFIX}/*"
                        )
                    ],
                )
            )

        # --- private dashboards: no way out except to AWS services they need --------------
        # The subnets have no internet gateway and no NAT. What a task needs is reached
        # through VPC endpoints: its image (ECR), its logs (CloudWatch Logs) and S3.
        dashboard_subnets = vpc.public_subnets
        if private:
            isolated = ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED)
            dashboard_subnets = vpc.isolated_subnets
            for name, service in (
                ("EcrApi", ec2.InterfaceVpcEndpointAwsService.ECR),
                ("EcrDocker", ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER),
                ("Logs", ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS),
                *(
                    [("Secrets", ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER)]
                    if secrets_prefix
                    else []
                ),
            ):
                vpc.add_interface_endpoint(name, service=service, subnets=isolated)
            s3_endpoint = vpc.add_gateway_endpoint(
                "S3", service=ec2.GatewayVpcEndpointAwsService.S3, subnets=[isolated]
            )
            if not any_bucket:
                # S3 is one service for every account, so an open endpoint would let a
                # container send data to a bucket of its author's with keys it brought
                # along. Only the allowed data buckets can be reached, and only to read;
                # plus the bucket ECR keeps image layers in.
                s3_endpoint.add_to_policy(
                    iam.PolicyStatement(
                        principals=[iam.AnyPrincipal()],
                        actions=["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
                        resources=[
                            f"arn:aws:s3:::{b}{suffix}" for suffix in ("", "/*") for b in buckets
                        ],
                    )
                )
                s3_endpoint.add_to_policy(
                    iam.PolicyStatement(
                        principals=[iam.AnyPrincipal()],
                        actions=["s3:GetObject"],
                        resources=[f"arn:aws:s3:::prod-{self.region}-starport-layer-bucket/*"],
                    )
                )

        # --- what a dashboard's role can ever be allowed ---------------------------------
        # dashyard creates one role per dashboard, with a policy for its data locations.
        # This boundary caps every one of them, whatever policy it is given: read-only S3,
        # only in the buckets named at deploy time, and never dashyard's own bucket. So the
        # bucket allowlist holds in IAM itself, not only in dashyard's validation.
        readable = (
            ["*"]
            if any_bucket
            else [f"arn:aws:s3:::{b}{suffix}" for suffix in ("", "/*") for b in buckets]
        )
        boundary = iam.ManagedPolicy(
            self,
            "DashboardBoundary",
            description="The most a dashyard dashboard's role may be allowed: read-only S3",
            statements=[
                iam.PolicyStatement(
                    actions=["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
                    resources=readable,
                ),
                iam.PolicyStatement(
                    effect=iam.Effect.DENY,
                    actions=["s3:*"],
                    resources=[state.bucket_arn, state.arn_for_objects("*")],
                ),
            ],
        )

        # --- optional: a Cognito user pool of dashyard's own --------------------------------
        # For a team with no sign-in provider to point dashyard at. dashyard itself does not
        # know it is Cognito: it is an OpenID Connect provider like any other, whose ID
        # tokens list a person's groups under "cognito:groups".
        sign_in = {
            "DASHYARD_OIDC_ISSUER": oidc_issuer,
            "DASHYARD_OIDC_CLIENT_ID": oidc_client_id,
            "DASHYARD_OIDC_GROUPS_CLAIM": oidc_groups_claim or "groups",
        }
        admins = [g.strip() for g in (admin_groups or "admins").split(",") if g.strip()]
        if own_pool:
            pool = cognito_.UserPool(
                self,
                "Users",
                self_sign_up_enabled=False,  # people are added by an administrator
                sign_in_aliases=cognito_.SignInAliases(email=True),
                sign_in_case_sensitive=False,
                password_policy=cognito_.PasswordPolicy(min_length=12),
                account_recovery=cognito_.AccountRecovery.EMAIL_ONLY,
                removal_policy=RemovalPolicy.RETAIN,  # it holds people's accounts
            )
            client = pool.add_client(
                "Dashyard",
                generate_secret=False,  # a public client: the code flow with PKCE needs none
                # ADMIN_USER_PASSWORD_AUTH lets someone with AWS access to the pool get an
                # ID token for the API (task cognito-token). People sign in through the
                # hosted page; no flow here lets them send a password to anything else.
                auth_flows=cognito_.AuthFlow(admin_user_password=True),
                o_auth=cognito_.OAuthSettings(
                    flows=cognito_.OAuthFlows(authorization_code_grant=True),
                    scopes=[
                        cognito_.OAuthScope.OPENID,
                        cognito_.OAuthScope.EMAIL,
                        cognito_.OAuthScope.PROFILE,
                    ],
                    callback_urls=[f"https://login.{domain}/auth/callback"],
                    logout_urls=[f"https://login.{domain}/signed-out"],
                ),
                supported_identity_providers=[cognito_.UserPoolClientIdentityProvider.COGNITO],
                prevent_user_existence_errors=True,
                id_token_validity=Duration.hours(1),
            )
            # The hosted sign-in page lives on a Cognito domain, whose prefix must be unique
            # in the region: hence the account id unless one is given.
            sign_in_domain = pool.add_domain(
                "SignInDomain",
                cognito_domain=cognito_.CognitoDomainOptions(
                    domain_prefix=cognito_domain_prefix or f"dashyard-{self.account}"
                ),
            )
            # The first admin group, so there is somewhere to put the first administrator.
            # (Any others are made with `task cognito-user`, which creates a missing group.)
            cognito_.CfnUserPoolGroup(
                self,
                "AdminGroup",
                user_pool_id=pool.user_pool_id,
                group_name=admins[0],
                description="May use dashyard's admin UI and API",
            )
            sign_in = {
                "DASHYARD_OIDC_ISSUER": pool.user_pool_provider_url,
                "DASHYARD_OIDC_CLIENT_ID": client.user_pool_client_id,
                "DASHYARD_OIDC_GROUPS_CLAIM": "cognito:groups",
            }
            CfnOutput(self, "UserPoolId", value=pool.user_pool_id)
            CfnOutput(self, "UserPoolClientId", value=client.user_pool_client_id)
            CfnOutput(self, "SignInPage", value=sign_in_domain.base_url())

        # --- dashyard itself -----------------------------------------------------------
        certificate = acm.Certificate.from_certificate_arn(self, "Certificate", certificate_arn)
        service = ecs_patterns.ApplicationLoadBalancedFargateService(
            self,
            "Dashyard",
            cluster=cluster,
            cpu=512,
            memory_limit_mib=1024,
            # More than one keeps dashboards reachable when a dashyard task dies or is
            # being replaced. They share everything through the state bucket.
            desired_count=int(dashyard_instances or 1),
            min_healthy_percent=100,
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
            assign_public_ip=True,
            task_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PUBLIC),
            public_load_balancer=True,
            certificate=certificate,
            protocol=elbv2.ApplicationProtocol.HTTPS,
            redirect_http=True,
            # Dashboards hold WebSockets open; the default of 60 seconds would cut quiet ones.
            idle_timeout=Duration.seconds(600),
            task_image_options=ecs_patterns.ApplicationLoadBalancedTaskImageOptions(
                # A released image, named when the template is launched; or, from a
                # checkout (`task deploy`), built from this source.
                image=(
                    ecs.ContainerImage.from_registry(image)
                    if image
                    else ecs.ContainerImage.from_asset(
                        ROOT,
                        platform=ecr_assets.Platform.LINUX_AMD64,
                        exclude=["cdk.out", ".venv", ".git", "node_modules", ".emulator", "docs"],
                    )
                ),
                container_port=8000,
                environment={
                    "DASHYARD_MODE": "aws",
                    "DASHYARD_BUCKET": state.bucket_name,
                    "AWS_REGION": self.region,
                    "DASHYARD_ACCOUNT_ID": self.account,
                    "DASHYARD_DOMAIN": domain,
                    "DASHYARD_HTTPS": "true",
                    **sign_in,
                    "DASHYARD_ADMIN_GROUPS": ",".join(admins),
                    "DASHYARD_DATA_BUCKETS": "*" if any_bucket else ",".join(buckets),
                    # Empty: dashboards get no secrets.
                    "DASHYARD_SECRETS_PREFIX": secrets_prefix or "",
                    # Images are named by digest unless that was switched off at deploy time.
                    "DASHYARD_REQUIRE_DIGESTS": "false" if require_digests == "false" else "true",
                    # Images come from this stack's repository, plus whatever else was
                    # named at deploy time (nothing, unless you say so).
                    # (A * among them means any registry; dashyard reads it that way.)
                    "DASHYARD_IMAGE_REGISTRIES": f"{repo.repository_uri},{','.join(registries)}",
                    "DASHYARD_ECS_CLUSTER": cluster.cluster_name,
                    "DASHYARD_TASK_TEMPLATE": template.family,
                    "DASHYARD_SUBNETS": ",".join(s.subnet_id for s in dashboard_subnets),
                    # A public address is only for pulling images without a NAT gateway.
                    "DASHYARD_ASSIGN_PUBLIC_IP": "false" if private else "true",
                    "DASHYARD_DASHBOARD_SECURITY_GROUP": (
                        dashboard_security_group.security_group_id
                    ),
                    "DASHYARD_DASHBOARD_BOUNDARY_ARN": boundary.managed_policy_arn,
                    "DASHYARD_DASHBOARD_LOG_GROUP": dashboard_logs.log_group_name,
                },
            ),
        )
        service.target_group.configure_health_check(path="/healthz")
        # A dashboard listens on whatever port its image uses, so: any TCP port, but only
        # from dashyard's own security group.
        dashboard_security_group.connections.allow_from(
            service.service, ec2.Port.all_tcp(), "the dashyard proxy"
        )

        # dashyard's own role: its state bucket, running dashboard tasks, and managing the
        # dashboards' roles. It has no access to any dashboard's data.
        role = service.task_definition.task_role
        state.grant_read_write(role)
        # To show a dashboard's output on its admin page: read, and only this log group.
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["logs:GetLogEvents"],
                resources=[f"{dashboard_logs.log_group_arn}:*"],
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition"],
                resources=["*"],  # these actions do not support resource-level permissions
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["ecs:RunTask", "ecs:DescribeTasks", "ecs:StopTask"],
                resources=["*"],
                conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}},
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(  # tag-on-create only
                actions=["ecs:TagResource"],
                resources=["*"],
                conditions={
                    "StringEquals": {"ecs:CreateAction": ["RunTask", "RegisterTaskDefinition"]}
                },
            )
        )
        dashboard_roles = self.format_arn(
            service="iam", region="", resource="role", resource_name=f"{ROLE_PATH[1:]}*"
        )
        with_boundary = {"StringEquals": {"iam:PermissionsBoundary": boundary.managed_policy_arn}}
        role.add_to_principal_policy(
            iam.PolicyStatement(
                # Only under /dashyard/, and only with the boundary attached: dashyard cannot
                # make a role that is allowed more than read-only S3, nor widen one later.
                actions=["iam:CreateRole", "iam:PutRolePolicy"],
                resources=[dashboard_roles],
                conditions=with_boundary,
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["iam:GetRole", "iam:TagRole", "iam:DeleteRolePolicy", "iam:DeleteRole"],
                resources=[dashboard_roles],
            )
        )
        role.add_to_principal_policy(
            iam.PolicyStatement(
                actions=["iam:PassRole"],
                resources=[dashboard_roles, execution_role.role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}},
            )
        )

        if dashboard_secrets:
            role.add_to_principal_policy(
                iam.PolicyStatement(
                    # To say at registration that a named secret is not there, and to give
                    # ECS its full name. Not GetSecretValue: dashyard never reads one.
                    actions=["secretsmanager:DescribeSecret"],
                    resources=[dashboard_secrets],
                )
            )

        # --- optional: a role GitHub Actions can assume to push dashboard images ----------
        if pushers:
            issuer = "token.actions.githubusercontent.com"
            provider_arn, provider = github_oidc_provider_arn, None
            if not provider_arn:
                # An account can hold one provider per issuer: pass github_oidc_provider_arn
                # if it already has GitHub's, or this fails to create.
                provider = iam.CfnOIDCProvider(
                    self,
                    "GitHubOidc",
                    url=f"https://{issuer}",
                    client_id_list=["sts.amazonaws.com"],
                )
                # A provider's ARN follows from its address, so it is written out rather
                # than read back from the resource.
                provider_arn = self.format_arn(
                    service="iam", region="", resource="oidc-provider", resource_name=issuer
                )
            push_role = iam.Role(
                self,
                "GitHubPushRole",
                description="Assumed by GitHub Actions to push dashboard images for dashyard",
                assumed_by=iam.FederatedPrincipal(
                    provider_arn,
                    conditions={
                        "StringEquals": {f"{issuer}:aud": "sts.amazonaws.com"},
                        # These repositories exactly, any branch or tag of them.
                        "StringLike": {f"{issuer}:sub": [f"repo:{r}:*" for r in pushers]},
                    },
                    assume_role_action="sts:AssumeRoleWithWebIdentity",
                ),
            )
            if provider is not None:
                push_role.node.add_dependency(provider)  # the role's trust names it
            repo.grant_push(push_role)  # this repository, and no other
            CfnOutput(self, "GitHubPushRoleArn", value=push_role.role_arn)

        CfnOutput(self, "DashboardsPrivate", value="true" if private else "false")
        CfnOutput(self, "AdminUrl", value=f"https://admin.{domain}")
        CfnOutput(self, "SignInRedirectUri", value=f"https://login.{domain}/auth/callback")
        # Point *.<domain> at this (a CNAME, or an alias record in Route 53).
        CfnOutput(self, "LoadBalancerDnsName", value=service.load_balancer.load_balancer_dns_name)
        CfnOutput(self, "StateBucketName", value=state.bucket_name)
        CfnOutput(self, "EcrRepositoryUri", value=repo.repository_uri)
        CfnOutput(self, "DashboardLogGroup", value=dashboard_logs.log_group_name)
        CfnOutput(self, "DashboardBoundaryArn", value=boundary.managed_policy_arn)
        CfnOutput(
            self, "DashboardSecurityGroupId", value=dashboard_security_group.security_group_id
        )
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
