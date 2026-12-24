"""Builds the one CloudFormation template dashyard is released as: every deploy-time option
a parameter, nothing to build, no CDK needed to launch it.

    python infra/template.py --image public.ecr.aws/<alias>/dashyard:0.1.0 > dashyard.template.json

It is generated from the stack in stack.py rather than written a second time. The stack is
synthesized once for every combination of the options that change *what* is created
(Cognito or your own provider, private dashboards, ...), with placeholders for the options
that are only values (the domain, the buckets, ...). The variants are then folded into
one template: a resource only some variants have gets a Condition, a property that
differs becomes an Fn::If, and each placeholder becomes a reference to a parameter.

tests/test_template.py checks the result the other way round: for every combination, with
real values, the template resolves to exactly what stack.py produces for those options.
"""

# ruff: noqa: E501 (tables of options and parameters read better unwrapped)
import argparse
import itertools
import json
import re
import sys

import aws_cdk as cdk
from stack import DashyardStack, StackConfigError

# --- the options ---------------------------------------------------------------------------

# Options that are only values. (option, parameter, placeholder, is a comma-separated list)
VALUES = [
    ("domain", "Domain", "domain.sentinel.example", False),
    ("certificate_arn", "CertificateArn", "arn:aws:acm:eu-west-2:111111111111:certificate/sentinel", False),
    ("image", "DashyardImage", "image.sentinel.example/dashyard:sentinel", False),
    ("data_buckets", "DataBuckets", "data-buckets-sentinel", True),
    ("admin_groups", "AdminGroups", "admin-groups-sentinel", True),
    ("image_registries", "ImageRegistries", "registries.sentinel.example/", True),
    ("oidc_issuer", "OidcIssuer", "https://issuer.sentinel.example", False),
    ("oidc_client_id", "OidcClientId", "client-id-sentinel", False),
    ("oidc_groups_claim", "OidcGroupsClaim", "groups-claim-sentinel", False),
    ("cognito_domain_prefix", "CognitoDomainPrefix", "cognito-prefix-sentinel", False),
    ("github_repositories", "GitHubRepositories", "github-sentinel/repositories", True),
    ("github_oidc_provider_arn", "GitHubOidcProviderArn", "arn:aws:iam::111111111111:oidc-provider/sentinel", False),
    ("secrets_prefix", "SecretsPrefix", "secrets-prefix-sentinel/", False),
]  # fmt: skip
PLACEHOLDER = {option: placeholder for option, _, placeholder, _ in VALUES}

# Options that change what is created. (flag, the condition that is true when it is on)
FLAGS = [
    ("cognito", "UseCognito", {"Fn::Equals": [{"Ref": "Cognito"}, "true"]}),
    ("cognito_prefix", "HasCognitoDomainPrefix", {"Fn::Not": [{"Fn::Equals": [{"Ref": "CognitoDomainPrefix"}, ""]}]}),
    ("private", "IsPrivate", {"Fn::Equals": [{"Ref": "PrivateDashboards"}, "true"]}),
    ("any_bucket", "AnyBucket", {"Fn::Equals": [{"Ref": "DataBuckets"}, "*"]}),
    ("github", "HasGitHubRepositories", {"Fn::Not": [{"Fn::Equals": [{"Ref": "GitHubRepositories"}, ""]}]}),
    ("github_provider", "HasGitHubProvider", {"Fn::Not": [{"Fn::Equals": [{"Ref": "GitHubOidcProviderArn"}, ""]}]}),
    ("secrets", "HasSecretsPrefix", {"Fn::Not": [{"Fn::Equals": [{"Ref": "SecretsPrefix"}, ""]}]}),
]  # fmt: skip

