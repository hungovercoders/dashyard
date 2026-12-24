"""Just enough of CloudFormation to resolve a template for given parameter values: the
conditions, Fn::If, Ref to a parameter, and the list functions the released template
uses. For checking the template against the stack it is generated from."""

GONE = object()  # AWS::NoValue


def resolve(template: dict, given: dict) -> dict:
    """The template as CloudFormation would build it for these parameters: conditional
    resources kept or dropped, every Fn::If decided, every parameter filled in."""
    parameters = {}
    for name, spec in template["Parameters"].items():
        assert name in given or "Default" in spec, f"{name} has no value"
        value = given.get(name, spec.get("Default"))
        parameters[name] = int(value) if spec["Type"] == "Number" else str(value)
    assert not set(given) - set(parameters), f"unknown: {set(given) - set(parameters)}"
    held = {}

    def condition(name: str) -> bool:
        if name not in held:
            held[name] = truth(template["Conditions"][name])
        return held[name]

    def truth(node) -> bool:
        ((function, arguments),) = node.items()
        if function == "Condition":
            return condition(arguments)
        if function == "Fn::Equals":
            return value(arguments[0]) == value(arguments[1])
        if function == "Fn::Not":
            return not truth(arguments[0])
        if function == "Fn::And":
            return all(truth(a) for a in arguments)
        if function == "Fn::Or":
            return any(truth(a) for a in arguments)
        raise AssertionError(f"not a condition: {node}")

    def value(node):
        if isinstance(node, list):
            return [v for v in (value(item) for item in node) if v is not GONE]
        if not isinstance(node, dict):
            return node
        if len(node) == 1:
            ((key, argument),) = node.items()
            if key == "Ref":
                if argument == "AWS::NoValue":
                    return GONE
                return parameters.get(argument, node)
            if key == "Fn::If":
                name, yes, no = argument
                return value(yes if condition(name) else no)
            if key == "Fn::Split":
                separator, text = argument[0], value(argument[1])
                return text.split(separator) if isinstance(text, str) else {key: [separator, text]}
            if key == "Fn::Select":
                index, items = argument[0], value(argument[1])
                return items[index] if isinstance(items, list) else {key: [index, items]}
            if key == "Fn::Join":
                separator, parts = argument[0], value(argument[1])
                return join(separator, parts)
        return {k: v for k, v in ((k, value(v)) for k, v in node.items()) if v is not GONE}

    def join(separator: str, parts):
        if not isinstance(parts, list):
            return {"Fn::Join": [separator, parts]}
        flat = []
        for part in parts:  # as CDK writes them: no joins within joins, no adjacent strings
            inner = part.get("Fn::Join") if isinstance(part, dict) and len(part) == 1 else None
            items = inner[1] if inner and inner[0] == separator == "" else [part]
            for item in items:
                if separator == "" and flat and isinstance(item, str) and isinstance(flat[-1], str):
                    flat[-1] += item
                else:
                    flat.append(item)
        if all(isinstance(p, str) for p in flat):
            return separator.join(flat)
        return {"Fn::Join": [separator, flat]}

    out = {}
    for section, entries in template.items():
        if section in ("Parameters", "Conditions", "Rules", "Metadata"):
            continue
        if section not in ("Resources", "Outputs"):
            out[section] = entries
            continue
        kept = {
            name: entry
            for name, entry in entries.items()
            if "Condition" not in entry or condition(entry["Condition"])
        }
        out[section] = {}
        for name, entry in kept.items():
            built = value({k: v for k, v in entry.items() if k not in ("Condition", "DependsOn")})
            depends = entry.get("DependsOn", [])
            depends = sorted(
                d for d in ([depends] if isinstance(depends, str) else depends) if d in kept
            )
            if depends:
                built["DependsOn"] = depends
            out[section][name] = built
    return out


def broken_rules(template: dict, given: dict) -> list[str]:
    """What CloudFormation would refuse these parameters with, per the template's Rules."""
    parameters = {
        name: str(given.get(name, spec.get("Default", "")))
        for name, spec in template["Parameters"].items()
    }

    def truth(node) -> bool:
        ((function, arguments),) = node.items()
        if function == "Fn::Equals":
            a, b = (parameters[x["Ref"]] if isinstance(x, dict) else x for x in arguments)
            return a == b
        if function == "Fn::Not":
            return not truth(arguments[0])
        if function == "Fn::And":
            return all(truth(a) for a in arguments)
        raise AssertionError(f"not a rule function: {node}")

    return [
        assertion["AssertDescription"]
        for rule in template["Rules"].values()
        if "RuleCondition" not in rule or truth(rule["RuleCondition"])
        for assertion in rule["Assertions"]
        if not truth(assertion["Assert"])
    ]
