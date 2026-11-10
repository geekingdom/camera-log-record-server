// 上传 Markdown 的分页器只保留约 64KiB 的当前渲染页边界，源码按流增量解码后交给它处理。

export const MARKDOWN_PAGE_BYTES = 64 * 1024;
const MAX_MERMAID_BYTES = MARKDOWN_PAGE_BYTES * 2;
const encoder = new TextEncoder();

type Fence = { marker: string; opener: string; mermaid: boolean; openerOffset: number; downgraded: boolean };
const fencePattern = /^ {0,3}(`{3,}|~{3,})(.*)$/;

function fenceFor(line: string, openerOffset: number): Fence | undefined {
  const match = line.match(fencePattern);
  return match ? {
    marker: match[1]![0]!.repeat(match[1]!.length), opener: line,
    mermaid: /(?:^|\s)mermaid\s*$/i.test(match[2] ?? ""), openerOffset, downgraded: false,
  } : undefined;
}

function closesFence(line: string, fence: Fence): boolean {
  const match = line.match(/^ {0,3}(`{3,}|~{3,})\s*$/);
  return Boolean(match && match[1]![0] === fence.marker[0] && match[1]!.length >= fence.marker.length);
}

function prefixWithinBytes(text: string, limit: number): string {
  let low = 1;
  let high = text.length;
  while (low < high) {
    const middle = Math.ceil((low + high) / 2);
    if (encoder.encode(text.slice(0, middle)).byteLength <= limit) low = middle;
    else high = middle - 1;
  }
  if (low < text.length && /[\uD800-\uDBFF]/.test(text[low - 1]!) && /[\uDC00-\uDFFF]/.test(text[low]!)) low -= 1;
  return text.slice(0, Math.max(1, low));
}

/**
 * 只在普通文本行边界分页；代码围栏超过页大小时，为两页补齐闭合和开启围栏。
 * 这避免 Markdown/Mermaid 在页间失去语法上下文，同时不把整份上传文件送入 DOM。
 */
export class MarkdownPageStream {
  private pending = "";
  private current = "";
  private bytes = 0;
  private fence: Fence | undefined;

  push(chunk: string): string[] {
    this.pending += chunk;
    const pages: string[] = [];
    let newline = this.pending.indexOf("\n");
    while (newline >= 0) {
      this.append(this.pending.slice(0, newline + 1), pages);
      this.pending = this.pending.slice(newline + 1);
      newline = this.pending.indexOf("\n");
    }
    // 无换行的异常超长行也不能让 pending 累积到上传文件大小。
    while (encoder.encode(this.pending).byteLength > MARKDOWN_PAGE_BYTES) {
      const part = prefixWithinBytes(this.pending, Math.max(1, MARKDOWN_PAGE_BYTES - this.bytes));
      this.append(part, pages);
      this.pending = this.pending.slice(part.length);
    }
    return pages;
  }

  finish(): string[] {
    const pages: string[] = [];
    if (this.pending) this.append(this.pending, pages);
    this.pending = "";
    if (this.current) pages.push(this.current);
    this.current = "";
    this.bytes = 0;
    return pages;
  }

  private append(line: string, pages: string[]) {
    // 一次读取到的行也可能远大于页大小；先按 UTF-8 安全边界切开，不能先整体拼进 current。
    let remaining = line;
    const available = () => this.fence?.mermaid && !this.fence.downgraded
      ? MAX_MERMAID_BYTES - this.bytes : MARKDOWN_PAGE_BYTES - this.bytes;
    while (encoder.encode(remaining).byteLength > Math.max(1, available())) {
      const part = prefixWithinBytes(remaining, Math.max(1, available()));
      this.appendPart(part, pages);
      remaining = remaining.slice(part.length);
    }
    this.appendPart(remaining, pages);
  }

  private appendPart(line: string, pages: string[]) {
    const openerOffset = this.current.length;
    this.current += line;
    this.bytes += encoder.encode(line).byteLength;
    const withoutNewline = line.replace(/\r?\n$/, "");
    const opening = fenceFor(withoutNewline, openerOffset);
    if (!this.fence && opening) this.fence = opening;
    else if (this.fence && closesFence(withoutNewline, this.fence)) this.fence = undefined;
    if (this.bytes < MARKDOWN_PAGE_BYTES) return;
    // 小型 Mermaid 允许略越过页界，直到完整闭合后再交给严格渲染器；极大图改为源码分页。
    if (this.fence?.mermaid && !this.fence.downgraded && this.bytes < MAX_MERMAID_BYTES) return;
    if (this.fence?.mermaid && !this.fence.downgraded) {
      const fence = this.fence;
      const textOpener = fence.opener.replace(/mermaid/i, "text");
      this.current = `${this.current.slice(0, fence.openerOffset)}> Mermaid 图过大，按源代码分页显示。\n\n${textOpener}${this.current.slice(fence.openerOffset + fence.opener.length)}`;
      this.bytes = encoder.encode(this.current).byteLength;
      fence.opener = textOpener;
      fence.mermaid = false;
      fence.downgraded = true;
    }
    if (!this.fence) {
      pages.push(this.current);
      this.current = "";
      this.bytes = 0;
      return;
    }
    // 长代码块没有自然文本分页点：关闭本页并让下一页以相同语言围栏续读。
    const continued = `\n${this.fence.marker}\n\n> 代码块较长，下一页继续显示。\n`;
    pages.push(this.current + continued);
    this.current = `${this.fence.opener}\n\n> 此代码块从上一页继续。\n`;
    this.bytes = encoder.encode(this.current).byteLength;
  }
}
