"""Packaging exclusion tests.

``tools/package.py`` builds the distributable ZIP. Development-only artefacts
(editor settings, local notes, virtualenvs, test data) must never ship, so the
exclusion rules are asserted here rather than discovered after publishing.
"""
from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_package_module():
    spec = importlib.util.spec_from_file_location("worldinfo_package", ROOT / "tools" / "package.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PackageExclusionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_package_module()
        cls.names = [name for _path, name in cls.module.iter_package_files(cls.module.ROOT)]

    def test_development_directories_never_ship(self):
        # dev/ 同时覆盖 docs / worldbooks / repro 三块开发期材料。
        for prefix in (".vscode/", ".workbuddy/", ".venv/", "dev/", "dist/"):
            offenders = [name for name in self.names if name.startswith(prefix)]
            self.assertEqual(offenders, [], prefix)
        for part in ("__pycache__", ".pytest_cache"):
            offenders = [name for name in self.names if part in Path(name).parts]
            self.assertEqual(offenders, [], part)

    def test_required_plugin_files_ship(self):
        for required in (
            "main.py",
            "metadata.yaml",
            "_conf_schema.json",
            "logo.png",
            "core/field_spec.py",
            "views/worldinfo/index.html",
            "views/worldinfo/app.js",
            ".astrbot-plugin/i18n/zh-CN.json",
        ):
            self.assertIn(required, self.names)
        # 开发期文件不应混入发布包
        for excluded in (".gitignore", ".DS_Store", "Thumbs.db"):
            self.assertNotIn(excluded, self.names)

    def test_exclude_parts_contains_local_only_directories(self):
        # dev/ 是合并后的开发资料根目录（docs + worldbooks + repro）。
        for entry in (".vscode", ".workbuddy", "dev"):
            self.assertIn(entry, self.module.EXCLUDE_PARTS)

    def test_root_debug_screenshots_never_ship(self):
        """根目录图片按白名单打包：只有明确要发货的图能进包。

        调试 UI 时的截图曾被整体打进发布包（连同其他误提交文件）。
        截图文件名不固定，因此按「根目录图片白名单」排除。
        白名单里的 ``ui_main.png`` 是 README 的界面预览 —— README 随包发货，
        图不跟着走的话解压出来的 README 就是一个坏链接。
        """
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "repo"
            (source / "views" / "worldinfo" / "assets").mkdir(parents=True)
            (source / "main.py").write_text("print('x')\n", encoding="utf-8")
            (source / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (source / "ui_main.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (source / "_cf.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            (source / "shot.jpg").write_bytes(b"\xff\xd8\xff")
            (source / "views" / "worldinfo" / "assets" / "worldinfo-mark.png").write_bytes(
                b"\x89PNG\r\n\x1a\n"
            )

            names = sorted(name for _path, name in self.module.iter_package_files(source))

        self.assertEqual(
            names,
            [
                "logo.png",
                "main.py",
                "ui_main.png",
                "views/worldinfo/assets/worldinfo-mark.png",
            ],
        )

    def test_readme_preview_image_is_whitelisted_and_referenced(self):
        """README 引用的根目录图片必须在白名单里，否则随包 README 会有坏链。

        这条把「README 的图片引用」与「打包白名单」绑在一起，避免以后换了
        预览图却忘了同步打包规则。
        """
        import re

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        referenced = set(re.findall(r"!\[[^\]]*\]\(([^)]+)\)", readme))
        self.assertIn("ui_main.png", referenced, "README 里没有引用界面预览图")
        root_refs = {name for name in referenced if "/" not in name}
        for name in root_refs:
            with self.subTest(image=name):
                self.assertIn(
                    name,
                    self.module.ROOT_IMAGE_KEEP,
                    f"README 引用了 {name}，但打包白名单里没有它",
                )

    def test_readme_has_no_duplicate_section_headings(self):
        """README 的二级标题不得重复。

        历史问题：把「已知限制」的两条从向量章节移回来时，顺手又写了一个
        ``## 已知限制``，于是文档里出现两个同名二级标题 —— 目录锚点失效，
        读者也会以为后面那段是另一类内容（r8 复审 P3）。
        """
        import re

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        headings = [
            match.strip()
            for match in re.findall(r"^## (.+)$", readme, flags=re.MULTILINE)
        ]
        self.assertTrue(headings, "README 里没找到任何二级标题")
        seen: dict[str, int] = {}
        for heading in headings:
            seen[heading] = seen.get(heading, 0) + 1
        duplicates = {name: n for name, n in seen.items() if n > 1}
        self.assertEqual(
            duplicates, {},
            f"README 存在重复的二级标题：{duplicates}",
        )

    def test_local_secret_files_never_ship(self):
        """`.env` 一类的本地密钥 / 覆盖配置不能进发布包（P1-5 子项）。

        `tests/` 与 `tools/` 是刻意的分发内容，见 dev/docs/TESTING.md；这条只
        管密钥类文件，不改变那两个目录的去留。
        """
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "repo"
            (source / "core").mkdir(parents=True)
            (source / "main.py").write_text("print('x')\n", encoding="utf-8")
            (source / "core" / "storage.py").write_text("x = 1\n", encoding="utf-8")
            (source / ".env").write_text("TOKEN=secret\n", encoding="utf-8")
            (source / ".env.local").write_text("TOKEN=secret\n", encoding="utf-8")
            (source / "core" / ".env").write_text("TOKEN=secret\n", encoding="utf-8")

            names = sorted(name for _path, name in self.module.iter_package_files(source))

        self.assertEqual(names, ["core/storage.py", "main.py"])

    def test_zip_omits_development_directories(self):
        import tempfile
        import zipfile

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "plugin.zip"
            source = Path(directory) / "repo"
            (source / ".vscode").mkdir(parents=True)
            (source / ".workbuddy").mkdir(parents=True)
            (source / "dev" / "docs").mkdir(parents=True)
            (source / "dev" / "worldbooks").mkdir(parents=True)
            (source / "core").mkdir(parents=True)
            (source / "main.py").write_text("print('x')\n", encoding="utf-8")
            (source / "core" / "field_spec.py").write_text("X = 1\n", encoding="utf-8")
            (source / ".vscode" / "settings.json").write_text("{}\n", encoding="utf-8")
            (source / ".workbuddy" / "note.md").write_text("note\n", encoding="utf-8")
            (source / "dev" / "docs" / "DESIGN.md").write_text("design\n", encoding="utf-8")
            (source / "dev" / "worldbooks" / "book.json").write_text("{}\n", encoding="utf-8")

            files = self.module.iter_package_files(source, output)
            with zipfile.ZipFile(output, "w") as archive:
                for path, name in files:
                    archive.write(path, name)
            with zipfile.ZipFile(output) as archive:
                packed = set(archive.namelist())

        self.assertEqual(packed, {"main.py", "core/field_spec.py"})


class PackageOutputNameTests(unittest.TestCase):
    """The default archive name must carry the version.

    A version-less ``astrbot_plugin_st_worldinfo.zip`` made it impossible to tell
    two builds apart and contradicted the README instructions, so the default is
    derived from ``metadata.yaml`` instead of being a literal string.
    """

    @classmethod
    def setUpClass(cls):
        cls.module = _load_package_module()

    def test_version_is_read_from_metadata(self):
        import re

        text = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
        expected = re.search(r"^version:\s*([^\s]+)\s*$", text, re.MULTILINE).group(1)
        self.assertEqual(self.module.read_version(ROOT), expected)

    def test_default_output_contains_the_version(self):
        version = self.module.read_version(ROOT)
        self.assertTrue(version, "metadata.yaml must declare a version")
        name = self.module.default_output(ROOT)
        self.assertEqual(name, f"dist/astrbot_plugin_st_worldinfo-{version}.zip")

    def test_default_output_never_returns_a_bare_name(self):
        """Guards against someone hard-coding the old version-less default."""
        name = self.module.default_output(ROOT)
        stem = name.rsplit("/", 1)[-1]
        self.assertRegex(stem, r"^astrbot_plugin_st_worldinfo-\d+\.\d+\.\d+\.zip$")

    def test_missing_version_falls_back_without_crashing(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "metadata.yaml").write_text("name: x\n", encoding="utf-8")
            self.assertEqual(self.module.read_version(root), "")
            self.assertEqual(self.module.default_output(root), "dist/astrbot_plugin_st_worldinfo.zip")

    def test_output_argument_still_overrides_the_default(self):
        import subprocess
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "custom.zip"
            completed = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "package.py"), "--output", str(target)],
                cwd=str(ROOT), capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr[-500:])
            self.assertTrue(target.is_file())
            self.assertIn(f"Created: {target}", completed.stdout)