BUCKET = "[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]"
REPOSITORY = "[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
PARAMETERS = {
    "Domain": {
        "Type": "String",
        "AllowedPattern": r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$",
        "Description": "The apps domain, like dash.example.com. Dashboards are served at "
        "<name>.<domain>, the admin UI at admin.<domain>.",
    },
    "CertificateArn": {
        "Type": "String",
        "AllowedPattern": r"^arn:[a-z-]+:acm:[a-z0-9-]+:\d{12}:certificate/.+$",
        "Description": "An ACM certificate for *.<domain>, in this region. Every dashboard "
        "gets its own host, so it must be a wildcard.",
    },
    "DashyardImage": {
        "Type": "String",
        "Description": "The dashyard image to run. Leave as it is to run this release.",
    },
    "DataBuckets": {
        "Type": "String",
        "AllowedPattern": rf"^\*$|^{BUCKET}(,{BUCKET})*$",
        "ConstraintDescription": "bucket names separated by commas with no spaces, or * alone",
        "Description": "The only S3 buckets dashboards may be given read access to, separated "
        "by commas. * allows any bucket this account can read.",
    },
    "Cognito": {
        "Type": "String",
        "Default": "false",
        "AllowedValues": ["false", "true"],
        "Description": "true: the stack makes a Cognito user pool for dashyard to sign people "
        "in with. false: you name your own OpenID Connect provider below.",
    },
    "OidcIssuer": {
        "Type": "String",
        "Default": "",
        "AllowedPattern": r"^$|^https://.+$",
        "Description": "Your OpenID Connect provider's issuer URL. Leave empty with Cognito.",
    },
    "OidcClientId": {
        "Type": "String",
        "Default": "",
        "Description": "The client registered with that provider for dashyard (a public "
        "client, with PKCE). Leave empty with Cognito.",
    },
    "OidcGroupsClaim": {
        "Type": "String",
        "Default": "groups",
        "AllowedPattern": r"^[A-Za-z0-9_:.-]+$",
        "Description": "The claim in your provider's tokens that lists a person's groups.",
    },
    "CognitoDomainPrefix": {
        "Type": "String",
        "Default": "",
        "AllowedPattern": r"^$|^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$",
        "Description": "With Cognito: the first part of the sign-in page's address. It must "
        "be unique in the region. Empty: dashyard-<account id>.",
    },
    "AdminGroups": {
        "Type": "String",
        "Default": "admins",
        "AllowedPattern": r"^[A-Za-z0-9_.:@-]+(,[A-Za-z0-9_.:@-]+)*$",
        "ConstraintDescription": "group names separated by commas with no spaces",
        "Description": "The groups whose members may use the admin UI and API. With Cognito, "
        "the first is created in the user pool.",
    },
    "ImageRegistries": {
        "Type": "String",
        "Default": "",
        "AllowedPattern": r"^$|^[A-Za-z0-9*._/:-]+(,[A-Za-z0-9*._/:-]+)*$",
        "ConstraintDescription": "registries separated by commas with no spaces",
        "Description": "Other registries dashboards' images may come from, besides this "
        "stack's own ECR repository. * allows any.",
    },
    "RequireDigests": {
        "Type": "String",
        "Default": "true",
        "AllowedValues": ["true", "false"],
        "Description": "true: only run images named by digest (...@sha256:...), so what "
        "runs cannot change unless the definition does.",
    },
    "PrivateDashboards": {
        "Type": "String",
        "Default": "false",
        "AllowedValues": ["false", "true"],
        "Description": "true: dashboards run with no route to the internet, reaching only "
        "ECR, logs and the allowed buckets. Costs more (VPC endpoints).",
    },
    "SecretsPrefix": {
        "Type": "String",
        "Default": "",
        "AllowedPattern": r"^$|^[A-Za-z0-9_+=.@-]+/$",
        "ConstraintDescription": "a name ending in a slash, like dashyard/",
        "Description": "Dashboards may be given the Secrets Manager secrets named "
        "<prefix><dashboard>/... Empty: no secrets.",
    },
    "DashyardInstances": {
        "Type": "Number",
        "Default": 1,
        "MinValue": 1,
        "MaxValue": 4,
        "Description": "How many dashyard tasks run behind the load balancer. Two keeps "
        "dashboards reachable when one dies or is being replaced.",
    },
    "GitHubRepositories": {
        "Type": "String",
        "Default": "",
        "AllowedPattern": rf"^$|^{REPOSITORY}(,{REPOSITORY})*$",
        "ConstraintDescription": "owner/name, separated by commas with no spaces",
        "Description": "GitHub repositories that may push dashboard images to this stack's "
        "ECR repository, as owner/name. Empty: none.",
    },
    "GitHubOidcProviderArn": {
        "Type": "String",
        "Default": "",
        "AllowedPattern": r"^$|^arn:[a-z-]+:iam::\d{12}:oidc-provider/.+$",
        "Description": "If this account already has GitHub's OIDC provider, its ARN (an "
        "account can hold only one). Empty: the stack creates it.",
    },
}
GROUPS = [
    ("Where it is served", ["Domain", "CertificateArn"]),
    ("Sign-in", ["Cognito", "CognitoDomainPrefix", "OidcIssuer", "OidcClientId", "OidcGroupsClaim", "AdminGroups"]),
    ("What dashboards may reach", ["DataBuckets", "ImageRegistries", "RequireDigests", "PrivateDashboards", "SecretsPrefix"]),
    ("Deploying dashboards from GitHub", ["GitHubRepositories", "GitHubOidcProviderArn"]),
    ("dashyard itself", ["DashyardInstances", "DashyardImage"]),
]  # fmt: skip


