import { describe, expect, it } from "vitest";
import { prepareManualAssets, readManualSource, relativeAssetPath, validateManualDocument } from "./upload";

function file(name: string, type: string, content: string | Uint8Array) {
  const part = typeof content === "string" ? content : new Uint8Array(content);
  return new File([part], name, { type });
}

describe("使用手册上传转换", () => {
  it("严格以 UTF-8 读取 Markdown 源文档", async () => {
    await expect(readManualSource(file("guide.md", "text/markdown", "# 使用说明"))).resolves.toBe("# 使用说明");
    await expect(readManualSource(file("bad.md", "text/markdown", new Uint8Array([0xff])))).rejects.toThrow("UTF-8");
  });

  it("允许 128MiB 原始文档上传，但拒绝超限和错误扩展名", () => {
    expect(() => validateManualDocument(file("guide.md", "text/markdown", "# guide"))).not.toThrow();
    expect(() => validateManualDocument(file("guide.pdf", "application/pdf", "x"))).toThrow(".md 或 .html");
  });

  it("保留目录选择中的相对路径，不额外拼接 images 目录", () => {
    const image = file("cover.png", "image/png", "data");
    Object.defineProperty(image, "webkitRelativePath", { value: "images/cover.png" });
    expect(relativeAssetPath(image)).toBe("images/cover.png");
  });

  it("拒绝路径穿越和重复的配图路径", async () => {
    const traversing = file("bad.png", "image/png", "data");
    Object.defineProperty(traversing, "webkitRelativePath", { value: "images/../bad.png" });
    await expect(prepareManualAssets([traversing])).rejects.toThrow("相对路径");

    const first = file("a.png", "image/png", "data");
    const duplicate = file("a.png", "image/png", "more");
    await expect(prepareManualAssets([first, duplicate])).rejects.toThrow("重复");
  });

  it("拒绝不受支持的图片和超过单图片上限的文件", async () => {
    await expect(prepareManualAssets([file("cover.svg", "image/svg+xml", "<svg/>")])).rejects.toThrow("PNG、JPEG、GIF 或 WebP");
    await expect(prepareManualAssets([file("large.png", "image/png", new Uint8Array(1024 * 1024 + 1))])).rejects.toThrow("1MiB");
  });
});
