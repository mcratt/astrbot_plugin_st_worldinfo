"""Create a clean AstrBot plugin ZIP from the repository root."""
from __future__ import annotations

import argparse
import os
import re
import stat
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
# 开发期目录：不能进入插件安装包
EXCLUDE_PARTS = {
    "__pycache__",
    ".pytest_cache",
    ".git",
    ".venv",
    "venv",
    "dist",
    # 单点排除：dev/ 下装的是开发文档 + 本机世界书 + 复现脚本，全部不发货。
    # 以前这里是 `testdata` + `docs` 两条，合并成 dev/ 后只需一条。
    "dev",
    "prototype",
    "design",
    "archive",
    ".vscode",
    ".workbuddy",
    # 在仓库根跑 AstrBot 自带 python 会生成这个目录（cmd_config.json +
    # 几个 html 模版）。它不含插件代码，但会被 rglob 一并打进包。
    "data",
}
# 排除判定统一 casefold：Windows 上 ``Docs`` 与 ``docs`` 是同一个目录，
# 按原样比较会把大写目录连同内容一起打进发布包（低危 8）。
EXCLUDE_PARTS_FOLDED = {part.casefold() for part in EXCLUDE_PARTS}
EXCLUDE_NAMES = {".DS_Store", "Thumbs.db", ".gitignore"}
# 名称集合同样 casefold：Windows 上 `.GITIGNORE` / `THUMBS.DB` 与规范写法
# 是同一个文件，按原样比较会漏进发布包（P2-10）。
EXCLUDE_NAMES_FOLDED = {name.casefold() for name in EXCLUDE_NAMES}
# 本地密钥 / 环境覆盖文件不能进发布包。``__pycache__`` 已在 EXCLUDE_PARTS
# 里，但那只管目录内的字节码；源码目录里孤立的 .pyc / .pyo 仍需单独挡掉。
# 前缀比较统一走 casefold：Windows 上 ``.ENV`` 与 ``.env`` 是同一个文件，
# 但字符串比较不这么认为（R1-8）。
EXCLUDE_PREFIXES = (".env",)
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}
# 根目录图片白名单：只打包明确要发货的图。
#
# 默认**全部排除**：调试 UI 时的截图曾被整体打进发布包（连同其他误提交文件），
# 所以规则是白名单而不是黑名单。
#   * `logo.png` —— AstrBot 插件图标，功能必需；
#   * `ui_main.png` —— README 的界面预览。README 本身随包发货，图不跟着走的话
#     解压出来的 README 就是一个坏链接。
# 新增条目请先确认它确实是「要随包发布的文档图片」，而不是临时截图。
ROOT_IMAGE_KEEP = {"logo.png", "ui_main.png"}
ROOT_IMAGE_KEEP_FOLDED = {name.casefold() for name in ROOT_IMAGE_KEEP}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}

# 根目录下 `_` 开头文件的白名单。
#
# 规则是**白名单**而不是「排除 .py」：开发期的调试产物不会只有 .py 一种形态 ——
# 实际漏过一个 `_cfg_probe.txt`（探针脚本的 stdout 重定向输出，17 KB，写死了
# 本机路径与语料），只因早期过滤条件写的是 ``suffix == ".py"``，它就一路进了
# 发布包。现在反过来：根目录单下划线文件默认全排除，只放行明确要发货的。
#   * `_conf_schema.json` —— AstrBot 插件配置 schema，功能必需；
#   * `__init__.py` —— 双下划线开头，本身不受本规则约束（见下方条件）。
ROOT_UNDERSCORE_KEEP_FOLDED = {"_conf_schema.json"}


def _is_link_or_junction(path: Path) -> bool:
    """符号链接 / Windows 目录联接 / 其它 reparse point。

    ``rglob`` + ``is_symlink()`` 在 Windows 上识别不出目录联接（Junction），
    会把仓库外的文件一起打进发布包（P2-10）。与 ``deploy_local.py`` 保持
    同一套判定：优先 ``os.path.isjunction``（3.12+），更早的解释器回退到
    ``st_file_attributes``。
    """
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    try:
        attrs = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _excluded_name(name: str) -> bool:
    folded = name.casefold()
    return (
        folded in EXCLUDE_NAMES_FOLDED
        or folded.startswith(EXCLUDE_PREFIXES)
        or Path(name).suffix.lower() in EXCLUDE_SUFFIXES
    )


