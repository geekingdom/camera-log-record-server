import { describe, expect, it } from "vitest";
import { LiveLogSearch } from "./liveLogSearch";

describe("LiveLogSearch", () => {
  it("空查询不扫描，且无命中快照扫描结束后不会重复处理", () => {
    const search = new LiveLogSearch();
    search.begin(Array.from({ length: 1000 }, (_, index) => `\u001b[31mline-${index}\u001b[0m`), "absent");
    expect(search.scan(100)).toBe(true);
    while (search.scan(100)) { /* 扫描固定批次直到完成。 */ }
    expect(search.pending).toBe(false);
    expect(search.matches).toEqual([]);
    expect(search.scan(100)).toBe(false);
    search.begin(["one"], "");
    expect(search.scan(100)).toBe(false);
  });

  it("保留稳定行号，并在多命中时限制结果数", () => {
    const search = new LiveLogSearch(3);
    search.begin(["before", "hit hit", "hit", "after"], "hit");
    while (search.scan(1)) { /* 模拟空闲帧分批扫描。 */ }
    expect(search.matches).toEqual([{ line: 1, start: 0 }, { line: 1, start: 4 }, { line: 2, start: 0 }]);
    expect(search.truncated).toBe(true);
  });
});