def _is(parameter: str, value: str) -> dict:
    return {"Fn::Equals": [{"Ref": parameter}, value]}


def _given(parameter: str) -> dict:
    return {"Fn::Not": [_is(parameter, "")]}


# What stack.py refuses, said in CloudFormation's own terms so it is refused at launch.
RULES = {
    "YourOwnProviderIsNamed": {
        "RuleCondition": _is("Cognito", "false"),
        "Assertions": [
            {
                "Assert": {"Fn::And": [_given("OidcIssuer"), _given("OidcClientId")]},
                "AssertDescription": "Give OidcIssuer and OidcClientId, or set Cognito to "
                "true: there is no sign-in without a provider.",
            }
        ],
    },
    "CognitoOrYourOwnProvider": {
        "RuleCondition": _is("Cognito", "true"),
        "Assertions": [
            {
                "Assert": {
                    "Fn::And": [
                        _is("OidcIssuer", ""),
                        _is("OidcClientId", ""),
                        _is("OidcGroupsClaim", "groups"),
                    ]
                },
                "AssertDescription": "With Cognito set to true, leave OidcIssuer, "
                "OidcClientId and OidcGroupsClaim as they are: it is one or the other.",
            }
        ],
    },
    "ADomainPrefixNeedsCognito": {
        "RuleCondition": _given("CognitoDomainPrefix"),
        "Assertions": [
            {
                "Assert": _is("Cognito", "true"),
                "AssertDescription": "CognitoDomainPrefix needs Cognito set to true.",
            }
        ],
    },
    "PrivateDashboardsUseThisStacksRegistry": {
        "RuleCondition": _is("PrivateDashboards", "true"),
        "Assertions": [
            {
                "Assert": _is("ImageRegistries", ""),
                "AssertDescription": "With PrivateDashboards set to true, leave "
                "ImageRegistries empty: dashboards with no route to the internet can only "
                "pull from this stack's ECR repository.",
            }
        ],
    },
    "AGitHubProviderNeedsRepositories": {
        "RuleCondition": _given("GitHubOidcProviderArn"),
        "Assertions": [
            {
                "Assert": _given("GitHubRepositories"),
                "AssertDescription": "GitHubOidcProviderArn needs GitHubRepositories.",
            }
        ],
    },
}

# --- synthesizing one variant ----------------------------------------------------------------


def options_for(flags: dict[str, bool]) -> dict:
    """The stack's options for one combination of flags, with placeholders for values."""
    p = PLACEHOLDER
    return {
        "domain": p["domain"],
        "certificate_arn": p["certificate_arn"],
        "image": p["image"],
        "admin_groups": p["admin_groups"],
        "data_buckets": "*" if flags["any_bucket"] else p["data_buckets"],
        # (not combinable with private dashboards; RULES says so)
        "image_registries": None if flags["private"] else p["image_registries"],
        "cognito": "true" if flags["cognito"] else None,
        "oidc_issuer": None if flags["cognito"] else p["oidc_issuer"],
        "oidc_client_id": None if flags["cognito"] else p["oidc_client_id"],
        "oidc_groups_claim": None if flags["cognito"] else p["oidc_groups_claim"],
        "cognito_domain_prefix": p["cognito_domain_prefix"] if flags["cognito_prefix"] else None,
        "private_dashboards": "true" if flags["private"] else None,
        "github_repositories": p["github_repositories"] if flags["github"] else None,
        "github_oidc_provider_arn": (
            p["github_oidc_provider_arn"] if flags["github_provider"] else None
        ),
        "secrets_prefix": p["secrets_prefix"] if flags["secrets"] else None,
    }


