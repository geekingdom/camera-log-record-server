/** 任务列表实际状态文案必须区分用户停止与安全释放后的等待调度。 */
import { describe, expect, it } from "vitest";

import type { Task } from "../../shared/types";
import { taskRuntimeStatusHint, taskRuntimeStatusLabel } from "./taskStatus";

function snapshot(overrides: Pick<Task, "status" | "desiredState" | "nodeId">): Pick<Task, "status" | "desiredState" | "nodeId"> {
  return overrides;
}

describe("taskRuntimeStatusLabel", () => {
  it("将无归属且仍期望运行的停止状态展示为等待调度及通用排查提示", () => {
    const task = snapshot({ status: "STOPPED", desiredState: "RUNNING", nodeId: null });
    expect(taskRuntimeStatusLabel(task)).toBe("等待调度");
    expect(taskRuntimeStatusHint(task)).toBe("暂无可用节点时，请检查节点准入、资源路由、容量和 NFS 能力。");
  });

  it("不将人工停止或仍有节点归属的状态误显示为等待调度", () => {
    expect(taskRuntimeStatusLabel(snapshot({ status: "STOPPED", desiredState: "STOPPED", nodeId: null }))).toBe("已停止");
    expect(taskRuntimeStatusHint(snapshot({ status: "STOPPED", desiredState: "RUNNING", nodeId: "node-a" }))).toBeUndefined();
  });

  it("已进入 PENDING 但尚未归属节点时继续保留等待调度排查提示", () => {
    expect(taskRuntimeStatusHint(snapshot({ status: "PENDING", desiredState: "RUNNING", nodeId: null })))
      .toBe("暂无可用节点时，请检查节点准入、资源路由、容量和 NFS 能力。");
  });
});
