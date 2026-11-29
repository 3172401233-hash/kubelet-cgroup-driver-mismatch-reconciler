# kubelet-cgroup-driver-mismatch-reconciler

离线状态对账器：当 kubelet 使用 `systemd` cgroup driver 而容器运行时仍按
`cgroupfs` 创建 cgroup 时，kubelet 找不到它期望的 cgroup，资源限制（cpu /
memory limits）始终不生效。本工具对一份**快照**做对账，计算每个容器的实际
cgroup 归属与限制生效情况，输出孤儿 cgroup、错误限制和修复顺序。

## 不连接节点

本工具**完全离线**：不 SSH、不访问 API server、不读 `/proc` 或
`/sys/fs/cgroup`，不依赖任何集群或节点凭据。所有输入都是一份由你事先采集
好的 JSON 快照（例如从巡检系统、日志或一次性诊断脚本导出），对账结果也只
是分析与修复建议，不会对任何节点执行变更。

## 运行环境

- Python 3.8.2+（仅标准库，无第三方依赖）

## 用法

```bash
python -m cgroup_reconciler snapshot.json   # 输出 JSON 报告
python -m unittest                          # 运行测试
```

也可以在代码中调用：

```python
from cgroup_reconciler import reconcile_snapshot
report = reconcile_snapshot(snapshot_dict)
```

## 输入快照

```json
{
  "kubeletConfig":  {"cgroupDriver": "systemd"},
  "runtimeConfig":  {"name": "containerd", "cgroupDriver": "cgroupfs"},
  "pods": [{
    "uid": "1111-2222", "name": "web", "qos": "Burstable",
    "cgroupPath": "kubepods.slice/.../kubepods-burstable-pod1111_2222.slice",
    "containers": [{"id": "abc123", "name": "app",
                    "limits": {"cpu": "500m", "memory": "128Mi"}}]
  }],
  "processes": [{"pid": 1001, "containerId": "abc123", "podUid": "1111-2222",
                 "cgroup": "kubepods/burstable/pod1111-2222/abc123"}],
  "observedCgroups": ["kubepods/burstable/pod1111-2222/abc123"],
  "events": [
    {"type": "runtime_restarted", "time": 10, "cgroupDriver": "systemd"},
    {"type": "container_restarted", "podUid": "1111-2222", "time": 20,
     "oldContainerId": "old001", "containerId": "abc123"},
    {"type": "pod_deleted", "podUid": "old-pod-uid", "time": 50}
  ]
}
```

- `kubeletConfig` / `runtimeConfig`：双方的 cgroup driver 配置。
- `pods[].qos`：`Guaranteed` / `Burstable` / `BestEffort`，决定期望路径与
  修复顺序；`cgroupPath` 可选，缺省时按 driver + QoS + UID 推导。
- `processes[].cgroup`：容器进程实际所在的 cgroup（如 `/proc/<pid>/cgroup`
  采集值）。
- `observedCgroups`：节点上观测到的 cgroup 路径集合，用于发现孤儿与
  双栈残留。
- `events`：启动 / 重启 / 删除 / 运行时恢复事件，用于解释孤儿成因并判断
  运行时是否已恢复。

## 输出报告

- `containers[]`：每个容器的期望路径、实际路径、状态
  （`ok` / `misplaced` / `missing`）、`actualMembership`（实际归属的
  driver / QoS / Pod UID）以及 `limitsEnforced`。
- `limitErrors[]`：限制未生效的容器及原因（kubelet 写入的 cgroup 与进程
  实际所在 cgroup 不一致）。
- `orphanCgroups[]`：孤儿 cgroup，区分 `stale-pod`（旧 Pod 残留）、
  `stale-container`（容器重启残留）、`duplicate`（双栈残留）。
- `dualStack[]`：同一容器同时存在 systemd slice 与 cgroupfs 目录。
- `repairPlan[]`：有序修复步骤——先对齐 runtime driver（根因），再重启
  runtime，然后按 QoS（BestEffort → Burstable → Guaranteed）重建受影响
  Pod，最后清理孤儿 cgroup。

## 已覆盖的场景

- driver 不一致：kubelet=systemd、runtime=cgroupfs，限制全部未生效。
- Pod 重建：旧 UID 的 cgroup 识别为孤儿，新 Pod 正常。
- 运行时恢复：runtime 修复重启后，仅恢复前创建的 Pod 需要重建。
- 容器重启：旧容器 cgroup 成为孤儿。
- 双栈路径：同一容器的 systemd / cgroupfs 两份 cgroup。
- 部分容器：Pod 内部分容器无进程（`missing`）。

## 目录结构

- `cgroup_reconciler/paths.py`：cgroupfs 与 systemd 路径互转与解析。
- `cgroup_reconciler/models.py`：快照输入模型。
- `cgroup_reconciler/reconciler.py`：对账核心与修复计划。
- `cgroup_reconciler/__main__.py`：CLI 入口。
- `tests/test_reconciler.py`：单元测试。