def synthesize(**options) -> dict | None:
    """The stack's template for these options, without CDK's own additions. None if the
    stack refuses the combination."""
    app = cdk.App(context={"aws:cdk:disable-version-reporting": True})
    try:
        DashyardStack(
            app,
            "dashyard",
            synthesizer=cdk.DefaultStackSynthesizer(generate_bootstrap_version_rule=False),
            **options,
        )
    except StackConfigError:
        return None
    template = app.synth().get_stack_by_name("dashyard").template
    for section in ("Parameters", "Rules", "Conditions"):
        assert not template.get(section), f"unexpected {section} from CDK: {template[section]}"
        template.pop(section, None)
    for resource in template["Resources"].values():
        resource.pop("Metadata", None)  # only CDK's construct paths
    return template


# --- folding the variants into one ---------------------------------------------------------

NO_VALUE = {"Ref": "AWS::NoValue"}


def _atomic(node) -> bool:
    """An intrinsic function call: taken or left whole, never merged into."""
    if not isinstance(node, dict) or len(node) != 1:
        return False
    key = next(iter(node))
    return key.startswith("Fn::") or key in ("Ref", "Condition")


def _if(condition: str, yes, no):
    return yes if yes == no else {"Fn::If": [condition, yes, no]}


def fold(off, on, condition: str):
    """One value that is ``on`` where the condition holds and ``off`` where it does not."""
    if off == on:
        return off
    if isinstance(off, dict) and isinstance(on, dict) and not _atomic(off) and not _atomic(on):
        out = {}
        for key in [*off, *(k for k in on if k not in off)]:
            if key in off and key in on:
                out[key] = fold(off[key], on[key], condition)
            elif key in on:
                out[key] = _if(condition, on[key], NO_VALUE)
            else:
                out[key] = _if(condition, NO_VALUE, off[key])
        return out
    if isinstance(off, list) and isinstance(on, list) and len(off) == len(on):
        return [fold(a, b, condition) for a, b in zip(off, on, strict=True)]
    return _if(condition, on, off)


class Conditions:
    """Named conditions, made as they are needed."""

    def __init__(self):
        self.named: dict[str, dict] = {name: expression for _, name, expression in FLAGS}

    def name(self, expression) -> str | None:
        """A name for a condition expression. None means "always"."""
        if expression is None or isinstance(expression, str):
            return expression
        for name, known in self.named.items():
            if known == expression:
                return name
        name = self._describe(expression)
        self.named[name] = expression
        return name

    def _describe(self, expression: dict) -> str:
        (function, arguments), = expression.items()  # fmt: skip
        parts = [
            a["Condition"] for a in (arguments if isinstance(arguments, list) else [arguments])
        ]
        if function == "Fn::Not":
            return f"Not{parts[0]}"
        return {"Fn::And": "And", "Fn::Or": "Or"}[function].join(parts)

    def both(self, a: str | None, b: str | None) -> str | None:
        if a is None or b is None or a == b:
            return a or b
        return self.name({"Fn::And": [{"Condition": a}, {"Condition": b}]})

    def negate(self, a: str) -> str:
        return self.name({"Fn::Not": [{"Condition": a}]})

    def switch(self, flag: str, off: str | None, on: str | None, both_exist=True) -> str | None:
        """Exists under ``off`` where the flag is off and under ``on`` where it is on."""
        if off == on:
            return off
        when_off = self.both(self.negate(flag), off)
        when_on = self.both(flag, on)
        return self.name({"Fn::Or": [{"Condition": when_off}, {"Condition": when_on}]})


WHOLE = ("Type", "DeletionPolicy", "UpdateReplacePolicy", "Description", "Export")


def _depends(entry: dict) -> list[str]:
    found = entry.get("DependsOn", [])
    return [found] if isinstance(found, str) else list(found)


