/** 任务列表生命周期操作的状态矩阵测试。 */
import { describe, expect, it } from "vitest";

import type { Task } from "../../shared/types";
import { applicableTaskActions, availableTaskActions } from "./taskActions";

function task(overrides: Partial<Task>): Task {
  return {
    id: "task-1",
    resourceId: "resource-1",
    resourceSharedUserIds: [],
    name: "测试任务",
    protocol: "SSH",
    initialCommands: [],
    scheduledCommands: [],
    ...overrides,
  };
}

describe("availableTaskActions", () => {
  it("已软删除任务不能继续采集或重新启动", () => {
    for (const status of ["STOPPED", "COLLECTING", "PAUSED", "BLOCKED"]) {
      expect(availableTaskActions(task({ status, desiredState: "RUNNING", deletedAt: "2026-10-20T10:00:00+08:00" }))).toEqual([]);
    }
  });
  it("采集中的串口任务只显示停止", () => {
    expect(availableTaskActions(task({
      protocol: "TELNET_SERIAL", status: "COLLECTING", desiredState: "RUNNING",
    }))).toEqual(["stop"]);
  });

  it("采集中的 SSH 和 Telnet 设备任务显示暂停和停止，不显示重复启动", () => {
    expect(availableTaskActions(task({ status: "COLLECTING", desiredState: "RUNNING" })))
      .toEqual(["pause", "stop"]);
    expect(availableTaskActions(task({ protocol: "TELNET_DEVICE", status: "COLLECTING", desiredState: "RUNNING" })))
      .toEqual(["pause", "stop"]);
  });

  it("已暂停的 SSH 任务显示继续和停止", () => {
    expect(availableTaskActions(task({ status: "PAUSED", desiredState: "PAUSED" })))
      .toEqual(["resume", "stop"]);
  });

  it("暂停意图已改变时不重复显示继续或停止", () => {
    expect(availableTaskActions(task({ status: "PAUSED", desiredState: "RUNNING" }))).toEqual([]);
    expect(availableTaskActions(task({ status: "PAUSED", desiredState: "STOPPED" }))).toEqual([]);
  });

  it("已停止任务显示启动，过渡状态不显示重复操作", () => {
    expect(availableTaskActions(task({ status: "STOPPED", desiredState: "STOPPED" })))
      .toEqual(["start"]);
    expect(availableTaskActions(task({ status: "PAUSING", desiredState: "PAUSED" })))
      .toEqual([]);
    expect(availableTaskActions(task({ status: "STOPPING", desiredState: "STOPPED" })))
      .toEqual([]);
  });

  it("安全释放后无归属的停止任务显示重新调度和停止", () => {
    expect(availableTaskActions(task({ status: "STOPPED", desiredState: "RUNNING", nodeId: null })))
      .toEqual(["reschedule", "stop"]);
    expect(availableTaskActions(task({ status: "STOPPED", desiredState: "RUNNING", nodeId: "node-a" })))
      .toEqual([]);
  });

  it("等待调度和连接中的任务只允许撤销运行意图", () => {
    expect(availableTaskActions(task({ status: "PENDING", desiredState: "RUNNING" })))
      .toEqual(["stop"]);
    expect(availableTaskActions(task({ status: "CONNECTING", desiredState: "RUNNING" })))
      .toEqual(["stop"]);
    expect(availableTaskActions(task({ status: "RECONNECTING", desiredState: "RUNNING" })))
      .toEqual(["stop"]);
  });

  it("等待设备认证的暂停继续允许撤销为暂停或停止", () => {
    expect(availableTaskActions(task({ status: "WAITING_DEVICE", desiredState: "RUNNING" })))
      .toEqual(["pause", "stop"]);
  });

  it("Telnet 串口不显示暂停，Telnet 设备暂停后允许继续", () => {
    expect(availableTaskActions(task({
      protocol: "TELNET_SERIAL", status: "COLLECTING", desiredState: "RUNNING",
    }))).toEqual(["stop"]);
    expect(availableTaskActions(task({
      protocol: "TELNET_DEVICE", status: "PAUSED", desiredState: "PAUSED",
    }))).toEqual(["resume", "stop"]);
    expect(availableTaskActions(task({ status: "ERROR", desiredState: "STOPPED", nodeId: undefined })))
      .toEqual(["start"]);
    expect(availableTaskActions(task({ status: "ERROR", desiredState: "STOPPED", nodeId: "node-a" })))
      .toEqual([]);
  });

  it("隔离等待任务允许重新启动或停止，批量停止沿用同一状态矩阵", () => {
    const blocked = task({ status: "BLOCKED", desiredState: "RUNNING" });
    expect(availableTaskActions(blocked)).toEqual(["restart", "stop"]);
    expect(applicableTaskActions([blocked], "restart").applicable).toEqual([blocked]);
    expect(applicableTaskActions([blocked], "stop").applicable).toEqual([blocked]);
  });
});

describe("applicableTaskActions", () => {
  it("仅保留当前生命周期可操作且资源未删除的任务，并报告跳过数量", () => {
    const result = applicableTaskActions([
      task({ id: "start", status: "STOPPED", desiredState: "STOPPED" }),
      task({ id: "pause", status: "COLLECTING", desiredState: "RUNNING" }),
      task({ id: "deleted", status: "STOPPED", desiredState: "STOPPED", resourceDeleted: true }),
      task({ id: "transition", status: "PAUSING", desiredState: "PAUSED" }),
    ], "start");

    expect(result.applicable.map(item => item.id)).toEqual(["start"]);
    expect(result.skipped.map(item => item.id)).toEqual(["pause", "deleted", "transition"]);
  });
});
