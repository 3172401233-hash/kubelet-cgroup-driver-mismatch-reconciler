import unittest

from cgroup_reconciler import reconcile_snapshot
from cgroup_reconciler.paths import (
    container_cgroup_path,
    detect_driver,
    parse_path,
    pod_cgroup_path,
)

POD_UID = "1111-2222-3333"


def systemd_container_path(uid, cid, qos="burstable"):
    return container_cgroup_path("systemd", qos, uid, cid, "containerd")


def cgroupfs_container_path(uid, cid, qos="burstable"):
    return container_cgroup_path("cgroupfs", qos, uid, cid, "containerd")


def make_snapshot(**overrides):
    snapshot = {
        "kubeletConfig": {"cgroupDriver": "systemd"},
        "runtimeConfig": {"name": "containerd", "cgroupDriver": "systemd"},
        "pods": [],
        "processes": [],
        "observedCgroups": [],
        "events": [],
    }
    snapshot.update(overrides)
    return snapshot


def make_pod(uid=POD_UID, name="web", qos="Burstable", containers=None):
    if containers is None:
        containers = [
            {"id": "abc123", "name": "app", "limits": {"cpu": "500m", "memory": "128Mi"}}
        ]
    return {"uid": uid, "name": name, "qos": qos, "containers": containers}


class PathTranslationTest(unittest.TestCase):
    def test_systemd_pod_path_escapes_uid(self):
        path = pod_cgroup_path("systemd", "Burstable", POD_UID)
        self.assertEqual(
            path,
            "kubepods.slice/kubepods-burstable.slice/"
            "kubepods-burstable-pod1111_2222_3333.slice",
        )

    def test_cgroupfs_pod_path(self):
        self.assertEqual(
            pod_cgroup_path("cgroupfs", "BestEffort", POD_UID),
            "kubepods/besteffort/pod1111-2222-3333",
        )
        self.assertEqual(
            pod_cgroup_path("cgroupfs", "Guaranteed", POD_UID),
            "kubepods/pod1111-2222-3333",
        )

    def test_parse_roundtrip_systemd(self):
        path = systemd_container_path(POD_UID, "abc123")
        parsed = parse_path(path)
        self.assertEqual(parsed.driver, "systemd")
        self.assertEqual(parsed.qos, "Burstable")
        self.assertEqual(parsed.pod_uid, POD_UID)
        self.assertEqual(parsed.container_token, "abc123")

    def test_parse_roundtrip_cgroupfs(self):
        path = cgroupfs_container_path(POD_UID, "abc123")
        parsed = parse_path(path)
        self.assertEqual(parsed.driver, "cgroupfs")
        self.assertEqual(parsed.pod_uid, POD_UID)
        self.assertEqual(parsed.container_token, "abc123")

    def test_detect_driver(self):
        self.assertEqual(detect_driver("kubepods.slice/x.scope"), "systemd")
        self.assertEqual(detect_driver("kubepods/burstable/pod1/c"), "cgroupfs")


class DriverMismatchTest(unittest.TestCase):
    """kubelet=systemd, runtime=cgroupfs: kubelet cannot find the cgroups."""

    def test_limits_not_enforced_and_repair_order(self):
        pod = make_pod(
            containers=[
                {"id": "abc123", "name": "app",
                 "limits": {"cpu": "500m", "memory": "128Mi"}},
                {"id": "def456", "name": "sidecar",
                 "limits": {"cpu": "250m"}},
            ]
        )
        snapshot = make_snapshot(
            runtimeConfig={"name": "containerd", "cgroupDriver": "cgroupfs"},
            pods=[pod],
            processes=[
                {"pid": 1001, "containerId": "abc123", "podUid": POD_UID,
                 "cgroup": cgroupfs_container_path(POD_UID, "abc123")},
                {"pid": 1002, "containerId": "def456", "podUid": POD_UID,
                 "cgroup": cgroupfs_container_path(POD_UID, "def456")},
            ],
        )
        report = reconcile_snapshot(snapshot)

        self.assertTrue(report["driverMismatch"])
        self.assertEqual(report["summary"]["containersMisplaced"], 2)
        self.assertEqual(report["summary"]["containersOk"], 0)
        self.assertEqual(len(report["limitErrors"]), 2)
        for container in report["containers"]:
            self.assertFalse(container["limitsEnforced"])
            self.assertEqual(container["actualMembership"]["driver"], "cgroupfs")
            self.assertTrue(container["actualMembership"]["podUidMatches"])

        actions = [step["action"] for step in report["repairPlan"]]
        self.assertEqual(actions[0], "align-runtime-driver")
        self.assertEqual(actions[1], "restart-runtime")
        self.assertEqual(actions[2], "recreate-pod")

    def test_matching_driver_is_ok(self):
        snapshot = make_snapshot(
            pods=[make_pod()],
            processes=[
                {"pid": 1001, "containerId": "abc123", "podUid": POD_UID,
                 "cgroup": systemd_container_path(POD_UID, "abc123")},
            ],
        )
        report = reconcile_snapshot(snapshot)
        self.assertFalse(report["driverMismatch"])
        self.assertEqual(report["summary"]["containersOk"], 1)
        self.assertEqual(report["limitErrors"], [])
        self.assertEqual(report["repairPlan"], [])


