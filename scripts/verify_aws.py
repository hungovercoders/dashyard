"""Check a real dashyard deployment in AWS, end to end, and say plainly what broke.

It registers the example dashboard (push it first with `task push-example`), starts it, and
checks from the outside what the tests can only check against stand-ins:

  - the dashboard's task accepts connections from dashyard's security group and nothing else
  - its role can read its declared data location, and cannot read elsewhere, write, or
    touch dashyard's own bucket (asked of IAM itself, with the permissions boundary applied)
  - the task runs with that role and was given no AWS keys as environment variables
  - nothing is served without signing in

Needs AWS credentials that may read the stack, EC2, ECS and IAM, and DASHYARD_TOKEN: an ID
token from your sign-in provider for someone in the admin groups.

    task verify-aws -- --data s3://your-bucket/some/folder/
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

import boto3

NAME = "dashyard-verify"
results: list[tuple[bool, str]] = []


def check(ok: bool, what: str, detail: str = "") -> bool:
    results.append((bool(ok), what))
    print(
        f"  {'ok  ' if ok else 'FAIL'}  {what}"
        + (f"\n          {detail}" if detail and not ok else "")
    )
    return bool(ok)


def http(method: str, url: str, token: str | None = None, body: bytes | None = None):
    request = urllib.request.Request(url, data=body, method=method)  # noqa: S310
    if token:
        request.add_header("Authorization", f"Bearer {token}")

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True, help="an S3 folder of yours, s3://bucket/folder/")
    parser.add_argument("--stack", default="dashyard")
    parser.add_argument("--keep", action="store_true", help="leave the dashboard registered")
    args = parser.parse_args()
    token = os.environ.get("DASHYARD_TOKEN") or sys.exit("set DASHYARD_TOKEN (see the docstring)")
    bucket, _, prefix = args.data.removeprefix("s3://").partition("/")

    stack = boto3.client("cloudformation").describe_stacks(StackName=args.stack)["Stacks"][0]
    out = {o["OutputKey"]: o["OutputValue"] for o in stack["Outputs"]}
    admin = out["AdminUrl"]
    domain = admin.removeprefix("https://admin.")
    api = f"{admin}/api/dashboards"
    ec2, ecs, iam = boto3.client("ec2"), boto3.client("ecs"), boto3.client("iam")

    print("dashyard itself")
    status, body = http("GET", f"{admin}/healthz")
    if not check(status == 200, f"{admin}/healthz answers", f"got {status}: {body[:200]}"):
        sys.exit(f"\ncannot reach dashyard. Does *.{domain} point at {out['LoadBalancerDnsName']}?")
    check(http("GET", api)[0] == 401, "the API refuses a caller with no token")
    status, body = http("GET", api, token)
    if not check(status == 200, "the API accepts DASHYARD_TOKEN", f"got {status}: {body[:300]}"):
        sys.exit("\nis the token an ID token for the right client, of someone in the admin groups?")

    print("network")
    group = ec2.describe_security_groups(GroupIds=[out["DashboardSecurityGroupId"]])
    rules = group["SecurityGroups"][0]["IpPermissions"]
    open_ranges = [r for r in rules if r.get("IpRanges") or r.get("Ipv6Ranges")]
    sources = {p["GroupId"] for r in rules for p in r.get("UserIdGroupPairs", [])}
    check(
        not open_ranges,
        "dashboard tasks accept no connections from any address range",
        str(open_ranges),
    )
    check(
        len(sources) == 1, "they accept connections from exactly one security group", str(sources)
    )

    # The stack only runs images named by digest: find the digest of the pushed example.
    repository_name = out["EcrRepositoryUri"].split("/", 1)[1]
    try:
        pushed = boto3.client("ecr").describe_images(
            repositoryName=repository_name, imageIds=[{"imageTag": "sales"}]
        )["imageDetails"][0]
    except Exception as e:  # noqa: BLE001
        sys.exit(
            f"the example image is not in the stack's repository ({e}). Run `task push-example`."
        )
    example = f"{out['EcrRepositoryUri']}@{pushed['imageDigest']}"

    print("the allowlists")
    probe = {"name": NAME, "port": 80, "access": {"groups": ["dashyard-verify-nobody"]}}
    outside = {
        **probe,
        "image": example,
        "data": ["s3://dashyard-verify-not-an-allowed-bucket/"],
    }
    status, body = http("POST", api, token, json.dumps(outside).encode())
    check(
        status == 422,
        "a bucket outside data_buckets is refused",
        f"got {status} (201 means data_buckets is *): {body[:300]}",
    )
    foreign = {**probe, "image": f"dashyard-verify.example/not-allowed@sha256:{'0' * 64}"}
    status, body = http("POST", api, token, json.dumps(foreign).encode())
    check(
        status == 422,
        "an image outside image_registries is refused",
        f"got {status} (201 means image_registries is *): {body[:300]}",
    )
    by_tag = {**probe, "image": f"{out['EcrRepositoryUri']}:sales"}
    status, body = http("POST", api, token, json.dumps(by_tag).encode())
    check(
        status == 422,
        "an image named by tag instead of digest is refused",
        f"got {status} (201 means require_digests is false): {body[:300]}",
    )
    http("DELETE", f"{api}/{NAME}", token)
    boundary = iam.get_policy(PolicyArn=out["DashboardBoundaryArn"])["Policy"]
    version = iam.get_policy_version(
        PolicyArn=boundary["Arn"], VersionId=boundary["DefaultVersionId"]
    )
    allow = next(
        s for s in version["PolicyVersion"]["Document"]["Statement"] if s["Effect"] == "Allow"
    )
    check(
        allow["Resource"] != "*",
        "the permissions boundary names the allowed buckets",
        "it allows any bucket (data_buckets is *)",
    )

    print("registering and starting the example dashboard")
    definition = {
        "name": NAME,
        "image": example,
        "port": 8501,
        "data": [args.data],
        "access": {"groups": ["dashyard-verify-nobody"]},
        "env": {"DATA_URI": args.data},
    }
    status, body = http("POST", api, token, json.dumps(definition).encode())  # JSON is YAML
    if not check(status == 201, "registered", f"got {status}: {body[:500]}"):
        sys.exit(1)
    try:
        role = iam.get_role(RoleName=f"dashyard-{NAME}")["Role"]
        check(role["Path"] == "/dashyard/", "its role exists under /dashyard/")
        check(
            role.get("PermissionsBoundary", {}).get("PermissionsBoundaryArn")
            == out["DashboardBoundaryArn"],
            "the role carries the permissions boundary",
        )

        def allowed(action: str, resource: str, context: dict | None = None) -> bool:
            entries = [
                {"ContextKeyName": k, "ContextKeyValues": [v], "ContextKeyType": "string"}
                for k, v in (context or {}).items()
            ]
            result = iam.simulate_principal_policy(
                PolicySourceArn=role["Arn"], ActionNames=[action], ResourceArns=[resource],
                ContextEntries=entries,
            )  # fmt: skip
            return result["EvaluationResults"][0]["EvalDecision"] == "allowed"

        arn, state = f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{out['StateBucketName']}"
        print("what the dashboard's role may do (asked of IAM)")
        check(
            allowed("s3:GetObject", f"{arn}/{prefix}some/file.parquet"),
            "read inside its data location",
        )
        check(allowed("s3:ListBucket", arn, {"s3:prefix": prefix}), "list its data location")
        check(
            not allowed("s3:GetObject", f"{arn}/dashyard-verify-elsewhere/x"),
            "NOT read elsewhere in that bucket",
        )
        check(
            not allowed("s3:ListBucket", arn, {"s3:prefix": "dashyard-verify-elsewhere/"}),
            "NOT list elsewhere in that bucket",
        )
        check(not allowed("s3:PutObject", f"{arn}/{prefix}x"), "NOT write to its data location")
        check(not allowed("s3:DeleteObject", f"{arn}/{prefix}x"), "NOT delete from it")
        check(
            not allowed("s3:GetObject", f"{state}/system/secret"), "NOT read dashyard's own bucket"
        )
        check(
            not allowed("s3:GetObject", "arn:aws:s3:::some-other-bucket/x"),
            "NOT read another bucket",
        )
        check(
            not allowed("iam:CreateRole", "*") and not allowed("ecs:RunTask", "*"), "nothing but S3"
        )

        http("POST", f"{api}/{NAME}/start", token)
        print(
            "waiting for it to run (the first image pull takes a minute or two)", end="", flush=True
        )
        deadline, view = time.time() + 420, {}
        while time.time() < deadline:
            view = json.loads(http("GET", f"{api}/{NAME}", token)[1])
            if view.get("status") != "starting":
                break
            time.sleep(5)
            print(".", end="", flush=True)
        print()
        check(
            view.get("status") == "running",
            "the container started and answered HTTP",
            str(view.get("error")),
        )

        tasks = ecs.list_tasks(cluster=out["ClusterName"], family=f"dashyard-{NAME}")["taskArns"]
        if check(len(tasks) == 1, "exactly one task is running for it", str(tasks)):
            task = ecs.describe_tasks(cluster=out["ClusterName"], tasks=tasks)["tasks"][0]
            task_def = ecs.describe_task_definition(taskDefinition=task["taskDefinitionArn"])[
                "taskDefinition"
            ]
            check(
                task_def["taskRoleArn"] == role["Arn"],
                "the task runs with the dashboard's own role",
            )
            passed = [
                e["name"]
                for o in task["overrides"]["containerOverrides"]
                for e in o.get("environment", [])
            ] + [
                e["name"]
                for c in task_def["containerDefinitions"]
                for e in c.get("environment", [])
            ]
            check(
                not [n for n in passed if "ACCESS_KEY" in n or "SESSION_TOKEN" in n],
                "no AWS keys in its environment",
                str(passed),
            )
            eni = next(
                d["value"]
                for a in task["attachments"]
                for d in a["details"]
                if d["name"] == "networkInterfaceId"
            )
            groups = ec2.describe_network_interfaces(NetworkInterfaceIds=[eni])[
                "NetworkInterfaces"
            ][0]["Groups"]
            check(
                [g["GroupId"] for g in groups] == [out["DashboardSecurityGroupId"]],
                "the task is in the dashboards' security group only",
            )

            if out.get("DashboardsPrivate") == "true":
                interface = ec2.describe_network_interfaces(NetworkInterfaceIds=[eni])[
                    "NetworkInterfaces"
                ][0]
                check("Association" not in interface, "the task has no public address")
                tables = ec2.describe_route_tables(
                    Filters=[{"Name": "association.subnet-id", "Values": [interface["SubnetId"]]}]
                )["RouteTables"]
                ways_out = [
                    r for t in tables for r in t["Routes"]
                    if r.get("GatewayId", "").startswith("igw-") or r.get("NatGatewayId")
                ]  # fmt: skip
                check(
                    tables and not ways_out,
                    "its subnet has no route to the internet",
                    str(ways_out),
                )

        print("from the outside")
        url = f"https://{NAME}.{domain}/"
        check(http("GET", url)[0] == 401, f"{url} serves nothing without signing in")
        check(http("GET", url, token)[0] == 401, "an API token is not a way in to a dashboard")
    finally:
        if not args.keep:
            http("DELETE", f"{api}/{NAME}", token)
            try:
                iam.get_role(RoleName=f"dashyard-{NAME}")
                check(False, "removing the dashboard removed its role")
            except iam.exceptions.NoSuchEntityException:
                check(True, "removing the dashboard removed its role")

    failed = [what for ok, what in results if not ok]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed")
    if failed:
        sys.exit("failed:\n  " + "\n  ".join(failed))


if __name__ == "__main__":
    main()