def fold_entries(off: dict, on: dict, flag: str, conditions: Conditions) -> dict:
    """Fold two Resources (or Outputs) sections."""
    out = {}
    for name in [*off, *(n for n in on if n not in off)]:
        if name in off and name in on:
            a, b = off[name], on[name]
            entry = {}
            for key in [*a, *(k for k in b if k not in a)]:
                if key in ("Condition", "DependsOn"):
                    continue
                if key in WHOLE:
                    assert a.get(key) == b.get(key), f"{name}.{key} differs between variants"
                    entry[key] = a[key]
                else:
                    entry[key] = fold(a.get(key, NO_VALUE), b.get(key, NO_VALUE), flag)
            condition = conditions.switch(flag, a.get("Condition"), b.get("Condition"))
            depends = sorted({*_depends(a), *_depends(b)})
        elif name in on:
            entry = {k: v for k, v in on[name].items() if k not in ("Condition", "DependsOn")}
            condition = conditions.both(flag, on[name].get("Condition"))
            depends = _depends(on[name])
        else:
            entry = {k: v for k, v in off[name].items() if k not in ("Condition", "DependsOn")}
            condition = conditions.both(conditions.negate(flag), off[name].get("Condition"))
            depends = _depends(off[name])
        if condition:
            entry["Condition"] = condition
        if depends:
            entry["DependsOn"] = depends
        out[name] = entry
    return out


def fold_templates(off: dict | None, on: dict | None, flag: str, conditions: Conditions):
    if off is None or on is None:  # the stack refuses one side: RULES refuses it too
        return off or on
    out = {}
    for section in [*off, *(s for s in on if s not in off)]:
        if section in ("Resources", "Outputs"):
            out[section] = fold_entries(off.get(section, {}), on.get(section, {}), flag, conditions)
        else:
            assert off.get(section) == on.get(section), f"{section} differs between variants"
            out[section] = off[section]
    return out


def fold_all(conditions: Conditions, flags: dict[str, bool] | None = None, remaining=None):
    """Synthesize every combination of the remaining flags and fold them together."""
    flags = flags or {}
    remaining = FLAGS if remaining is None else remaining
    if not remaining:
        return synthesize(**options_for(flags))
    (flag, condition, _), rest = remaining[0], remaining[1:]
    off = fold_all(conditions, {**flags, flag: False}, rest)
    on = fold_all(conditions, {**flags, flag: True}, rest)
    return fold_templates(off, on, condition, conditions)


# --- placeholders become parameters --------------------------------------------------------

SCALAR = {placeholder: parameter for _, parameter, placeholder, a_list in VALUES}
LISTS = {placeholder: parameter for _, parameter, placeholder, a_list in VALUES if a_list}
FIND = re.compile("|".join(re.escape(p) for p in sorted(SCALAR, key=len, reverse=True)))


def _text(text: str):
    """A string with each placeholder replaced by a reference to its parameter."""
    parts, at = [], 0
    for match in FIND.finditer(text):
        if match.start() > at:
            parts.append(text[at : match.start()])
        parts.append({"Ref": SCALAR[match.group()]})
        at = match.end()
    if not parts:
        return text
    if at < len(text):
        parts.append(text[at:])
    return parts[0] if len(parts) == 1 else {"Fn::Join": ["", parts]}


def _each(items: list) -> dict:
    """A list in which some strings stand for "one of these per item of a parameter":
    ["arn:aws:s3:::<bucket>", "arn:aws:s3:::<bucket>/*"] becomes every bucket's ARN, then
    every bucket's ARN with /*. CloudFormation cannot loop, but it can join a list with a
    separator and split the result again."""
    parts: list = []
    for position, item in enumerate(items):
        assert isinstance(item, str), f"cannot expand a list with {item!r} in it"
        if position:
            parts.append(",")
        found = [p for p in LISTS if p in item]
        if not found:
            assert not FIND.search(item), f"a value inside an expanded list: {item!r}"
            parts.append(item)
            continue
        (placeholder,) = found
        before, after = item.split(placeholder)
        assert not FIND.search(before + after), f"two placeholders in {item!r}"
        each = {"Fn::Split": [",", {"Ref": LISTS[placeholder]}]}
        parts += [before, {"Fn::Join": [f"{after},{before}", each]}, after]
    return {"Fn::Split": [",", {"Fn::Join": ["", [p for p in parts if p != ""]]}]}


