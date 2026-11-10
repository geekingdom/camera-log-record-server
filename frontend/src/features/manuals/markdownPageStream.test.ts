import { describe, expect, it } from "vitest";
import { MARKDOWN_PAGE_BYTES, MarkdownPageStream } from "./markdownPageStream";

describe("上传 Markdown 流式分页", () => {
  it("跨 UTF-8 字节块解码后仍保留完整中文字符", () => {
    const source = "# 标题\n设备说明\n";
    const bytes = new TextEncoder().encode(source);
    const decoder = new TextDecoder("utf-8", { fatal: true });
    const stream = new MarkdownPageStream();
    const pages = [
      ...stream.push(decoder.decode(bytes.slice(0, 5), { stream: true })),
      ...stream.push(decoder.decode(bytes.slice(5), { stream: true })),
      ...stream.push(decoder.decode()),
      ...stream.finish(),
    ];
    expect(pages.join("")).toBe(source);
  });

  it("长 Mermaid 围栏在页间补齐围栏并保留续读文本", () => {
    const stream = new MarkdownPageStream();
    const content = `\`\`\`mermaid\n${"A-->B\n".repeat(Math.ceil(MARKDOWN_PAGE_BYTES / 2) + 1)}\`\`\`\n`;
    const pages = [...stream.push(content), ...stream.finish()];
    expect(pages.length).toBeGreaterThan(1);
    expect(pages[0]).toContain("代码块较长，下一页继续显示");
    expect(pages[0]).toContain("\n```\n");
    expect(pages[0]).toContain("Mermaid 图过大，按源代码分页显示");
    expect(pages[1]).toContain("```text\n\n> 此代码块从上一页继续");
  });

  it("独立实例不会把已取消或切换手册的残留正文带到下一份文档", () => {
    const cancelled = new MarkdownPageStream();
    cancelled.push("旧手册\n");
    const current = new MarkdownPageStream();
    const pages = [...current.push("新手册\n"), ...current.finish()];
    expect(pages).toEqual(["新手册\n"]);
  });

  it("没有换行的超长文本仍按有界页面输出", () => {
    const stream = new MarkdownPageStream();
    const pages = [...stream.push("甲".repeat(MARKDOWN_PAGE_BYTES)), ...stream.finish()];
    expect(pages.length).toBeGreaterThan(1);
    expect(pages.join("")).toBe("甲".repeat(MARKDOWN_PAGE_BYTES));
  });

  it("短 Mermaid 即使跨页界也保持整个围栏，避免交给渲染器半张图", () => {
    const stream = new MarkdownPageStream();
    const content = `${"前言\n".repeat(15000)}\`\`\`mermaid\nA-->B\n\`\`\`\n`;
    const pages = [...stream.push(content), ...stream.finish()];
    expect(pages.at(-1)).toContain("```mermaid\nA-->B\n```");
    expect(pages.at(-1)).not.toContain("代码块较长，下一页继续显示");
  });

  it("UTF-8 切页不截断 emoji 代理对，且带换行的超长行保持有界", () => {
    const stream = new MarkdownPageStream();
    const pages = [...stream.push(`${"😀".repeat(MARKDOWN_PAGE_BYTES)}\n`), ...stream.finish()];
    expect(pages.length).toBeGreaterThan(1);
    expect(pages.join("")).toBe(`${"😀".repeat(MARKDOWN_PAGE_BYTES)}\n`);
    expect(pages.every(page => !page.includes("\uFFFD"))).toBe(true);
  });
});
