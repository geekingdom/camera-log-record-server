import { describe, expect, it } from "vitest";
import { downloadPreparationProgress } from "./downloadProgress";

describe("downloadPreparationProgress", () => {
  it.each([
    [0, "收集来源"], [19, "收集来源"],
    [20, "固定归档来源"], [24, "固定归档来源"],
    [25, "校验归档完整性"], [29, "校验归档完整性"],
    [30, "生成小时包"], [84, "生成小时包"],
    [85, "发布单包或写入 ZIP"], [98, "发布单包或写入 ZIP"],
    [100, "制品准备完成"],
  ])("按后端 DOWNLOAD 进度 %s 显示 %s", (progress, phase) => {
    expect(downloadPreparationProgress(progress)).toEqual({ percentage: progress, phase });
  });

  it("兼容 99% 收尾，并且不为异常数值伪造进度条百分比", () => {
    expect(downloadPreparationProgress()).toEqual({ phase: "等待后端报告制品准备进度" });
    expect(downloadPreparationProgress(99)).toEqual({ percentage: 99, phase: "正在完成制品准备" });
    expect(downloadPreparationProgress(101)).toEqual({ phase: "后端报告的进度值无效（101%）" });
  });

  it("失败、取消和过期只显示终态及服务端最后数值，不伪装为准备中", () => {
    expect(downloadPreparationProgress(47, "FAILED")).toEqual({ percentage: 47, phase: "作业失败（服务端最后报告 47%）" });
    expect(downloadPreparationProgress(20, "CANCELLED")).toEqual({ percentage: 20, phase: "作业已取消（服务端最后报告 20%）" });
    expect(downloadPreparationProgress(undefined, "EXPIRED")).toEqual({ phase: "作业已过期，未收到有效的最终进度" });
  });
});