def parameterize(node, arguments_of: str | None = None):
    """Replace every placeholder under ``node``. ``arguments_of`` names the intrinsic
    function whose argument list this is, if it is one: those are not lists of items."""
    if isinstance(node, str):
        return _text(node)
    if isinstance(node, list):
        per_item = arguments_of is None and any(
            isinstance(i, str) and any(p in i for p in LISTS) for i in node
        )
        if per_item:
            return _each(node)
        if arguments_of == "Fn::Join":  # [separator, [parts]]: the parts are text too
            return [node[0], [parameterize(part) for part in node[1]]]
        return [parameterize(item) for item in node]
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            assert not FIND.search(key), f"a placeholder in a key: {key}"
            intrinsic = key if key.startswith("Fn::") else None
            out[key] = parameterize(value, intrinsic)
        return out
    return node


def _walk(node):
    yield node
    for child in (
        node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
    ):
        yield from _walk(child)


def patch(template: dict) -> None:
    """The few options the stack turns into something other than text."""
    resources = template["Resources"]
    services = [r for r in resources.values() if r["Type"] == "AWS::ECS::Service"]
    (service,) = services
    assert service["Properties"]["DesiredCount"] == 1
    service["Properties"]["DesiredCount"] = {"Ref": "DashyardInstances"}

    digests = [
        n for n in _walk(resources)
        if isinstance(n, dict) and n.get("Name") == "DASHYARD_REQUIRE_DIGESTS"
    ]  # fmt: skip
    assert digests and all(n["Value"] == "true" for n in digests)
    for entry in digests:
        entry["Value"] = {"Ref": "RequireDigests"}

    (group,) = [r for r in resources.values() if r["Type"] == "AWS::Cognito::UserPoolGroup"]
    assert group["Properties"]["GroupName"] == {"Ref": "AdminGroups"}
    first = {"Fn::Select": [0, {"Fn::Split": [",", {"Ref": "AdminGroups"}]}]}
    group["Properties"]["GroupName"] = first


# --- the whole thing -----------------------------------------------------------------------


def build(image: str | None = None, version: str = "") -> dict:
    conditions = Conditions()
    folded = fold_all(conditions)
    template = parameterize(folded)
    patch(template)
    parameters = json.loads(json.dumps(PARAMETERS))
    if image:
        parameters["DashyardImage"]["Default"] = image
    what = "dashyard: hosts bring-your-own dashboard containers against data in S3"
    out = {
        "AWSTemplateFormatVersion": "2010-09-09",
        "Description": f"{what} ({version})" if version else what,
        "Metadata": {
            "AWS::CloudFormation::Interface": {
                "ParameterGroups": [
                    {"Label": {"default": label}, "Parameters": names} for label, names in GROUPS
                ]
            }
        },
        "Parameters": parameters,
        "Rules": RULES,
        "Conditions": conditions.named,
        **{k: v for k, v in template.items() if k not in ("Description",)},
    }
    text = json.dumps(out)
    assert "sentinel" not in text, "a placeholder was left in the template"
    assert "cdk-hnb659fds" not in text, "the template still refers to a CDK asset"
    assert {n for _, names in GROUPS for n in names} == set(parameters)
    return out


def parameters_for(**options) -> dict[str, str]:
    """The template's parameters for the stack's options (as `-c` gives them)."""
    out = {parameter: options[option] for option, parameter, _, _ in VALUES if options.get(option)}
    for option, parameter in (
        ("cognito", "Cognito"),
        ("private_dashboards", "PrivateDashboards"),
        ("require_digests", "RequireDigests"),
        ("dashyard_instances", "DashyardInstances"),
    ):
        if options.get(option):
            out[parameter] = options[option]
    return out


def combinations() -> list[dict[str, bool]]:
    names = [flag for flag, _, _ in FLAGS]
    return [
        dict(zip(names, values, strict=True))
        for values in itertools.product([False, True], repeat=len(names))
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--image", help="the released dashyard image, as DashyardImage's default")
    parser.add_argument("--version", default="", help="the release, for the description")
    arguments = parser.parse_args()
    json.dump(build(arguments.image, arguments.version), sys.stdout, indent=1)
    sys.stdout.write("\n")
