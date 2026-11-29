"""cgroup path translation between cgroupfs and systemd naming styles."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

QOS_TO_DIR = {
    "guaranteed": "",
    "burstable": "burstable",
    "besteffort": "besteffort",
}

RUNTIME_PREFIXES = {
    "containerd": "cri-containerd-",
    "docker": "docker-",
    "crio": "crio-",
    "cri-o": "crio-",
}

KNOWN_CONTAINER_PREFIXES = ("cri-containerd-", "docker-", "crio-")

_POD_RE = re.compile(r"^(?:kubepods(?:-(?:burstable|besteffort))?-)?pod(.+)$")


def detect_driver(path: str) -> str:
    """Infer which driver naming style a cgroup path belongs to."""
    for comp in path.split("/"):
        if comp.endswith(".slice") or comp.endswith(".scope"):
            return "systemd"
    return "cgroupfs"


def escape_uid(uid: str) -> str:
    return uid.replace("-", "_")


def unescape_uid(uid: str) -> str:
    return uid.replace("_", "-")


def normalize(path: str) -> str:
    return path.strip("/")


def pod_cgroup_path(driver: str, qos: str, uid: str) -> str:
    """The pod cgroup path kubelet expects for the given driver/QoS/UID."""
    qos_dir = QOS_TO_DIR[qos.lower()]
    if driver == "systemd":
        if qos_dir:
            return "kubepods.slice/kubepods-{0}.slice/kubepods-{0}-pod{1}.slice".format(
                qos_dir, escape_uid(uid)
            )
        return "kubepods.slice/kubepods-pod{0}.slice".format(escape_uid(uid))
    parts = ["kubepods"]
    if qos_dir:
        parts.append(qos_dir)
    parts.append("pod" + uid)
    return "/".join(parts)


def container_cgroup_path(
    driver: str, qos: str, uid: str, container_id: str, runtime: str = "containerd"
) -> str:
    """The container cgroup path kubelet expects."""
    base = pod_cgroup_path(driver, qos, uid)
    if driver == "systemd":
        prefix = RUNTIME_PREFIXES.get(runtime, "cri-containerd-")
        return "{0}/{1}{2}.scope".format(base, prefix, container_id)
    if runtime in ("crio", "cri-o"):
        return "{0}/crio-{1}".format(base, container_id)
    return "{0}/{1}".format(base, container_id)


@dataclass
class ParsedPath:
    driver: str
    qos: Optional[str]
    pod_uid: Optional[str]
    container_token: Optional[str]

    @property
    def is_pod_level(self) -> bool:
        return self.pod_uid is not None and self.container_token is None


def strip_container_token(token: str) -> str:
    for prefix in KNOWN_CONTAINER_PREFIXES:
        if token.startswith(prefix):
            return token[len(prefix):]
    return token


def parse_path(path: str) -> ParsedPath:
    """Parse a cgroup path into driver style, QoS, pod UID and container token."""
    driver = detect_driver(path)
    qos = None
    uid = None
    token = None
    for raw in path.split("/"):
        comp = raw
        if not comp:
            continue
        if comp.endswith(".slice"):
            comp = comp[: -len(".slice")]
        elif comp.endswith(".scope"):
            comp = comp[: -len(".scope")]
        low = comp.lower()
        if "besteffort" in low:
            qos = "BestEffort"
        elif "burstable" in low:
            qos = "Burstable"
        match = _POD_RE.match(comp)
        if match:
            uid = match.group(1)
            if driver == "systemd":
                uid = unescape_uid(uid)
            continue
        if low.startswith("kubepods") or low in ("burstable", "besteffort"):
            continue
        token = comp
    if uid is not None and qos is None:
        qos = "Guaranteed"
    if token is not None:
        token = strip_container_token(token)
    return ParsedPath(driver=driver, qos=qos, pod_uid=uid, container_token=token)


def ids_match(token: Optional[str], container_id: str) -> bool:
    """Match a path token against a container id (tolerates truncation)."""
    if not token:
        return False
    return (
        token == container_id
        or container_id.startswith(token)
        or token.startswith(container_id)
    )
