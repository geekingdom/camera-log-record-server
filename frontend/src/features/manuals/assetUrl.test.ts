import { describe, expect, it } from "vitest";
import { resolveManualAssetUrl } from "./assetUrl";

describe("手册图片地址", () => {
  it("将相对路径限制在当前手册 assets 下并编码路径段", () => {
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "images/安装 图.png?raw=1")).toBe("/api/v1/manuals/a/assets/images/%E5%AE%89%E8%A3%85%20%E5%9B%BE.png?raw=1");
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "images/already%20encoded.png")).toBe("/api/v1/manuals/a/assets/images/already%20encoded.png");
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "../secret.png")).toBe("");
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "images/../secret.png")).toBe("");
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "./images/cover.png")).toBe("/api/v1/manuals/a/assets/images/cover.png");
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "%2e%2e/secret.png")).toBe("");
    expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", "images%2f..%2fsecret.png")).toBe("");
  });

  it("保留外链、站内绝对路径和内嵌图片", () => {
    for (const source of ["https://example.test/image.png", "/images/cover.png", "data:image/png;base64,AA=="]) {
      expect(resolveManualAssetUrl("/api/v1/manuals/a/assets", source)).toBe(source);
    }
  });
});
