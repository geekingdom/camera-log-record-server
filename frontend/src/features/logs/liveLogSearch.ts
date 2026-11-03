// 实时查找使用不可变显示快照，避免每个接收节拍重复清理 ANSI 并扫描完整缓存。
import { stripTerminalControls } from "../../shared/terminalDisplay";
import { findTextMatches } from "./logText";

export interface LiveLogSearchMatch { line: number; start: number; }

export class LiveLogSearch {
  private snapshot: string[] = [];
  private query = "";
  private cursor = 0;
  readonly matches: LiveLogSearchMatch[] = [];
  readonly limit: number;

  constructor(limit = 1000) { this.limit = limit; }

  /** 新查询只复制当前显示行；后续接收仍写入 buffer，关闭查找时再恢复最新视图。 */
  begin(lines: string[], query: string) {
    this.snapshot = lines.slice();
    this.query = query;
    this.cursor = 0;
    this.matches.splice(0);
  }

  get pending() { return Boolean(this.query) && this.cursor < this.snapshot.length && this.matches.length < this.limit; }
  get truncated() { return this.matches.length >= this.limit; }

  /** 单次只处理有限行数；调用方可在空闲帧继续，不能把接收节拍变成全量搜索。 */
  scan(maxLines: number) {
    if (!this.query) return false;
    const end = Math.min(this.snapshot.length, this.cursor + maxLines);
    for (; this.cursor < end && this.matches.length < this.limit; this.cursor += 1) {
      for (const match of findTextMatches(stripTerminalControls(this.snapshot[this.cursor]), this.query, this.limit - this.matches.length)) {
        this.matches.push({ line: this.cursor, start: match.start });
        if (this.matches.length >= this.limit) break;
      }
    }
    return this.pending;
  }
}
