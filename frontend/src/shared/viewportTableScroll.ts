// 长表格继续由页面纵向滚动，仅移动 Element Plus 原有横向滚动条，保留表头和固定列同步。
import type { ObjectDirective } from "vue";

const bindings = new WeakMap<HTMLElement, { refresh: () => void; dispose: () => void }>();

/** 表体伸出可视区时让横条停靠在屏幕下沿，表尾进入视口后回到原位。 */
export const vViewportTableScroll: ObjectDirective<HTMLElement> = {
  mounted(table) {
    const body = table.querySelector<HTMLElement>(".el-table__body-wrapper .el-scrollbar");
    const wrap = body?.querySelector<HTMLElement>(".el-scrollbar__wrap");
    const bar = body?.querySelector<HTMLElement>(".el-scrollbar__bar.is-horizontal");
    if (!body || !wrap || !bar) return;

    const viewport = window.visualViewport;
    let frame = 0;
    const refresh = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const bounds = body.getBoundingClientRect();
        const top = viewport?.offsetTop ?? 0;
        const bottom = top + (viewport?.height ?? window.innerHeight);
        const visible = Math.min(bounds.bottom, bottom) - Math.max(bounds.top, top);
        // 只在表体露出足够空间时上移，避免遮住表头或在空列表上留下可点击的轨道。
        const overflow = wrap.scrollWidth > wrap.clientWidth + 1;
        const lift = overflow && visible >= 32 ? Math.max(0, bounds.bottom - bottom) : 0;
        bar.classList.toggle("viewport-table-track", overflow);
        bar.style.transform = lift ? `translateY(-${Math.ceil(lift)}px)` : "";
      });
    };

    const observer = new ResizeObserver(refresh);
    // 分页、展开筛选条件、侧栏伸缩及列宽变化都可能改变表体的位置或尺寸。
    for (const target of [document.body, body, wrap.firstElementChild]) {
      if (target) observer.observe(target);
    }
    window.addEventListener("scroll", refresh, { passive: true });
    window.addEventListener("resize", refresh);
    viewport?.addEventListener("resize", refresh);
    viewport?.addEventListener("scroll", refresh);
    bindings.set(table, {
      refresh,
      dispose() {
        observer.disconnect();
        window.removeEventListener("scroll", refresh);
        window.removeEventListener("resize", refresh);
        viewport?.removeEventListener("resize", refresh);
        viewport?.removeEventListener("scroll", refresh);
        cancelAnimationFrame(frame);
      },
    });
    refresh();
  },
  updated(table) {
    bindings.get(table)?.refresh();
  },
  beforeUnmount(table) {
    bindings.get(table)?.dispose();
    bindings.delete(table);
  },
};
