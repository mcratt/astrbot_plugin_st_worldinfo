"""ZIP export for batch worldbook downloads.

Single-book export keeps using the plain JSON download. When the user selects
more than one book the plugin packs them into one ZIP so the browser only has
to handle a single file. Books are grouped into one folder per worldbook group;
top-level books sit at the archive root.
"""
from __future__ import annotations

import os
import re
import tempfile
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Iterable

from .parser import dumps_export

# Characters that are illegal in Windows / macOS file names, plus path
# separators. Anything matching is replaced so a book name can never escape its
# folder or produce an unusable archive entry.
# 文件名黑名单：`\x7f`（DEL）也要算：`\x00-\x1f` 只盖到 C0 控制符，
# 留着 DEL 会生成在某些文件系统 / 解压工具里显示异常的名字（L-9）。
_UNSAFE_NAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')

# Windows reserved device names cannot be used as file or folder names.
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}

MAX_MEMBER_LENGTH = 80


def safe_archive_name(text: Any, fallback: str = "worldbook") -> str:
    """Return a filesystem-safe archive segment.

    Path separators, reserved device names and control characters are removed
    so the result is always a single valid segment inside the archive.
    """
    name = _UNSAFE_NAME_CHARS.sub("_", str(text or ""))
    name = re.sub(r"\s+", " ", name).strip()
    # Trailing dots/spaces are invalid on Windows and would silently truncate.
    name = name.strip(". ")
    if not name:
        return fallback
    if name.split(".")[0].strip().upper() in _RESERVED_NAMES:
        name = f"_{name}"
    # 截断后必须再剥一次尾部点/空格：第 MAX_MEMBER_LENGTH 个字符恰好是 "."
    # 或空格时，Windows 会静默截断甚至拒绝该成员。
    name = name[:MAX_MEMBER_LENGTH].rstrip(". ")
    return name or fallback


def _dedupe(name: str, used: set[str], *, preserve_extension: bool = True) -> str:
    """Append `` (2)``, `` (3)``… until the archive path is unique (case-insensitive).

    ``preserve_extension=False`` is used for folder names: a group called
    "示例 3.4" has no extension, and splitting on ``.`` would produce
    "示例 3 (2).4" instead of "示例 3.4 (2)".
    """
    if name.casefold() not in used:
        used.add(name.casefold())
        return name
    if preserve_extension:
        stem, dot, suffix = name.rpartition(".")
        if not dot:
            stem, suffix = name, ""
    else:
        stem, suffix = name, ""
    index = 2
    while True:
        candidate = f"{stem} ({index}){'.' + suffix if suffix else ''}"
        if candidate.casefold() not in used:
            used.add(candidate.casefold())
            return candidate
        index += 1


def group_folder_names(groups: Iterable[dict[str, Any]]) -> dict[str, str]:
    """Map ``group_id`` to a unique, filesystem-safe folder name."""
    folders: dict[str, str] = {}
    used: set[str] = set()
    for group in groups or ():
        # 同 write_export_zip：冻结视图不是 ``dict``，用 ``dict`` 判定会静默丢分组。
        if not isinstance(group, Mapping):
            continue
        group_id = str(group.get("id") or "")
        if not group_id:
            continue
        folder = safe_archive_name(group.get("name"), "分组")
        # 目录名没有「扩展名」概念，去重时不能按点号切分。
        folders[group_id] = _dedupe(folder, used, preserve_extension=False)
    return folders


def archive_member_name(book: dict[str, Any], folders: dict[str, str]) -> str:
    """Return the archive path for one book, honouring its group folder."""
    folder = folders.get(str(book.get("group_id") or ""), "")
    base = safe_archive_name(book.get("name"), "worldbook")
    member = f"{base}.json"
    return f"{folder}/{member}" if folder else member


def write_export_zip(
    books: Iterable[dict[str, Any]],
    groups: Iterable[dict[str, Any]] | None,
    output: str | Path,
) -> dict[str, Any]:
    """Write ``books`` into ``output`` as a ZIP and return a summary.

    Bookmarks are stored with ``ZIP_DEFLATED``; entry JSON is produced by
    :func:`core.parser.dumps_export` so the archive content matches the
    single-book export byte for byte.
    """
    # 先物化成 list：下面既要按 group_id 过滤分组目录名，又要逐个写 ZIP，
    # 调用方传生成器时迭代两次会拿到空序列。
    #
    # 判定用 ``Mapping`` 而不是 ``dict``（0.4.6 L-1）：批量导出拿到的可能是
    # OPT-3 的冻结视图（``MappingProxyType``），它不是 ``dict`` 子类，
    # 写 ``dict`` 会让整批书都被当成脏元素**静默跳过**（返回 count=0）。
    book_list = [book for book in (books or ()) if isinstance(book, Mapping)]
    # 只给「本次真的导出到书」的分组分配目录名：未选中的空分组不该抢占
    # 无序号目录名，否则真正要导出的同名分组会被挤成 `Foo (2)`（低危 5）。
    referenced = {
        str(book.get("group_id")) for book in book_list if book.get("group_id")
    }
    folders = group_folder_names(
        [
            group
            for group in (groups or ())
            # 外部传入的 groups 可能带 None / 脏元素：不过滤会直接
            # `group.get("id")` 抛 AttributeError（P2-7）。
            if isinstance(group, Mapping) and str(group.get("id") or "") in referenced
        ]
    )
    path = Path(output)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 关键：把已分配的分组目录名预先占进 used。否则顶层书 `Foo` 会生成
    # `Foo.json`，与分组目录 `Foo.json/` 在 ZIP 里同名，解压直接报错（P1-13）。
    used: set[str] = {folder.casefold() for folder in folders.values() if folder}
    written: list[str] = []
    # 先写同目录临时文件再 ``os.replace()``，而不是直接写目标路径。
    #
    # 直接 ``ZipFile(path, "w")`` 会**先截断目标文件**：中途失败（dumps_export
    # 抛错、磁盘满、进程被杀）时即使删掉半成品，用户上一次导出的同名文件也已经
    # 被毁掉了。原子替换下失败时旧文件完好无损（L-8）。
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for book in book_list:
                member = _dedupe(archive_member_name(book, folders), used)
                archive.writestr(member, dumps_export(book))
                written.append(member)
        os.replace(tmp_path, path)
    except BaseException:
        # 半成品落在临时文件里，删掉它即可；目标路径上要么是旧文件、要么不存在。
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return {"count": len(written), "files": written}
