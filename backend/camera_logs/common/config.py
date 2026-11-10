"""集中声明服务环境变量及其安全默认值。"""

import re
import socket
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_NODE_CAPACITY = 100
MAX_NODE_CAPACITY = 10_000
DEFAULT_CLUSTER_CAPACITY = 500
MAX_CLUSTER_CAPACITY = 10_000


class Settings(BaseSettings):
    """从 `.env` 与进程环境读取 API、节点、存储和保留策略配置。"""
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator(
        "node_capacity", "cluster_capacity", "retention_days",
        "authentication_record_retention_days", "audit_record_retention_days",
        "runtime_event_retention_days", mode="before",
    )
    @classmethod
    def parse_integer_environment(cls, value):
        """部署环境只能传文本；先解析十进制整数，再保留严格类型与范围校验。

        不使用宽松int转换吞掉布尔值或小数，JSON平台设置仍由独立请求模型校验。
        """
        if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
            return int(value.strip())
        return value

    mongo_uri: str = "mongodb://127.0.0.1:27019/?directConnection=true"
    database_name: str = "camera_logs"
    bootstrap_token: str = ""
    admin_username: str = "admin"
    # 用户指定的首次管理员口令；仅初始化空库，既有账号不会被覆盖。
    admin_password: str = "asdf!234"
    session_seconds: int = Field(default=28800, ge=300, le=604800)
    session_cookie_secure: bool = False
    encryption_key: str = ""
    internal_token: str = ""
    node_id: str = socket.gethostname()
    node_url: str = "http://127.0.0.1:8001"
    # 独立节点部署可自定义监听地址/端口；node_url 仍是后端实际访问的公布地址。
    node_bind_ip: str = "0.0.0.0"
    node_port: int = Field(default=8001, ge=1, le=65535)
    # Docker Worker 读取宿主 CPU、内存和网络统计的只读 proc 根目录；原生部署保持空值。
    host_proc_root: Path | None = None
    log_root: Path = Path("data/logs")
    # 部署器传入 API 容器/进程中的持久卷根；未提供时兼容旧日志根同级布局。
    api_data_root: Path | None = None

    @property
    def manual_storage_root(self) -> Path:
        """手册正文与配图固定保存在 API 日志根的同级持久目录。

        不引入单独的手册环境变量，避免独立 Worker 获得不需要的文件系统权限；
        部署器传入既有 ``API_DATA_ROOT`` 时优先使用它，未传入则兼容
        ``LOG_ROOT`` 同级的旧布局。
        """
        return (self.api_data_root or self.log_root.parent) / "manuals"

    @property
    def announcement_storage_root(self) -> Path:
        """公告配图固定保存在 API 持久根的专用目录。"""
        return (self.api_data_root or self.log_root.parent) / "announcements"
    # 空值保留历史布局；spool 是持久恢复数据，不能当作普通临时缓存清空。
    archive_scratch_root: Path | None = None
    archive_spool_root: Path | None = None
    download_temp_root: Path | None = None
    download_output_root: Path | None = None

    @field_validator("api_data_root", "archive_scratch_root", "archive_spool_root", "download_temp_root", "download_output_root", mode="before")
    @classmethod
    def empty_work_directory(cls, value):
        """可选目录的空环境文本表示回退，避免 Path('') 落到进程当前目录。"""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def validate_download_work_directories(self):
        """临时和成品作业使用相同ID子目录，根目录重合会让收尾误删成品。"""
        output = self.download_output_root or self.log_root / "exports"
        temporary = self.download_temp_root or self.log_root / "exports" / ".tmp"
        if output.resolve() == temporary.resolve():
            raise ValueError("下载临时目录与输出目录不能相同")
        return self

    # 海康 SSH coredump 的 NFS 总挂载目录；Worker 部署时应配置为宿主机绝对路径。
    nfs_root: Path = Path("/srv/camera-logs/nfs-coredump")
    # 设备可达的宿主机 IP，不能使用 Docker 服务名或容器内回环地址。
    nfs_server_ip: str = ""
    # NFS coredump 扫描/冻结独立于采集会话；接收源文件默认不自动删除。
    # 十秒轮询及时发现设备子目录文件；稳定判定独立于设备端 mtime 时钟。
    coredump_scan_interval_seconds: int = Field(default=5, ge=1, le=3600)
    coredump_scan_max_files: int = Field(default=500, ge=1, le=10000)
    coredump_snapshot_max_bytes: int = Field(default=20_000_000_000, ge=1)
    coredump_snapshot_quota_bytes: int = Field(default=100_000_000_000, ge=1)
    coredump_export_max_bytes: int = Field(default=20_000_000_000, ge=1)
    coredump_export_quota_bytes: int = Field(default=100_000_000_000, ge=1)
    # 仅冻结快照和导出产物的保留时间；绝不按此删除设备直接写入的 NFS 原文件。
    coredump_retention_hours: int = Field(default=24, ge=1, le=168)
    known_hosts: str = ""
    ssh_verify_host_key: bool = False
    node_capacity: int = Field(default=DEFAULT_NODE_CAPACITY, ge=1, le=MAX_NODE_CAPACITY, strict=True)
    # 0 保留为停用调度的开发/维护开关；平台持久化配置仍要求正整数。
    cluster_capacity: int = Field(default=DEFAULT_CLUSTER_CAPACITY, ge=0, le=MAX_CLUSTER_CAPACITY, strict=True)
    retention_days: int = Field(default=7, ge=1, le=3650, strict=True)
    # 认证历史默认90天并通过TTL清理；审计/运行事件的配置仅供预览计划使用。
    # 这些策略不影响设备日志正文和 coredump 源文件。
    authentication_record_retention_days: int = Field(default=90, ge=0, le=3650, strict=True)
    audit_record_retention_days: int = Field(default=0, ge=0, le=3650, strict=True)
    runtime_event_retention_days: int = Field(default=0, ge=0, le=3650, strict=True)
    start_background: bool = True
    psh_mode: str = "disabled"
    psh_serial_character_interval: float = Field(default=.1, ge=0, le=1)
    psh_mock_password_file: Path | None = None
    # 公开服务地址不是凭据；私有代理可通过环境变量覆盖，认证标识始终外置。
    psh_token_url: str = "https://hicode-auth-hz.hikvision.com/oauth/token"
    psh_api_url: str = "https://itapi.hikvision.com/api/"
    psh_client_id: str = ""
    psh_client_secret: str = ""
    psh_api_key: str = ""
    psh_user_name: str = ""
    psh_request_timeout_seconds: float = Field(default=4, gt=0, le=30)
    psh_total_timeout_seconds: float = Field(default=9, gt=0, le=120)

    @model_validator(mode="after")
    def validate_psh_timeouts(self):
        """总超时必须覆盖至少一次远端请求，避免部署配置在运行时自相矛盾。"""
        if self.psh_total_timeout_seconds < self.psh_request_timeout_seconds:
            raise ValueError("PSH 总超时不能小于单请求超时")
        return self

    # ES检索副本默认关闭；采集进程不创建ES连接，独立indexer读取持久化日志。
    elasticsearch_url: str = ''
    elasticsearch_api_key: str = ''
    elasticsearch_verify_tls: bool = True
    elasticsearch_index: str = Field(default='camera-logs-v1', pattern=r'^[a-z][a-z0-9_-]{0,80}$')
    elasticsearch_timeout_seconds: float = Field(default=5, gt=0, le=30)
    elasticsearch_retention_days: int = Field(default=7, ge=1, le=3650)
    elasticsearch_batch_chunks: int = Field(default=32, ge=1, le=128)
    elasticsearch_poll_seconds: float = Field(default=30, ge=1, le=3600)
    elasticsearch_file_pause_seconds: float = Field(default=.1, ge=0, le=60)
    elasticsearch_checkpoint_path: Path = Path('data/indexer/checkpoints.sqlite')
    elasticsearch_read_mib_per_second: int = Field(default=8, ge=1, le=200)
