"""平台手册 API 的输入、输出和大小边界合同。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from camera_logs.common.response_models import StrictResponseModel

ManualFormat = Literal["markdown", "html"]
ImageMime = Literal["image/png", "image/jpeg", "image/gif", "image/webp"]


class ManualAssetInput(BaseModel):
    """管理员一次保存的单个相对路径图片，data 为标准 Base64。"""

    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=512, description="相对图片路径；允许子目录、中文和空格，不允许绝对路径、反斜杠或穿越片段。")
    mime: ImageMime = Field(description="图片 MIME 类型，必须与 PNG、JPEG、GIF 或 WebP 文件签名匹配。")
    data: str = Field(min_length=4, max_length=1_398_104, description="不含 data URL 前缀的标准 Base64 图片二进制，解码后最多1048576字节。")


class ManualAsset(StrictResponseModel):
    """公开详情的图片元数据，不携带二进制数据。"""

    path: str = Field(description="手册内相对图片路径。")
    mime: ImageMime = Field(description="经签名校验后的图片 MIME 类型。")
    size: int = Field(ge=1, le=1_048_576, description="图片原始字节数，最大1048576字节。")
    url: str = Field(description="公开图片读取地址；仅所属手册发布后可用。")


class ManualAdminAsset(ManualAsset):
    """管理员详情的图片元数据和 Base64 源数据，便于完整替换保存。"""

    data: str = Field(description="图片原始字节的标准 Base64；仅管理员详情返回。")


class ManualInput(BaseModel):
    """创建或替换一份手册的完整源文档与图片清单。"""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200, description="手册标题；服务端去除首尾空白，最多200字符。")
    format: ManualFormat = Field(description="正文格式：markdown 为 Markdown 源文，html 为 HTML 源文。")
    filename: str = Field(min_length=1, max_length=255, description="原始上传或编辑文件名，仅用于展示和下载语义，不含目录。")
    body: str | None = Field(default=None, max_length=1_000_000, description="在线编辑的手册源正文，最多1000000字符；服务端原样保存，不去除正文首尾空白。")
    uploadId: str | None = Field(default=None, min_length=1, max_length=64, description="已完成原始文件上传的唯一标识；与 body 二选一，上传文件最大128MiB。")
    published: bool = Field(description="是否已发布；false 为仅管理员可见草稿。")
    assets: list[ManualAssetInput] = Field(default_factory=list, max_length=64, description="正文关联的内嵌图片；单图最多1MiB，总计最多8MiB。")

    @field_validator("title", "filename")
    @classmethod
    def trimmed_text(cls, value):
        """标题和文件名不得仅为空白；正文特意保持原始内容。"""
        result = value.strip()
        if not result:
            raise ValueError("内容不能为空")
        return result

    @model_validator(mode="after")
    def bounded_payload(self):
        """在进入事务前约束单文档 BSON 风险，避免超过 MongoDB 16MiB 上限。"""
        from camera_logs.manuals.safety import decode_asset, normalize_asset_path

        seen, total = set(), 0
        for asset in self.assets:
            asset.path = normalize_asset_path(asset.path)
            if asset.path in seen:
                raise ValueError("图片路径不能重复")
            seen.add(asset.path)
            total += len(decode_asset(asset.data, asset.mime))
        if total > 8 * 1024 * 1024:
            raise ValueError("图片原始数据总大小不能超过8MiB")
        if self.body is not None and len(self.body.encode("utf-8")) + total > 12 * 1024 * 1024:
            raise ValueError("本次手册原始数据总大小不能超过12MiB")
        if (self.body is None) == (self.uploadId is None):
            raise ValueError("body 和 uploadId 必须且只能提供一个")
        return self


class ManualEdit(ManualInput):
    """完整替换时携带读取版本，避免覆盖并发管理员的编辑。"""

    version: int = Field(ge=1, description="读取时取得的手册版本；与当前版本不一致时返回409。")


class ManualSummary(StrictResponseModel):
    """列表固定大小摘要，严禁正文或图片二进制进入分页查询。"""

    id: str = Field(description="手册唯一标识。")
    title: str = Field(description="手册标题。")
    format: ManualFormat = Field(description="源正文格式。")
    filename: str = Field(description="原始文件名。")
    published: bool = Field(description="是否已发布。")
    createdAt: object = Field(description="创建时间。")
    updatedAt: object = Field(description="最后更新时间。")
    version: int = Field(description="版本号，从1开始递增。")
    source: Literal["markdown", "upload"] = Field(description="正文保存来源；markdown 为在线编辑，upload 为原始上传文件。")
    size: int = Field(ge=1, description="原始正文的 UTF-8 字节数。")
    contentUrl: str = Field(description="原始 Markdown 或 HTML 内容读取地址。")


class ManualDetail(ManualSummary):
    """公开手册完整详情；assets 不含 Base64 数据。"""

    body: str | None = Field(description="在线编辑正文；上传源文件为 null，读取 contentUrl 获取原始内容。")
    assets: list[ManualAsset] = Field(description="图片元数据与公开读取地址。")


class ManualAdminDetail(ManualSummary):
    """管理员完整详情，草稿也可读取且图片附带 Base64 源数据。"""

    body: str | None = Field(description="在线编辑正文；上传源文件为 null。")
    uploadId: str | None = Field(description="当前绑定的上传源文件标识；仅管理员可见，在线正文为 null。")
    assets: list[ManualAdminAsset] = Field(description="图片元数据和 Base64 源数据。")


class ManualPage(StrictResponseModel):
    """手册分页结果。"""

    items: list[ManualSummary] = Field(description="当前页摘要，不含正文和图片。")
    total: int = Field(description="符合过滤条件的总数。")
    page: int = Field(description="页码，从1开始。")
    pageSize: int = Field(description="每页数量。")


class ManualUpload(StrictResponseModel):
    """完成的临时原始文档上传，创建/更新手册时以 uploadId 引用。"""

    id: str = Field(description="上传唯一标识，24小时内未绑定会自动过期。")
    filename: str = Field(description="上传文件名。")
    format: ManualFormat = Field(description="由文件扩展名识别的 Markdown 或 HTML 格式。")
    size: int = Field(ge=1, le=134_217_728, description="原始文件字节数，最大134217728字节。")
