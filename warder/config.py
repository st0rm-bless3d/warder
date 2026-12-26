"""Reject ambiguous plans before opening the listener."""
import os
import re
from itertools import pairwise
from pathlib import Path
from urllib.parse import urlsplit

import yaml


def require(ok):
    if not ok:
        raise ValueError("invalid configuration")


def fields(data, allowed):
    require(isinstance(data, dict) and data.keys() <= set(allowed.split()))


def name(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", value))


def address(value):
    require(isinstance(value, str))
    parts = urlsplit(value)
    require(parts.scheme in ("http", "https") and parts.hostname and not parts.username)
    require(not parts.fragment and not any(ch.isspace() for ch in value))
    require(parts.port != 0)


def strings(items):
    return isinstance(items, list) and items and all(isinstance(s, str) and s and "\0" not in s for s in items)


def parse(config):
    fields(config, "token docker trial never interval waits hourly notify commands faults")
    token = config.get("token")
    require(isinstance(token, str) and re.fullmatch(r"[!-~]{24,256}", token))
    require(type(config.setdefault("trial", True)) is bool)
    require(isinstance(config.setdefault("never", []), list))
    for target in config["never"]:
        name(target)
    address(config["docker"])
    require(not urlsplit(config["docker"]).query)
    if "notify" in config:
        address(config["notify"])
    commands = config.setdefault("commands", {})
    require(isinstance(commands, dict))
    for key, argv in commands.items():
        name(key)
        require(strings(argv) and argv[0].startswith("/"))
    waits = config.setdefault("waits", [30, 120, 600])
    require(isinstance(waits, list) and 1 <= len(waits) <= 10)
    require(all(type(n) is int and 1 <= n <= 86400 for n in waits))
    require(all(a < b for a, b in pairwise(waits)))
    for key, default in (("interval", 30), ("hourly", 6)):
        n = config.setdefault(key, default)
        require(type(n) is int and 1 <= n <= 3600)

    faults = config["faults"]
    require(isinstance(faults, dict) and faults)
    for key, rule in faults.items():
        name(key)
        fields(rule, "match check steps")
        match = rule.get("match")
        if "match" in rule:
            fields(match, "alertmanager kuma gatus")
            require(len(match) == 1)
            if "alertmanager" in match:
                labels = match["alertmanager"]
                require(isinstance(labels, dict) and labels)
                require(all(isinstance(k, str) and isinstance(v, str) and v for k, v in labels.items()))
            else:
                name(next(iter(match.values())))
        check = rule["check"]
        fields(check, "container http prometheus query")
        if "container" in check:
            name(check["container"])
            require(len(check) == 1)
        elif "http" in check:
            address(check["http"])
            require(len(check) == 1 and match)
        else:
            address(check["prometheus"])
            require(isinstance(check["query"], str) and check["query"].strip() and match)
        require(isinstance(rule["steps"], list) and rule["steps"])
        for step in rule["steps"]:
            fields(step, "restart compose post command")
            require(len(step) == 1)
            kind, target = next(iter(step.items()))
            if kind == "restart":
                name(target)
            elif kind == "compose":
                require(isinstance(target, str) and target.count("/") == 1)
                for part in target.split("/"):
                    name(part)
            elif kind == "post":
                address(target)
            else:
                require(target in commands)
    return config


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        require(len(mapping) == len(node.value))
        return mapping


def load(path):
    config = yaml.load(Path(path).read_text(), Loader=Loader)
    config["token"] = os.environ["HOOK_TOKEN"]
    return parse(config)
