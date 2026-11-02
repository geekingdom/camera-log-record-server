import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

describe("节点写入并发配置界面", () => {
  it("将自动上限和手动显式并发都限制在后端契约的 1 至 1000", () => {
    const component = readFileSync(new URL("./NodePerformancePolicy.vue", import.meta.url), "utf8");
    expect(component).toContain(':min="1" :max="1000"');
    expect(component).toContain("手动模式使用以下明确参数");
  });
});
