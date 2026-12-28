"""Fail-closed capability verification across supported Podman inspect formats."""
import hashlib
from pathlib import Path
import re


_SOURCE = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
_CAPABILITY = re.compile(r"CAP_[A-Z0-9_]{1,64}")


def require_named_volume_nocreate(facts):
    """Podman 6 introduced the mandatory no-create named-volume mount option."""
    metadata = facts.get("version") if isinstance(facts, dict) else None
    version = metadata.get("Version") if isinstance(metadata, dict) else None
    match = re.fullmatch(r"([0-9]{1,3})\.[0-9]{1,3}\.[0-9]{1,3}", version) if isinstance(version, str) else None
    if (hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE
            or match is None or int(match.group(1)) < 6):
        raise ValueError("Podman 6.0.0 or newer is required for nocreate named-volume mounts")


def entrypoint_matches(actual, expected):
    return actual == expected or (len(expected) == 1 and actual == expected[0])


def tmpfs_matches(actual, expected):
    if not isinstance(actual, dict) or not isinstance(expected, dict) or actual.keys() != expected.keys():
        return False
    for path, options in expected.items():
        if not isinstance(options, str) or not isinstance(actual[path], str):
            return False
        required, observed = options.split(','), actual[path].split(',')
        if ('' in required or '' in observed or len(set(required)) != len(required)
                or len(set(observed)) != len(observed) or not set(required) <= set(observed)
                or not set(observed) <= set(required) | {'rprivate', 'tmpcopyup'}):
            return False
    return True


def environment_matches(actual, expected, container=None):
    try:
        if not isinstance(actual, list) or any(not isinstance(value, str) or "=" not in value for value in actual):
            return False
        found = dict(value.split("=", 1) for value in actual)
        wanted = expected if isinstance(expected, dict) else dict(value.split("=", 1) for value in expected)
        if len(found) != len(actual) or (not isinstance(expected, dict) and len(wanted) != len(expected)):
            return False
        # Podman's only admitted implicit environment value is its inert runtime marker.
        if "container" not in wanted and found.get("container") == "podman":
            found.pop("container")
        if container is not None:
            config = container.get("Config") or {}
            # These are the fixed numeric user profiles admitted by the callers, not arbitrary image homes.
            # Podman may report an empty home for the unlisted numeric user after restart.
            homes = {"0:0": {"/root"}, "10001:10001": {"/", ""}}.get(config.get("User"), set())
            if "HOME" not in wanted and found.get("HOME") in homes:
                found.pop("HOME")
            cid = container.get("Id", "")
            hostname = config.get("Hostname")
            if ("HOSTNAME" not in wanted and isinstance(cid, str) and re.fullmatch(r"[a-f0-9]{64}", cid)
                    and hostname == cid[:12] and found.get("HOSTNAME") == hostname):
                found.pop("HOSTNAME")
        return found == wanted
    except (TypeError, ValueError):
        return False


def labels_match(container, expected, image_info):
    try:
        actual = container["Config"].get("Labels") or {}
        if (not isinstance(actual, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in actual.items())
                or not expected.items() <= actual.items()):
            return False
        if actual == expected:
            return True
        if any(key.startswith("lynewright.") for key in actual.keys() - expected.keys()):
            return False
        image = image_info()
        inherited = image["Config"].get("Labels") or {}
        if (str(image["Id"]).removeprefix("sha256:") != str(container["Image"]).removeprefix("sha256:")
                or not isinstance(inherited, dict) or len(inherited) > 128
                or any(not isinstance(key, str) or not isinstance(value, str) or len(key) > 128 or len(value) > 4096
                    for key, value in inherited.items())):
            return False
        return actual == inherited | expected
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def all_capabilities_dropped(container, runtime_info):
    if hashlib.sha256(Path(__file__).read_bytes()).hexdigest() != _SOURCE:
        return False
    try:
        host = container["HostConfig"]
        dropped = host.get("CapDrop")
        if (host.get("CapAdd") not in (None, []) or not isinstance(dropped, list)
                or not 1 <= len(dropped) <= 64 or len(set(dropped)) != len(dropped)
                or any(not isinstance(cap, str) or (cap != "ALL" and not _CAPABILITY.fullmatch(cap)) for cap in dropped)
                or any(container.get(key) not in (None, []) for key in ("EffectiveCaps", "BoundingCaps"))):
            return False
        if "ALL" in dropped:
            return True
        # Podman expands ALL to its default set. Require both the recorded request and current runtime policy.
        command = container["Config"].get("CreateCommand")
        if (not isinstance(command, list) or len(command) > 256
                or any(not isinstance(arg, str) for arg in command) or sum(map(len, command)) > 65536
                or "--cap-drop=ALL" not in command):
            return False
        facts = runtime_info()
        security = facts["host"]["security"]
        caps = security.get("capabilities")
        if (security.get("rootless") is not True or facts["host"].get("cgroupVersion") != "v2"
                or not isinstance(caps, str) or not 1 <= len(caps) <= 4096):
            return False
        defaults = caps.split(",")
        return (1 <= len(defaults) <= 64 and len(set(defaults)) == len(defaults)
                and all(_CAPABILITY.fullmatch(cap) for cap in defaults) and set(defaults) <= set(dropped))
    except (KeyError, TypeError, ValueError, OSError):
        return False
