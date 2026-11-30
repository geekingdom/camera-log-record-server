import { describe, expect, it } from "vitest";
import { archiveDiagnostics } from "./nodeArchiveDiagnostics";

describe("节点归档诊断", () => {
  it("分别呈现排队和执行中的数量及最长时长", () => {
    expect(archiveDiagnostics({ pendingJobs: 5, waitingJobs: 3, runningJobs: 2, oldestWaitingSeconds: 12.6, oldestRunningSeconds: 45.2 }))
      .toBe("归档：排队 3 个，最长 13 秒；执行中 2 个，最长 45 秒");
  });

  it("优先显示 Worker 合并后的磁盘等待字段", () => {
    expect(archiveDiagnostics({ pendingJobs: 109, diskPendingJobs: 108, waitingJobs: 108, runningJobs: 1,
      oldestWaitingSeconds: 650, oldestRunningSeconds: 12 }))
      .toBe("归档：排队 108 个，最长 650 秒；执行中 1 个，最长 12 秒");
  });

  it("将收据或完整性错误明确显示为恢复受阻，不冒充普通排队", () => {
    expect(archiveDiagnostics({ pendingJobs: 4, waitingJobs: 1, runningJobs: 1,
      recoveryBlockedJobs: 2, recoveryError: "收据完整性校验失败" }))
      .toBe("归档：恢复受阻 2 个：收据完整性校验失败；排队 1 个；执行中 1 个");
  });

  it("存在受阻目标时不将总 pending 的最老年龄归因给普通排队", () => {
    expect(archiveDiagnostics({ pendingJobs: 2, waitingJobs: 1, oldestSeconds: 600,
      oldestWaitingSeconds: 600, recoveryBlockedJobs: 1, recoveryError: "收据结构无效" }))
      .toBe("归档：恢复受阻 1 个：收据结构无效；排队 1 个");
  });

  it("兼容旧 Worker 的总数和总等待时长", () => {
    expect(archiveDiagnostics({ pendingJobs: 4, oldestSeconds: 18.4 }))
      .toBe("归档：未完成 4 个，最长 18 秒（旧节点未区分排队与执行）");
  });

  it("没有排队或执行任务时不渲染诊断", () => {
    expect(archiveDiagnostics({ pendingJobs: 0 })).toBeUndefined();
  });
});