if __name__ == "__main__":
    unittest.main()


class PrivateTempScriptTests(unittest.TestCase):
    """根目录 ``_`` 开头的临时脚本不能进发布包。

    本仓库开发时会反复创建 ``_race.py`` / ``_probe.py`` / ``_verify_*.py``
    这类一次性验证脚本，它们常写死本机路径或真实语料名。0.4.3 审计那一轮
    就真的漏打进去过一次，所以把规则固化到打包器里并加断言。
    """

    def test_root_underscore_scripts_are_excluded(self):
        from tools.package import iter_package_files

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "main.py").write_text("x", encoding="utf-8")
            (root / "__init__.py").write_text("x", encoding="utf-8")
            (root / "_conf_schema.json").write_text("{}", encoding="utf-8")
            (root / "_race.py").write_text("x", encoding="utf-8")
            (root / "_probe.py").write_text("x", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "_inner.py").write_text("x", encoding="utf-8")

            names = {archive for _path, archive in iter_package_files(root)}
            self.assertIn("main.py", names)
            self.assertIn("__init__.py", names)
            self.assertIn("_conf_schema.json", names)
            self.assertNotIn("_race.py", names)
            self.assertNotIn("_probe.py", names)
            # 只针对根目录：子目录里的 `_inner.py` 是正常代码，不动。
            self.assertIn("sub/_inner.py", names)
