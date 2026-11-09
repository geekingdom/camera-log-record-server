"""公告请求与响应合同；Markdown正文只保存源文本，不在服务端执行。"""

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator

from camera_logs.common.response_models import StrictResponseModel

SHANGHAI = ZoneInfo("Asia/Shanghai")


class AnnouncementInput(BaseModel):
    """草稿编辑和定时发布配置；发布时间为空表示草稿。"""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200, description="公告标题，去除首尾空白，最多200字符。")
    body: str = Field(
        min_length=1,
        max_length=1_000_000,
        description="公告Markdown正文，支持图片链接与Mermaid代码块，最多1000000字符。",
    )
    publishAt: datetime | None = Field(
        default=None,
        json_schema_extra={"example": "2026-11-09T12:00:00+08:00"},
        description="计划发布时间；可携带时区，省略时按Asia/Shanghai北京时间解释；空值保存为草稿，到达此时刻后所有用户可见。",
    )

    @field_validator("title", "body")
    @classmethod
    def nonempty(cls, value):
        """拒绝仅含空白的标题和正文。"""
        if not value.strip():
            raise ValueError("内容不能为空")
        return value.strip()

    @field_validator("publishAt")
    @classmethod
    def zoned(cls, value):
        """统一全站 API 的无时区上海墙钟输入，存储为带偏移的绝对时刻。"""
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=SHANGHAI)
        return value


class AnnouncementImageUpload(BaseModel):
    """管理员上传的栅格公告图片；data 是不带 data URL 前缀的标准 Base64。"""

    model_config = ConfigDict(extra="forbid")
    data: str = Field(
        min_length=4,
        max_length=1_398_104,
        description="图片二进制的标准 Base64 字符串，不含 data URL 前缀；解码后最大1048576字节。",
    )
    mime: Literal["image/png", "image/jpeg", "image/gif", "image/webp"] = Field(
        description="图片声明 MIME 类型；服务端必须与 PNG、JPEG、GIF 或 WebP 二进制签名一致，不支持 SVG。"
    )


class AnnouncementImage(StrictResponseModel):
    """图片上传后的公开引用；原始字节仅由图片读取接口返回。"""

    id: str = Field(description="公告图片唯一标识。")
    url: str = Field(description="可直接写入公告 Markdown 图片链接的本站认证路径。")
    mime: Literal["image/png", "image/jpeg", "image/gif", "image/webp"] = Field(
        description="经服务端二进制签名校验后的图片 MIME 类型。"
    )
    size: int = Field(ge=1, le=1_048_576, description="图片解码后的二进制字节数，最大1048576字节。")


class AnnouncementEdit(AnnouncementInput):
    version: int = Field(ge=1, description="编辑时读取的公告版本；不匹配返回409，防止覆盖他人更新。")


class AnnouncementSummary(StrictResponseModel):
    """列表传输的固定大小公告摘要；正文只能由详情接口单独取得。"""

    id: str = Field(description="公告唯一标识。")
    title: str = Field(description="公告标题。")
    publishAt: datetime | None = Field(description="生效发布时间；空值表示草稿。")
    createdAt: datetime = Field(description="公告创建时刻。")
    updatedAt: datetime = Field(description="公告最后编辑时刻。")
    createdBy: str = Field(description="公告创建管理员标识。")
    version: int = Field(description="公告内容版本，从1开始递增。")
    state: Literal["DRAFT", "SCHEDULED", "PUBLISHED"] = Field(description="草稿、等待定时发布或已发布状态。")
    acknowledged: bool = Field(description="当前用户是否已标记本公告已知；同一公告编辑不重复弹出。")


class Announcement(AnnouncementSummary):
    """单条公告完整正文；不用于历史列表投影。"""

    body: str = Field(description="公告Markdown源正文；前端以安全渲染器展示。")


class AnnouncementPage(StrictResponseModel):
    items: list[AnnouncementSummary] = Field(
        description="按发布时间及创建时间倒序排列的当前页公告摘要，不含正文。"
    )
    total: int = Field(description="符合条件的公告总数。")
    page: int = Field(description="当前页码，从1开始。")
    pageSize: int = Field(description="每页最大公告数。")


class LatestAnnouncement(StrictResponseModel):
    item: Announcement | None = Field(
        description="最新已发布公告；不存在时为空。已知时也不回退到更旧未读公告。"
    )