class PodRebuildTest(unittest.TestCase):
    """Pod deleted and recreated with a new UID; old cgroup is orphaned."""

    def test_old_pod_cgroup_is_orphan(self):
        old_uid = "old-0000-uid"
        new_uid = "new-1111-uid"
        snapshot = make_snapshot(
            pods=[make_pod(uid=new_uid)],
            processes=[
                {"pid": 2001, "containerId": "abc123", "podUid": new_uid,
                 "cgroup": systemd_container_path(new_uid, "abc123")},
            ],
            observedCgroups=[
                pod_cgroup_path("systemd", "Burstable", old_uid),
                systemd_container_path(old_uid, "dead999"),
                systemd_container_path(new_uid, "abc123"),
            ],
            events=[
                {"type": "pod_deleted", "podUid": old_uid, "time": 50},
                {"type": "pod_started", "podUid": new_uid, "time": 60},
            ],
        )
        report = reconcile_snapshot(snapshot)

        self.assertEqual(report["summary"]["containersOk"], 1)
        orphan_paths = {o["path"] for o in report["orphanCgroups"]}
        self.assertIn(pod_cgroup_path("systemd", "Burstable", old_uid), orphan_paths)
        self.assertIn(systemd_container_path(old_uid, "dead999"), orphan_paths)
        kinds = {o["kind"] for o in report["orphanCgroups"]}
        self.assertIn("stale-pod", kinds)
        self.assertIn("stale-pod-container", kinds)

        actions = [step["action"] for step in report["repairPlan"]]
        self.assertEqual(actions, ["cleanup-orphan-cgroups"])


class RuntimeRecoveryTest(unittest.TestCase):
    """Runtime restarted with the fixed driver; only pre-recovery pods are stale."""

    def test_partial_recovery(self):
        stale_uid = "aaaa-0000"
        fresh_uid = "bbbb-0000"
        snapshot = make_snapshot(
            pods=[
                make_pod(uid=stale_uid, name="old-pod",
                         containers=[{"id": "stale01", "name": "app",
                                      "limits": {"cpu": "1"}}]),
                make_pod(uid=fresh_uid, name="new-pod",
                         containers=[{"id": "fresh01", "name": "app",
                                      "limits": {"cpu": "1"}}]),
            ],
            processes=[
                {"pid": 3001, "containerId": "stale01", "podUid": stale_uid,
                 "cgroup": cgroupfs_container_path(stale_uid, "stale01")},
                {"pid": 3002, "containerId": "fresh01", "podUid": fresh_uid,
                 "cgroup": systemd_container_path(fresh_uid, "fresh01")},
            ],
            events=[
                {"type": "pod_started", "podUid": stale_uid, "time": 1},
                {"type": "runtime_restarted", "time": 10,
                 "cgroupDriver": "systemd"},
                {"type": "pod_started", "podUid": fresh_uid, "time": 11},
            ],
        )
        report = reconcile_snapshot(snapshot)

        self.assertFalse(report["driverMismatch"])
        self.assertTrue(report["runtimeRecovered"])
        by_id = {c["containerId"]: c for c in report["containers"]}
        self.assertEqual(by_id["stale01"]["status"], "misplaced")
        self.assertEqual(by_id["fresh01"]["status"], "ok")
        self.assertEqual(len(report["limitErrors"]), 1)

        plan = report["repairPlan"]
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]["action"], "recreate-pod")
        self.assertEqual(plan[0]["target"], "old-pod")


class ContainerRestartTest(unittest.TestCase):
    """A restarted container leaves its previous cgroup behind."""

    def test_old_container_cgroup_is_orphan(self):
        snapshot = make_snapshot(
            pods=[make_pod(containers=[{"id": "new001", "name": "app",
                                        "limits": {"cpu": "500m"}}])],
            processes=[
                {"pid": 4001, "containerId": "new001", "podUid": POD_UID,
                 "cgroup": systemd_container_path(POD_UID, "new001")},
            ],
            observedCgroups=[
                systemd_container_path(POD_UID, "new001"),
                systemd_container_path(POD_UID, "old001"),
            ],
            events=[
                {"type": "container_restarted", "podUid": POD_UID, "time": 20,
                 "oldContainerId": "old001", "containerId": "new001"},
            ],
        )
        report = reconcile_snapshot(snapshot)

        self.assertEqual(report["summary"]["containersOk"], 1)
        orphans = report["orphanCgroups"]
        self.assertEqual(len(orphans), 1)
        self.assertEqual(orphans[0]["kind"], "stale-container")
        self.assertIn("old001", orphans[0]["path"])
        self.assertIn("restarted", orphans[0]["reason"])


