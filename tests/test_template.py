"""The released template: one CloudFormation template with every option a parameter.

It is generated from the stack (infra/template.py). The proof that it is right is that,
for every combination of options, it resolves to exactly the template the stack itself
produces for those options, which is what every other stack test is about."""

import json
import re
import sys
from pathlib import Path

import pytest
from cfn import broken_rules, resolve

sys.path.insert(0, str(Path(__file__).parent.parent / "infra"))
import template as generator  # noqa: E402

REAL = {
    "domain": "dash.example.com",
    "certificate_arn": "arn:aws:acm:eu-west-2:123456789012:certificate/abc-123",
    "image": "public.ecr.aws/example/dashyard:0.1.0",
    "data_buckets": "sales-data,shared-data",
    "admin_groups": "platform-team,data-leads",
    "image_registries": "public.ecr.aws/my-org/,grafana/",
    "oidc_issuer": "https://id.example.com/realms/acme",
    "oidc_client_id": "dashyard-client",
    "oidc_groups_claim": "roles",
    "cognito_domain_prefix": "acme-dashyard",
    "github_repositories": "my-org/sales,my-org/ops",
    "github_oidc_provider_arn": "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com",
    "secrets_prefix": "dashyard/",
}
PLAIN = {
    **REAL,
    "data_buckets": "sales-data",
    "admin_groups": None,  # the default
    "oidc_groups_claim": None,
    "github_repositories": "my-org/sales",
}


def real_options(flags: dict[str, bool], values: dict, **more) -> dict:
    """What someone would pass the stack for this combination, with real values."""
    options = generator.options_for(flags)
    for option, placeholder in generator.PLACEHOLDER.items():
        if options.get(option) == placeholder:
            options[option] = values[option]
    return {**options, **more}


def normal(template: dict) -> dict:
    """A template with the things that carry no meaning made uniform."""
    template = json.loads(json.dumps(template))
    for entry in template["Resources"].values():
        depends = entry.get("DependsOn")
        if depends is not None:
            entry["DependsOn"] = sorted([depends] if isinstance(depends, str) else depends)
    template.pop("AWSTemplateFormatVersion", None)
    template.pop("Description", None)
    return template


@pytest.fixture(scope="module")
def released() -> dict:
    return generator.build("public.ecr.aws/example/dashyard:0.1.0", "0.1.0")


def differences(a, b, path="") -> list[str]:
    if a == b:
        return []
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for key in sorted({*a, *b}):
            if key not in a or key not in b:
                out.append(f"{path}/{key}: only in {'the stack' if key in b else 'the template'}")
            else:
                out += differences(a[key], b[key], f"{path}/{key}")
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [
            d
            for i, (x, y) in enumerate(zip(a, b, strict=True))
            for d in differences(x, y, f"{path}[{i}]")
        ]
    return [f"{path}: template {json.dumps(a)[:200]} != stack {json.dumps(b)[:200]}"]


@pytest.mark.parametrize(
    "values, more", [(REAL, {}), (PLAIN, {"require_digests": "false", "dashyard_instances": "3"})]
)
def test_for_every_combination_the_template_is_exactly_what_the_stack_produces(
    released, values, more
):
    checked = refused = 0
    for flags in generator.combinations():
        options = real_options(flags, values, **more)
        parameters = generator.parameters_for(**options)
        from_stack = generator.synthesize(**options)
        rules = broken_rules(released, parameters)
        if from_stack is None:  # the stack refuses it: so must the template, at launch
            assert rules, f"the stack refuses {flags} but no rule in the template does"
            refused += 1
            continue
        assert not rules, f"{flags}: the template refuses what the stack accepts: {rules}"
        found = differences(normal(resolve(released, parameters)), normal(from_stack))
        assert not found, f"{flags}:\n" + "\n".join(found[:12])
        checked += 1
    assert checked >= 40 and refused >= 40  # (most combinations of seven flags, both ways)


def test_every_option_of_the_stack_is_a_parameter(released):
    import inspect

    from stack import DashyardStack

    options = set(inspect.signature(DashyardStack.__init__).parameters) - {
        "self",
        "scope",
        "id",
        "kwargs",
    }
    covered = {o for o, _, _, _ in generator.VALUES} | {
        "cognito", "private_dashboards", "require_digests", "dashyard_instances",
    }  # fmt: skip
    assert options == covered  # a new option must be added to the template too
    assert set(released["Parameters"]) == set(generator.PARAMETERS)
    for name, spec in released["Parameters"].items():
        assert spec.get("Description"), name
    required = sorted(n for n, s in released["Parameters"].items() if "Default" not in s)
    assert required == ["CertificateArn", "DataBuckets", "Domain"]


def test_it_needs_nothing_built_and_no_cdk(released):
    text = json.dumps(released)
    assert "sentinel" not in text and "cdk-hnb659fds" not in text and "BootstrapVersion" not in text
    assert "aws:cdk" not in text
    assert (
        released["Parameters"]["DashyardImage"]["Default"]
        == "public.ecr.aws/example/dashyard:0.1.0"
    )
    assert len(json.dumps(released, separators=(",", ":"))) < 51200  # can be passed inline


@pytest.mark.parametrize(
    "parameter, good, bad",
    [
        (
            "DataBuckets",
            ["*", "sales-data", "a-b.c,sales-data"],
            ["", "a, b", "s3://sales-data", "*,a", "UPPER"],
        ),
        ("SecretsPrefix", ["", "dashyard/"], ["dashyard", "a/b/", "/"]),
        ("GitHubRepositories", ["", "my-org/sales", "a/b,c/d"], ["my-org", "my-org/*", "a/b, c/d"]),
        ("CognitoDomainPrefix", ["", "acme-dashyard"], ["Acme", "-x", "a_b"]),
        ("OidcIssuer", ["", "https://id.example.com"], ["http://id.example.com", "id.example.com"]),
        ("AdminGroups", ["admins", "a,b"], ["", "a, b"]),
    ],
)
def test_parameters_accept_what_the_stack_accepts(released, parameter, good, bad):
    pattern = re.compile(released["Parameters"][parameter]["AllowedPattern"])
    for value in good:
        assert pattern.fullmatch(value), value
    for value in bad:
        assert not pattern.fullmatch(value), value


def test_what_the_stack_refuses_the_template_refuses_with_a_reason(released):
    base = {
        "Domain": "d.example.com",
        "CertificateArn": REAL["certificate_arn"],
        "DataBuckets": "a-bucket",
    }
    for parameters, said in [
        ({}, "there is no sign-in without a provider"),
        ({"Cognito": "true", "OidcIssuer": "https://x.example.com"}, "one or the other"),
        (
            {"OidcIssuer": "https://x", "OidcClientId": "c", "CognitoDomainPrefix": "p"},
            "needs Cognito",
        ),
        ({"Cognito": "true", "PrivateDashboards": "true", "ImageRegistries": "grafana/"}, "only"),
        (
            {"Cognito": "true", "GitHubOidcProviderArn": REAL["github_oidc_provider_arn"]},
            "needs GitHubRepositories",
        ),
    ]:
        (reason,) = broken_rules(released, {**base, **parameters})
        assert said in reason
    assert broken_rules(released, {**base, "Cognito": "true"}) == []
