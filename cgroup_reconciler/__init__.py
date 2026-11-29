"""Offline kubelet/runtime cgroup-driver state reconciler."""
from .models import (
    ContainerSpec,
    Event,
    KubeletConfig,
    PodSpec,
    ProcessInfo,
    RuntimeConfig,
)
from .reconciler import Reconciler, Report

__all__ = [
    "ContainerSpec",
    "Event",
    "KubeletConfig",
    "PodSpec",
    "ProcessInfo",
    "Reconciler",
    "Report",
    "RuntimeConfig",
    "reconcile_snapshot",
]


def reconcile_snapshot(snapshot: dict) -> dict:
    """Reconcile a JSON-style snapshot dict and return the report as a dict."""
    kubelet = KubeletConfig.from_dict(snapshot.get("kubeletConfig", {}))
    runtime = RuntimeConfig.from_dict(snapshot.get("runtimeConfig", {}))
    pods = [PodSpec.from_dict(p) for p in snapshot.get("pods", [])]
    processes = [ProcessInfo.from_dict(p) for p in snapshot.get("processes", [])]
    observed = snapshot.get("observedCgroups", [])
    events = [Event.from_dict(e) for e in snapshot.get("events", [])]
    reconciler = Reconciler(kubelet, runtime)
    return reconciler.reconcile(pods, processes, observed, events).to_dict()
