/**
 * 下载制品准备进度的展示合同。
 *
 * 后端 DOWNLOAD 作业的 progress 只描述服务端准备制品，浏览器收到下载响应后的
 * 网络传输不在该数值内。这里保留原始数值和未定义区间，不能用估算值补齐阶段。
 */
export interface DownloadPreparationProgress {
  /** 后端返回且在进度合同范围内的原始百分比；异常值不用于进度条。 */
  percentage?: number;
  /** 基于后端约定区间得出的服务端制品准备阶段。 */
  phase: string;
}

type DownloadTerminalStatus = "FAILED" | "CANCELLED" | "EXPIRED";

function terminalPhase(status: DownloadTerminalStatus, progress?: number): DownloadPreparationProgress {
  const label: Record<DownloadTerminalStatus, string> = {
    FAILED: "作业失败",
    CANCELLED: "作业已取消",
    EXPIRED: "作业已过期",
  };
  if (progress == null || !Number.isInteger(progress) || progress < 0 || progress > 100) {
    return { phase: `${label[status]}，未收到有效的最终进度` };
  }
  return { percentage: progress, phase: `${label[status]}（服务端最后报告 ${progress}%）` };
}

/**
 * 将 DOWNLOAD 的真实进度值映射为制品准备阶段。
 *
 * 99 不属于当前后端定义的任一阶段，必须显式保留为未定义，而非猜测为发布完成。
 */
export function downloadPreparationProgress(progress?: number, status?: string): DownloadPreparationProgress {
  if (status === "FAILED" || status === "CANCELLED" || status === "EXPIRED") return terminalPhase(status, progress);
  if (progress == null) return { phase: "等待后端报告制品准备进度" };
  if (!Number.isInteger(progress) || progress < 0 || progress > 100) {
    return { phase: `后端报告的进度值无效（${progress}%）` };
  }
  if (progress <= 19) return { percentage: progress, phase: "收集来源" };
  if (progress <= 24) return { percentage: progress, phase: "固定归档来源" };
  if (progress <= 29) return { percentage: progress, phase: "校验归档完整性" };
  if (progress <= 84) return { percentage: progress, phase: "生成小时包" };
  if (progress <= 98) return { percentage: progress, phase: "发布单包或写入 ZIP" };
  if (progress === 100) return { percentage: progress, phase: "制品准备完成" };
  return { percentage: progress, phase: "正在完成制品准备" };
}
