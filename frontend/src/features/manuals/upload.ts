// 使用手册本地文件转换：请求前统一执行路径、编码和配额限制，避免错误文件进入编辑状态或服务端。
export const MANUAL_BODY_LIMIT = 1_000_000;
export const MANUAL_IMAGE_LIMIT = 1024 * 1024;
export const MANUAL_IMAGES_LIMIT = 8 * 1024 * 1024;
export const MANUAL_DOCUMENT_LIMIT = 128 * 1024 * 1024;

export type ManualUploadAsset = { path: string; mime: string; data: string; size: number };

/** 浏览器目录选择的 webkitRelativePath 是唯一可信的目录语义；普通单图保留文件名。 */
export function relativeAssetPath(file: File): string {
  const candidate = (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name;
  const path = candidate.replace(/\\/g, "/").replace(/^\.\//, "");
  if (!path || path.startsWith("/") || /^[a-zA-Z]:\//.test(path) || path.split("/").some((part: string) => !part || part === "." || part === "..")) {
    throw new Error("配图必须使用不含穿越片段的相对路径");
  }
  return path;
}

/** 原始文档须严格 UTF-8 解码，禁止浏览器以替换字符悄然改变手册正文。 */
export async function readManualSource(file: File): Promise<string> {
  if (file.size > MANUAL_BODY_LIMIT) throw new Error("仅不超过 1,000,000 字符的 Markdown 可加载到在线编辑器");
  try {
    return new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
  } catch {
    throw new Error("原始文档必须为有效 UTF-8 文本");
  }
}

/** 文档本体通过原始二进制上传，前端只检查 128MiB 边界，绝不将大文件读入内存。 */
export function validateManualDocument(file: File) {
  if (file.size > MANUAL_DOCUMENT_LIMIT) throw new Error("源文档不能超过 128MiB");
  if (!/\.(md|markdown|html?|xhtml)$/i.test(file.name)) throw new Error("仅支持 .md 或 .html 源文档");
}

function base64(bytes: Uint8Array): string {
  let binary = "";
  const size = 0x8000;
  for (let index = 0; index < bytes.length; index += size) binary += String.fromCharCode(...bytes.subarray(index, index + size));
  return btoa(binary);
}

/** 转换配图并在读取前完成每图、总图与路径去重校验。 */
export async function prepareManualAssets(files: Iterable<File>): Promise<ManualUploadAsset[]> {
  const assets: ManualUploadAsset[] = [];
  const paths = new Set<string>();
  let total = 0;
  for (const file of files) {
    const path = relativeAssetPath(file);
    if (!new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]).has(file.type)) throw new Error("配图仅支持 PNG、JPEG、GIF 或 WebP");
    if (file.size > MANUAL_IMAGE_LIMIT) throw new Error("每张配图不能超过 1MiB");
    if (paths.has(path)) throw new Error(`配图路径重复：${path}`);
    total += file.size;
    if (total > MANUAL_IMAGES_LIMIT) throw new Error("配图总大小不能超过 8MiB");
    paths.add(path);
    assets.push({ path, mime: file.type, data: base64(new Uint8Array(await file.arrayBuffer())), size: file.size });
  }
  return assets;
}

/** 保存前检查文档和配图合计限制，以便服务端与前端规则一致。 */
