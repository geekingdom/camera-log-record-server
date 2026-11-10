"""手册图片路径、二进制签名和 HTML 公开内容的安全转换。"""

from base64 import b64decode
from binascii import Error as Base64Error
from html import escape
from html.parser import HTMLParser
from urllib.parse import quote, unquote

from fastapi import HTTPException

MAX_ASSET_SIZE = 1024 * 1024


def normalize_asset_path(value: str) -> str:
    """验证相对资源路径，解码后仍拒绝路径穿越和平台分隔符混淆。"""
    decoded = value
    for _ in range(3):
        next_value = unquote(decoded)
        if next_value == decoded:
            break
        decoded = next_value
    if not value or value.startswith(("/", "\\")) or "\\" in decoded:
        raise ValueError("图片路径必须是安全的相对路径")
    parts = decoded.split("/")
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError("图片路径不能包含空、当前或上级目录片段")
    return decoded


def decode_asset(value: str, mime: str) -> bytes:
    """解码并核验图片大小和签名，不相信客户端声明的 MIME。"""
    try:
        payload = b64decode(value, validate=True)
    except (Base64Error, ValueError) as error:
        raise ValueError("图片数据必须是标准 Base64") from error
    if not payload or len(payload) > MAX_ASSET_SIZE:
        raise ValueError("单张图片原始数据必须为1至1048576字节")
    signatures = {
        "image/png": b"\x89PNG\r\n\x1a\n",
        "image/jpeg": b"\xff\xd8\xff",
        "image/gif": (b"GIF87a", b"GIF89a"),
        "image/webp": b"RIFF",
    }
    expected = signatures[mime]
    valid = payload.startswith(expected) if isinstance(expected, bytes) else any(payload.startswith(item) for item in expected)
    if mime == "image/webp":
        valid = valid and len(payload) >= 12 and payload[8:12] == b"WEBP"
    if not valid:
        raise ValueError("图片 MIME 类型与二进制签名不匹配")
    return payload


def asset_url(identifier: str, path: str) -> str:
    """生成仅编码路径内容的本站资源 URL，保留目录分隔符。"""
    return f"/api/v1/manuals/{quote(identifier, safe='')}/assets/{quote(path, safe='/')}"


class _PublicHtml(HTMLParser):
    """移除任意源 base，并在解析后插入受控的本站相对资源基准。"""

    def __init__(self, base: str):
        super().__init__(convert_charrefs=False)
        self.base, self.parts = base, []

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "base":
            self.parts.append(self.get_starttag_text())

    def handle_startendtag(self, tag, attrs):
        if tag.lower() != "base":
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag.lower() != "base":
            self.parts.append(f"</{tag}>")

    def handle_data(self, data): self.parts.append(data)
    def handle_entityref(self, name): self.parts.append(f"&{name};")
    def handle_charref(self, name): self.parts.append(f"&#{name};")
    def handle_comment(self, data): self.parts.append(f"<!--{data}-->")
    def handle_decl(self, decl): self.parts.append(f"<!{decl}>")
    def handle_pi(self, data): self.parts.append(f"<?{data}>")

    def output(self):
        return f'<base href="{escape(self.base, quote=True)}">' + "".join(self.parts)


def public_html(body: str, identifier: str) -> str:
    """以解析器去除原始 base 后添加可信资源根；脚本由响应 CSP 沙箱禁止。"""
    parser = _PublicHtml(asset_url(identifier, ""))
    parser.feed(body)
    parser.close()
    return parser.output()


def not_found():
    """统一隐藏草稿与不存在手册，避免公开枚举。"""
    raise HTTPException(404, "手册不存在或尚未发布")