def iter_package_files(root: Path, output: Path | None = None) -> list[tuple[Path, str]]:
    """Return ``(absolute path, archive name)`` for every file to package."""
    resolved_output = output.resolve() if output else None
    files: list[tuple[Path, str]] = []
    for path in root.rglob("*"):
        # 符号链接 / Windows 目录联接（Junction）一律不跟：它指向仓库外，
        # 打进包里的内容既不可控也不可复现（P2-10）。
        if path.is_symlink() or not path.is_file():
            continue
        # 父链上任何一级是联接，这个文件就在仓库外。
        #
        # 必须拼成 ``root / parent`` 的**绝对**路径：
        # ``path.relative_to(root).parents`` 给的是 ``Path('sub/nested')`` 这类
        # 相对路径，``os.lstat`` 会相对 **cwd** 解析。于是只要调用方不在 root
        # 目录下（从别处调打包、或在测试里传一个临时 root），查的就是一个不
        # 存在的位置，``lstat`` 抛 ``OSError`` 被当成 False —— 联接拦截静默
        # 失效，仓库外经由 junction 挂进来的文件会被打进发布包（A-1）。
        if any(
            _is_link_or_junction(root / parent)
            for parent in path.relative_to(root).parents
            if str(parent) not in ("", ".")
        ):
            continue
        if resolved_output is not None and path.resolve() == resolved_output:
            continue
        relative = path.relative_to(root)
        if any(part.casefold() in EXCLUDE_PARTS_FOLDED for part in relative.parts):
            continue
        if _excluded_name(path.name):
            continue
        if (
            len(relative.parts) == 1
            and path.suffix.lower() in IMAGE_SUFFIXES
            and path.name.casefold() not in ROOT_IMAGE_KEEP_FOLDED
        ):
            continue
        # 根目录下 `_` 开头的**任何**文件都不能进包（除白名单）：开发期反复
        # 创建的一次性验证脚本与它们的输出极易忘记删除，而内容往往写死了本机
        # 路径或真实语料名。早期只过滤 ``suffix == ".py"``，于是
        # ``_cfg_probe.txt``（探针输出）被静默打进发布包。
        # `__init__.py` 是双下划线开头，不受本规则约束；
        # `_conf_schema.json` 走白名单。
        if (
            len(relative.parts) == 1
            and path.name.startswith("_")
            and not path.name.startswith("__")
            and path.name.casefold() not in ROOT_UNDERSCORE_KEEP_FOLDED
        ):
            continue
        files.append((path, relative.as_posix()))
    return files


def read_version(root: Path) -> str:
    """Read ``version`` from metadata.yaml without requiring PyYAML.

    The plugin has no third-party runtime dependencies, so a tiny line scan is
    preferable to adding a YAML parser just for the build script.
    """
    text = (root / "metadata.yaml").read_text(encoding="utf-8", errors="replace")
    match = re.search(r"^version:\s*[\"']?([^\s\"']+)[\"']?\s*$", text, re.MULTILINE)
    return match.group(1) if match else ""


def default_output(root: Path) -> str:
    """Versioned archive name, so a local build matches the README instructions."""
    version = read_version(root)
    suffix = f"-{version}" if version else ""
    return f"dist/astrbot_plugin_st_worldinfo{suffix}.zip"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        default=None,
        help="Archive path; defaults to dist/<plugin>-<version>.zip from metadata.yaml",
    )
    args = parser.parse_args()
    # 显式给了 ``--output`` 就按**当前工作目录**解析（0.4.8 审核 P3-7）：
    # 旧写法把它拼在 ``ROOT /`` 后面，于是
    # ``cd /tmp && python .../tools/package.py --output release.zip``
    # 会把包写到仓库根而不是 /tmp —— 与所有 CLI 的直觉相反，也让 CI 里
    # 「先 cd 到临时目录再打包」的习惯静默失效。
    # 默认值（未指定 ``--output``）仍然按 ``ROOT`` 解析，保证「在仓库任意子目录
    # 直接跑 package.py」依旧落到仓库的 dist/ 下。
    output = (
        Path(args.output).expanduser().resolve()
        if args.output
        else (ROOT / default_output(ROOT)).resolve()
    )
    output.parent.mkdir(parents=True, exist_ok=True)

    files = iter_package_files(ROOT, output)
    with ZipFile(output, "w", ZIP_DEFLATED, compresslevel=9) as archive:
        for path, relative in sorted(files, key=lambda item: item[1]):
            archive.write(path, relative)

    print(f"Created: {output}")
    print(f"Files: {len(files)}")
    print(f"Size: {output.stat().st_size:,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
