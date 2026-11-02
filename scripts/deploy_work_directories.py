"""解析 Worker 可选工作目录，并选择对应的 Compose 挂载覆盖文件。"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

WORK_DIRECTORIES = {
    "ARCHIVE_SCRATCH_ROOT": "worker-archive-scratch.yml",
    "ARCHIVE_SPOOL_ROOT": "worker-archive-spool.yml",
    "DOWNLOAD_TEMP_ROOT": "worker-download-temp.yml",
    "DOWNLOAD_OUTPUT_ROOT": "worker-download-output.yml",
}
_SAFE_PATH = re.compile(r"/[A-Za-z0-9_./-]+")
_ENVIRONMENT = re.compile(r"(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)[ \t]*=(.*)")


def read_environment(path: Path) -> dict[str, str]:
    """只解析本功能需要的 dotenv 字面量，不执行配置中的任何文本。"""
    values: dict[str, str] = {}
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _ENVIRONMENT.fullmatch(line)
        if not match:
            raise ValueError(f"部署配置第{number}行格式无效")
        key, value = match.groups()
        if key in values:
            raise ValueError(f"部署配置第{number}行键重复")
        if len(value) >= 2 and value[:1] == value[-1:] and value[:1] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def configured_directories(environment: Path) -> dict[str, Path]:
    """读取并校验非空目录，避免 Docker 隐式创建或挂载错误的宿主机位置。"""
    values = read_environment(environment)
    configured: dict[str, Path] = {}
    for key in WORK_DIRECTORIES:
        value = values.get(key, "").strip()
        if not value:
            continue
        path = Path(value)
        if not path.is_absolute() or path == Path("/") or ".." in path.parts or not _SAFE_PATH.fullmatch(value):
            raise ValueError(f"{key} 必须是无空格的非根绝对路径")
        configured[key] = path
    if (configured.get("DOWNLOAD_TEMP_ROOT") and configured.get("DOWNLOAD_OUTPUT_ROOT")
            and configured["DOWNLOAD_TEMP_ROOT"] == configured["DOWNLOAD_OUTPUT_ROOT"]):
        raise ValueError("DOWNLOAD_TEMP_ROOT 不能与 DOWNLOAD_OUTPUT_ROOT 相同")
    return configured


def selected_overrides(environment: Path, deploy_directory: Path) -> list[Path]:
    """仅为非空绝对路径选择挂载文件，空值保持原有 LOG_ROOT 下的目录布局。"""
    selected: list[Path] = []
    for key in configured_directories(environment):
        filename = WORK_DIRECTORIES[key]
        selected.append(deploy_directory / filename)
    return selected


def main() -> int:
    """输出需要合并的覆盖文件，一行一个路径，避免输出环境值或任何凭据。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--deploy-directory", type=Path, required=True)
    parser.add_argument("--directories", action="store_true", help="输出非空目录，不输出配置或凭据")
    args = parser.parse_args()
    paths = configured_directories(args.env_file).values() if args.directories else selected_overrides(args.env_file, args.deploy_directory)
    for path in paths:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
