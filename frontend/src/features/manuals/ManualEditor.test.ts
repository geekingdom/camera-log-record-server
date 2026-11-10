import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const component = readFileSync(new URL("./ManualEditor.vue", import.meta.url), "utf8");

describe("使用手册编辑器合同", () => {
  it("配图目录通过浏览器相对路径上传，不人为追加 images 目录", () => {
    expect(component).toContain("webkitdirectory directory multiple");
    expect(component).toContain("保留原有相对路径");
    expect(component).toContain("不会重复拼接目录");
  });

  it("HTML 不提供在线正文输入，仅 Markdown 草稿可编辑", () => {
    expect(component).toContain("format === 'markdown' && !sourceUploadId");
    expect(component).toContain("HTML 不支持在线文本编辑");
  });

  it("原始文档先上传，保存请求仅传 uploadId 而不序列化大正文", () => {
    expect(component).toContain("await adminManualApi.upload(file, uploadController.signal)");
    expect(component).toContain("uploadId: sourceUploadId.value");
    expect(component).toContain("body: sourceUploadId.value ? null : body.value");
  });
});