class DualStackTest(unittest.TestCase):
    """Both systemd slice and cgroupfs dir exist for the same container."""

    def test_dual_stack_detected_and_residue_orphaned(self):
        snapshot = make_snapshot(
            pods=[make_pod()],
            processes=[
                {"pid": 5001, "containerId": "abc123", "podUid": POD_UID,
                 "cgroup": systemd_container_path(POD_UID, "abc123")},
            ],
            observedCgroups=[
                systemd_container_path(POD_UID, "abc123"),
                cgroupfs_container_path(POD_UID, "abc123"),
            ],
        )
        report = reconcile_snapshot(snapshot)

        self.assertEqual(report["summary"]["containersOk"], 1)
        self.assertEqual(len(report["dualStack"]), 1)
        entry = report["dualStack"][0]
        self.assertEqual(entry["containerId"], "abc123")
        self.assertIn(".scope", entry["systemdPath"])
        self.assertNotIn(".scope", entry["cgroupfsPath"])

        duplicates = [o for o in report["orphanCgroups"] if o["kind"] == "duplicate"]
        self.assertEqual(len(duplicates), 1)
        self.assertEqual(
            duplicates[0]["path"], cgroupfs_container_path(POD_UID, "abc123")
        )


class PartialContainersTest(unittest.TestCase):
    """Only some containers of a pod have running processes."""

    def test_missing_container_reported(self):
        snapshot = make_snapshot(
            pods=[make_pod(containers=[
                {"id": "run001", "name": "app", "limits": {"cpu": "500m"}},
                {"id": "gone01", "name": "sidecar", "limits": {"cpu": "100m"}},
            ])],
            processes=[
                {"pid": 6001, "containerId": "run001", "podUid": POD_UID,
                 "cgroup": systemd_container_path(POD_UID, "run001")},
            ],
        )
        report = reconcile_snapshot(snapshot)

        by_id = {c["containerId"]: c for c in report["containers"]}
        self.assertEqual(by_id["run001"]["status"], "ok")
        self.assertEqual(by_id["gone01"]["status"], "missing")
        self.assertIsNone(by_id["gone01"]["actualPath"])
        self.assertFalse(by_id["gone01"]["limitsEnforced"])
        self.assertEqual(report["summary"]["containersMissing"], 1)
        self.assertEqual(len(report["limitErrors"]), 1)

        actions = [step["action"] for step in report["repairPlan"]]
        self.assertEqual(actions, ["recreate-pod"])


class RepairOrderTest(unittest.TestCase):
    """Full repair order: driver fix, runtime restart, pod recreate (QoS order),
    orphan cleanup last."""

    def test_repair_plan_ordering(self):
        snapshot = make_snapshot(
            runtimeConfig={"name": "containerd", "cgroupDriver": "cgroupfs"},
            pods=[
                make_pod(uid="guar-0001", name="critical", qos="Guaranteed",
                         containers=[{"id": "g1", "name": "app",
                                      "limits": {"cpu": "2"}}]),
                make_pod(uid="best-0001", name="batch", qos="BestEffort",
                         containers=[{"id": "b1", "name": "app", "limits": {}}]),
            ],
            processes=[
                {"pid": 7001, "containerId": "g1", "podUid": "guar-0001",
                 "cgroup": cgroupfs_container_path("guar-0001", "g1", "guaranteed")},
                {"pid": 7002, "containerId": "b1", "podUid": "best-0001",
                 "cgroup": cgroupfs_container_path("best-0001", "b1", "besteffort")},
            ],
            observedCgroups=[
                systemd_container_path("dead-0001", "zzz"),
            ],
        )
        report = reconcile_snapshot(snapshot)

        actions = [step["action"] for step in report["repairPlan"]]
        self.assertEqual(
            actions,
            [
                "align-runtime-driver",
                "restart-runtime",
                "recreate-pod",
                "recreate-pod",
                "cleanup-orphan-cgroups",
            ],
        )
        recreate_targets = [
            step["target"]
            for step in report["repairPlan"]
            if step["action"] == "recreate-pod"
        ]
        self.assertEqual(recreate_targets, ["batch", "critical"])
        orders = [step["order"] for step in report["repairPlan"]]
        self.assertEqual(orders, sorted(orders))


if __name__ == "__main__":
    unittest.main()
