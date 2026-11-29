"""Core reconciliation: compare kubelet-expected cgroups with runtime reality."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from .models import (
    ContainerSpec,
    Event,
    KubeletConfig,
    PodSpec,
    ProcessInfo,
    RuntimeConfig,
)
from .paths import (
    container_cgroup_path,
    detect_driver,
    ids_match,
    normalize,
    parse_path,
    pod_cgroup_path,
)

STATUS_OK = "ok"
STATUS_MISPLACED = "misplaced"
STATUS_MISSING = "missing"

QOS_RANK = {"BestEffort": 0, "Burstable": 1, "Guaranteed": 2}


@dataclass
class ContainerFinding:
    pod_uid: str
    pod_name: str
    qos: str
    container_id: str
    container_name: str
    expected_path: str
    actual_path: Optional[str]
    status: str
    limits: Dict[str, str]
    limits_enforced: bool
    actual_membership: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "podUid": self.pod_uid,
            "podName": self.pod_name,
            "qos": self.qos,
            "containerId": self.container_id,
            "containerName": self.container_name,
            "expectedPath": self.expected_path,
            "actualPath": self.actual_path,
            "status": self.status,
            "limits": self.limits,
            "limitsEnforced": self.limits_enforced,
            "actualMembership": self.actual_membership,
        }


@dataclass
class OrphanCgroup:
    path: str
    kind: str
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {"path": self.path, "kind": self.kind, "reason": self.reason}


@dataclass
class RepairStep:
    order: int
    action: str
    target: str
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order,
            "action": self.action,
            "target": self.target,
            "reason": self.reason,
        }


@dataclass
class Report:
    driver_mismatch: bool
    runtime_recovered: bool
    containers: List[ContainerFinding] = field(default_factory=list)
    orphan_cgroups: List[OrphanCgroup] = field(default_factory=list)
    dual_stack: List[Dict[str, str]] = field(default_factory=list)
    limit_errors: List[Dict[str, Any]] = field(default_factory=list)
    repair_plan: List[RepairStep] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "driverMismatch": self.driver_mismatch,
            "runtimeRecovered": self.runtime_recovered,
            "containers": [c.to_dict() for c in self.containers],
            "orphanCgroups": [o.to_dict() for o in self.orphan_cgroups],
            "dualStack": self.dual_stack,
            "limitErrors": self.limit_errors,
            "repairPlan": [s.to_dict() for s in self.repair_plan],
            "summary": {
                "containersTotal": len(self.containers),
                "containersOk": sum(1 for c in self.containers if c.status == STATUS_OK),
                "containersMisplaced": sum(
                    1 for c in self.containers if c.status == STATUS_MISPLACED
                ),
                "containersMissing": sum(
                    1 for c in self.containers if c.status == STATUS_MISSING
                ),
                "orphanCgroups": len(self.orphan_cgroups),
                "limitErrors": len(self.limit_errors),
            },
        }


class Reconciler:
    def __init__(self, kubelet_config: KubeletConfig, runtime_config: RuntimeConfig):
        self.kubelet = kubelet_config
        self.runtime = runtime_config

    def reconcile(
        self,
        pods: Sequence[PodSpec],
        processes: Sequence[ProcessInfo],
        observed_cgroups: Sequence[str] = (),
        events: Sequence[Event] = (),
    ) -> Report:
        driver_mismatch = self.kubelet.cgroup_driver != self.runtime.cgroup_driver
        deleted_pods, restarted_containers, recovery_time = self._read_events(events)
        runtime_recovered = (
            recovery_time is not None
            and self.runtime.cgroup_driver == self.kubelet.cgroup_driver
        )

        report = Report(
            driver_mismatch=driver_mismatch,
            runtime_recovered=runtime_recovered,
        )
        report.containers = self._check_containers(pods, processes)
        report.limit_errors = self._limit_errors(report.containers)
        report.orphan_cgroups = self._find_orphans(
            pods, processes, observed_cgroups, deleted_pods, restarted_containers
        )
        report.dual_stack = self._find_dual_stack(pods, observed_cgroups)
        report.repair_plan = self._build_repair_plan(
            pods, report, runtime_recovered
        )
        return report

    @staticmethod
    def _read_events(events: Sequence[Event]):
        deleted_pods: Dict[str, float] = {}
        restarted_containers: Dict[str, float] = {}
        recovery_time: Optional[float] = None
        for event in events:
            if event.type == "pod_deleted" and event.pod_uid:
                deleted_pods[event.pod_uid] = event.time
            elif event.type == "container_restarted":
                old_id = event.data.get("oldContainerId") or event.container_id
                if old_id:
                    restarted_containers[old_id] = event.time
            elif event.type == "runtime_restarted":
                recovery_time = event.time
        return deleted_pods, restarted_containers, recovery_time

    def _expected_container_path(self, pod: PodSpec, container: ContainerSpec) -> str:
        if pod.cgroup_path:
            base = normalize(pod.cgroup_path)
            if self.kubelet.cgroup_driver == "systemd":
                from .paths import RUNTIME_PREFIXES

                prefix = RUNTIME_PREFIXES.get(self.runtime.name, "cri-containerd-")
                return "{0}/{1}{2}.scope".format(base, prefix, container.id)
            return "{0}/{1}".format(base, container.id)
        return container_cgroup_path(
            self.kubelet.cgroup_driver,
            pod.qos,
            pod.uid,
            container.id,
            self.runtime.name,
        )

    def _check_containers(
        self, pods: Sequence[PodSpec], processes: Sequence[ProcessInfo]
    ) -> List[ContainerFinding]:
        proc_by_id = {p.container_id: p for p in processes}
        findings: List[ContainerFinding] = []
        for pod in pods:
            for container in pod.containers:
                expected = self._expected_container_path(pod, container)
                proc = proc_by_id.get(container.id)
                if proc is None:
                    proc = self._match_process_by_path(container, processes)
                if proc is None:
                    findings.append(
                        ContainerFinding(
                            pod_uid=pod.uid,
                            pod_name=pod.name,
                            qos=pod.qos,
                            container_id=container.id,
                            container_name=container.name,
                            expected_path=expected,
                            actual_path=None,
                            status=STATUS_MISSING,
                            limits=container.limits,
                            limits_enforced=False,
                        )
                    )
                    continue
                actual = proc.cgroup_path
                ok = normalize(actual) == normalize(expected)
                parsed = parse_path(actual)
                membership = {
                    "driver": parsed.driver,
                    "qos": parsed.qos,
                    "podUid": parsed.pod_uid,
                    "podUidMatches": parsed.pod_uid == pod.uid,
                }
                findings.append(
                    ContainerFinding(
                        pod_uid=pod.uid,
                        pod_name=pod.name,
                        qos=pod.qos,
                        container_id=container.id,
                        container_name=container.name,
                        expected_path=expected,
                        actual_path=actual,
                        status=STATUS_OK if ok else STATUS_MISPLACED,
                        limits=container.limits,
                        limits_enforced=ok,
                        actual_membership=membership,
                    )
                )
        return findings

    @staticmethod
    def _match_process_by_path(
        container: ContainerSpec, processes: Sequence[ProcessInfo]
    ) -> Optional[ProcessInfo]:
        for proc in processes:
            parsed = parse_path(proc.cgroup_path)
            if ids_match(parsed.container_token, container.id):
                return proc
        return None

    @staticmethod
    def _limit_errors(findings: Sequence[ContainerFinding]) -> List[Dict[str, Any]]:
        errors = []
        for finding in findings:
            if finding.status == STATUS_OK:
                continue
            if finding.status == STATUS_MISPLACED:
                reason = (
                    "kubelet writes limits to {0} but the process lives in {1}; "
                    "limits are not enforced"
                ).format(finding.expected_path, finding.actual_path)
            else:
                reason = "container has no running process; limits not applied"
            errors.append(
                {
                    "podUid": finding.pod_uid,
                    "podName": finding.pod_name,
                    "containerId": finding.container_id,
                    "expectedPath": finding.expected_path,
                    "actualPath": finding.actual_path,
                    "limits": finding.limits,
                    "reason": reason,
                }
            )
        return errors

    def _find_orphans(
        self,
        pods: Sequence[PodSpec],
        processes: Sequence[ProcessInfo],
        observed_cgroups: Sequence[str],
        deleted_pods: Dict[str, float],
        restarted_containers: Dict[str, float],
    ) -> List[OrphanCgroup]:
        live_uids = {p.uid for p in pods}
        live_containers: Dict[str, str] = {}
        for pod in pods:
            for container in pod.containers:
                live_containers[container.id] = self._expected_container_path(
                    pod, container
                )
        live_paths = {normalize(p) for p in live_containers.values()}
        live_paths.update(
            normalize(pod_cgroup_path(self.kubelet.cgroup_driver, p.qos, p.uid))
            for p in pods
        )
        actual_paths = {normalize(p.cgroup_path) for p in processes}

        orphans: List[OrphanCgroup] = []
        for raw in observed_cgroups:
            path = normalize(raw)
            if path in live_paths or path in actual_paths:
                continue
            parsed = parse_path(path)
            if parsed.pod_uid is None and parsed.container_token is None:
                continue
            if parsed.pod_uid and parsed.pod_uid not in live_uids:
                if parsed.pod_uid in deleted_pods:
                    reason = "pod was deleted at t={0} but its cgroup remains".format(
                        deleted_pods[parsed.pod_uid]
                    )
                else:
                    reason = "cgroup belongs to a pod that no longer exists"
                kind = "stale-pod" if parsed.is_pod_level else "stale-pod-container"
                orphans.append(OrphanCgroup(path=path, kind=kind, reason=reason))
                continue
            if parsed.container_token:
                owner = self._owner_of(parsed.container_token, live_containers)
                if owner is None:
                    if parsed.container_token in restarted_containers or any(
                        ids_match(parsed.container_token, old)
                        for old in restarted_containers
                    ):
                        reason = "container was restarted; old cgroup was never cleaned"
                    else:
                        reason = "cgroup references an unknown container"
                    orphans.append(
                        OrphanCgroup(path=path, kind="stale-container", reason=reason)
                    )
                elif path != normalize(live_containers[owner]):
                    orphans.append(
                        OrphanCgroup(
                            path=path,
                            kind="duplicate",
                            reason=(
                                "leftover {0}-style cgroup for a live container "
                                "(dual-stack residue)"
                            ).format(detect_driver(path)),
                        )
                    )
            elif parsed.pod_uid in live_uids and path not in live_paths:
                orphans.append(
                    OrphanCgroup(
                        path=path,
                        kind="duplicate",
                        reason="leftover {0}-style pod cgroup (dual-stack residue)".format(
                            detect_driver(path)
                        ),
                    )
                )
        return orphans

    @staticmethod
    def _owner_of(token: str, live_containers: Dict[str, str]) -> Optional[str]:
        for container_id in live_containers:
            if ids_match(token, container_id):
                return container_id
        return None

    @staticmethod
    def _find_dual_stack(
        pods: Sequence[PodSpec], observed_cgroups: Sequence[str]
    ) -> List[Dict[str, str]]:
        styles: Dict[str, Dict[str, str]] = {}
        live_ids = {c.id for p in pods for c in p.containers}
        for raw in observed_cgroups:
            parsed = parse_path(raw)
            if not parsed.container_token:
                continue
            for container_id in live_ids:
                if ids_match(parsed.container_token, container_id):
                    entry = styles.setdefault(container_id, {})
                    entry[parsed.driver] = normalize(raw)
        result = []
        for container_id, paths in sorted(styles.items()):
            if "systemd" in paths and "cgroupfs" in paths:
                result.append(
                    {
                        "containerId": container_id,
                        "systemdPath": paths["systemd"],
                        "cgroupfsPath": paths["cgroupfs"],
                    }
                )
        return result

    def _build_repair_plan(
        self,
        pods: Sequence[PodSpec],
        report: Report,
        runtime_recovered: bool,
    ) -> List[RepairStep]:
        steps: List[RepairStep] = []
        order = 1
        if report.driver_mismatch:
            steps.append(
                RepairStep(
                    order=order,
                    action="align-runtime-driver",
                    target=self.runtime.name,
                    reason=(
                        "runtime uses cgroupDriver={0} but kubelet uses {1}; "
                        "set the runtime to {1} first (root cause)"
                    ).format(self.runtime.cgroup_driver, self.kubelet.cgroup_driver),
                )
            )
            order += 1
            steps.append(
                RepairStep(
                    order=order,
                    action="restart-runtime",
                    target=self.runtime.name,
                    reason="apply the corrected cgroup driver configuration",
                )
            )
            order += 1

        broken_pods: Dict[str, PodSpec] = {}
        for finding in report.containers:
            if finding.status != STATUS_OK:
                broken_pods[finding.pod_uid] = next(
                    p for p in pods if p.uid == finding.pod_uid
                )
        for pod in sorted(
            broken_pods.values(),
            key=lambda p: (QOS_RANK.get(p.qos, 1), p.name, p.uid),
        ):
            if runtime_recovered:
                reason = (
                    "pod started before the runtime recovered; its containers still "
                    "sit in the old cgroup hierarchy, recreate it"
                )
            else:
                reason = (
                    "containers are not in the cgroup kubelet manages; recreate the "
                    "pod after the driver is aligned so limits take effect"
                )
            steps.append(
                RepairStep(
                    order=order,
                    action="recreate-pod",
                    target=pod.name or pod.uid,
                    reason=reason,
                )
            )
            order += 1

        if report.orphan_cgroups:
            steps.append(
                RepairStep(
                    order=order,
                    action="cleanup-orphan-cgroups",
                    target=", ".join(o.path for o in report.orphan_cgroups),
                    reason=(
                        "remove orphan cgroups only after their processes have "
                        "exited and affected pods are recreated"
                    ),
                )
            )
        return steps
