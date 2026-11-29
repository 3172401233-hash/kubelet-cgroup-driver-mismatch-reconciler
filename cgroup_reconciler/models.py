"""Input model: snapshot objects the reconciler consumes."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class KubeletConfig:
    cgroup_driver: str = "systemd"
    cgroup_root: str = "/"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "KubeletConfig":
        return cls(
            cgroup_driver=data.get("cgroupDriver", data.get("cgroup_driver", "systemd")),
            cgroup_root=data.get("cgroupRoot", data.get("cgroup_root", "/")),
        )


@dataclass
class RuntimeConfig:
    name: str = "containerd"
    cgroup_driver: str = "cgroupfs"

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "RuntimeConfig":
        return cls(
            name=data.get("name", "containerd"),
            cgroup_driver=data.get("cgroupDriver", data.get("cgroup_driver", "cgroupfs")),
        )


@dataclass
class ContainerSpec:
    id: str
    name: str = ""
    limits: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_any(cls, data: Any) -> "ContainerSpec":
        if isinstance(data, str):
            return cls(id=data)
        return cls(
            id=data["id"],
            name=data.get("name", ""),
            limits=dict(data.get("limits", {})),
        )


@dataclass
class PodSpec:
    uid: str
    name: str = ""
    qos: str = "Burstable"
    containers: List[ContainerSpec] = field(default_factory=list)
    cgroup_path: Optional[str] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PodSpec":
        return cls(
            uid=data["uid"],
            name=data.get("name", ""),
            qos=data.get("qos", "Burstable"),
            containers=[ContainerSpec.from_any(c) for c in data.get("containers", [])],
            cgroup_path=data.get("cgroupPath", data.get("cgroup_path")),
        )


@dataclass
class ProcessInfo:
    pid: int
    container_id: str
    pod_uid: str
    cgroup_path: str

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProcessInfo":
        return cls(
            pid=int(data["pid"]),
            container_id=data.get("containerId", data.get("container_id", "")),
            pod_uid=data.get("podUid", data.get("pod_uid", "")),
            cgroup_path=data.get("cgroup", data.get("cgroup_path", "")),
        )


@dataclass
class Event:
    type: str
    time: float = 0.0
    pod_uid: Optional[str] = None
    container_id: Optional[str] = None
    data: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Event":
        known = {"type", "time", "podUid", "pod_uid", "containerId", "container_id"}
        return cls(
            type=data["type"],
            time=float(data.get("time", 0.0)),
            pod_uid=data.get("podUid", data.get("pod_uid")),
            container_id=data.get("containerId", data.get("container_id")),
            data={k: v for k, v in data.items() if k not in known},
        )
