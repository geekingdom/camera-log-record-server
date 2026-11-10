// 手册资源地址保持服务端路径语义：只有相对图片落到当前手册的公开 assets 端点。

/**
 * 为 Markdown 相对图片建立公开资源地址。绝对 URL、站内绝对路径和 data URI 保持原样，
 * 以便保留手册允许的外链与内嵌图片；含穿越片段的路径直接拒绝，不能猜测其目标位置。
 */
export function resolveManualAssetUrl(baseUrl: string, source: string): string {
  if (!source || /^(?:[a-z][a-z\d+.-]*:|\/\/|\/)/i.test(source)) return source;
  const path = source.split(/[?#]/, 1)[0] ?? "";
  const suffix = source.slice(path.length);
  try {
    // 先解码一次再编码，避免 file%20name 被错误改写成 file%2520name。
    const segments = path.split("/").map(segment => decodeURIComponent(segment));
    if (!path || segments.some(segment => !segment || segment === ".." || /[\\/]/.test(segment))) return "";
    const normalized = segments.filter(segment => segment !== ".");
    if (!normalized.length) return "";
    return `${baseUrl.replace(/\/$/, "")}/${normalized.map(segment => encodeURIComponent(segment)).join("/")}${suffix}`;
  } catch {
    return "";
  }
}
