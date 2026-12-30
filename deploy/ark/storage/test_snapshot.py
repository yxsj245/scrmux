import contextlib
import copy
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock


spec = importlib.util.spec_from_file_location("snapshot", Path(__file__).with_name("snapshot.py"))
snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(snapshot)

HOT = "hot_update_list.json"
PERSISTENT = "persistent_res_list.json"
SPECIAL_NAME = "base/角色 资源 [v1] #1's.ab"
ANON_NAME = "anon/0123456789abcdef0123456789abcdef.bin"


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, name, data):
        return {
            "name": name,
            "md5": hashlib.md5(data).hexdigest(),
            "hash": hashlib.md5(b"hash:" + data).hexdigest(),
            "abSize": len(data),
            "ignored": {"any": ["extra", "field"]},
        }

    def write_manifests(self, root, persistent, hot):
        hot_doc = {
            "manifestName": "hot_update_list",
            "manifestVersion": 1,
            "versionId": "test-version",
            "packInfos": [{"name": "optional-pack-not-downloaded", "size": 999}],
            "abInfos": hot,
        }
        persistent_doc = {
            "manifestName": "persistent_res_list",
            "manifestVersion": 1,
            "abInfos": persistent,
        }
        for filename, document in ((HOT, hot_doc), (PERSISTENT, persistent_doc)):
            (root / filename).write_bytes(
                json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )

    def make_source(self, label="src"):
        files = {
            SPECIAL_NAME: b"special-name-resource",
            "base/table.idx": b"index-data",
            "base/animation.usm": b"video-data",
            "base/plain.bin": b"plain-bin-data",
            ANON_NAME: b"anonymous-data",
        }
        root = self.base / label
        root.mkdir()
        persistent = []
        hot = []
        for name, data in files.items():
            entry = self.entry(name, data)
            if name == ANON_NAME:
                entry["md5"] = entry["md5"][:4]
            persistent.append(entry)
            hot.append(copy.deepcopy(entry))
            path = root.joinpath(*name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        for name in ("audio/voice.ogg", "image/cover.png"):
            entry = self.entry(name, b"not-present-and-not-allowed")
            persistent.append(entry)
            hot.append(copy.deepcopy(entry))
        hot.append(self.entry("optional/not-downloaded.ab", b"not-present"))
        root.joinpath("unlisted").mkdir()
        (root / "unlisted/should-not-copy.ab").write_bytes(b"unlisted")
        self.write_manifests(root, persistent, hot)
        return root, persistent, hot, files

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = snapshot.main([str(arg) for arg in args])
        return code, out.getvalue(), err.getvalue()

    def files_under(self, root):
        return sorted(
            path.relative_to(root).as_posix()
            for path in root.rglob("*")
            if path.is_file() or path.is_symlink()
        )

    def assert_failed_without_target(self, source, target, fragment):
        code, _, err = self.run_main(source, target)
        self.assertNotEqual(code, 0)
        self.assertIn(fragment, err)
        self.assertFalse(os.path.lexists(target))
        self.assertEqual([p for p in self.base.iterdir() if p.name.startswith(".snapshot-")], [])

    def test_publish_verify_permissions_and_no_hardlinks(self):
        root, _, _, files = self.make_source()
        target = self.base / "published"
        before = {name: (root.joinpath(*name.split("/"))).read_bytes() for name in files}
        code, out, err = self.run_main(root, target)
        self.assertEqual(code, 0, err)
        self.assertIn(f"已发布：{len(files)} 个资源", out)
        expected = {HOT, PERSISTENT, *files}
        self.assertEqual(set(self.files_under(target)), expected)
        for name, data in files.items():
            path = target.joinpath(*name.split("/"))
            self.assertEqual(path.read_bytes(), data)
            source_stat = os.stat(root.joinpath(*name.split("/")))
            target_stat = os.stat(path)
            self.assertNotEqual((source_stat.st_dev, source_stat.st_ino), (target_stat.st_dev, target_stat.st_ino))
            self.assertEqual(target_stat.st_nlink, 1)
        for manifest in (HOT, PERSISTENT):
            self.assertEqual((target / manifest).read_bytes(), (root / manifest).read_bytes())
        for name in files:
            self.assertEqual(root.joinpath(*name.split("/")).read_bytes(), before[name])
        if os.name == "posix":
            for directory in [target, *[p for p in target.rglob("*") if p.is_dir()]]:
                self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o755)
            for path in target.rglob("*"):
                if path.is_file():
                    self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
        code, out, err = self.run_main(target)
        self.assertEqual(code, 0, err)
        self.assertIn(f"校验通过：{len(files)} 个资源", out)
        self.assertEqual([p for p in self.base.iterdir() if p.name.startswith(".snapshot-")], [])

    def test_target_is_never_overwritten(self):
        root, _, _, _ = self.make_source()
        target = self.base / "existing"
        target.mkdir()
        sentinel = target / "keep.txt"
        sentinel.write_text("keep", encoding="utf-8")
        code, _, err = self.run_main(root, target)
        self.assertNotEqual(code, 0)
        self.assertIn("拒绝覆盖", err)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertEqual(self.files_under(target), ["keep.txt"])
        self.assertEqual([p for p in self.base.iterdir() if p.name.startswith(".snapshot-")], [])

    def test_verify_rejects_bad_size_and_md5(self):
        root, _, _, _ = self.make_source("size")
        path = root / "base/table.idx"
        path.write_bytes(b"index-data-extra")
        code, _, err = self.run_main(root)
        self.assertNotEqual(code, 0)
        self.assertIn("大小与清单不一致", err)
        root, _, _, _ = self.make_source("md5")
        (root / "base/table.idx").write_bytes(b"INDEX-DATA")
        code, _, err = self.run_main(root)
        self.assertNotEqual(code, 0)
        self.assertIn("实际 MD5 与清单不一致", err)

    def test_rejects_mismatched_hot_metadata(self):
        for label, field, value, fragment in (
            ("hot-size", "abSize", 123456, "大小与热清单不一致"),
            ("hot-md5", "md5", "0" * 32, "MD5 与热清单不一致"),
            ("hot-hash", "hash", "f" * 32, "hash 与热清单不一致"),
        ):
            with self.subTest(field=field):
                root, _, hot, _ = self.make_source(label)
                target = self.base / f"out-{label}"
                next(entry for entry in hot if entry["name"] == "base/table.idx")[field] = value
                self.write_manifests(root, self.read_entries(root, PERSISTENT), hot)
                self.assert_failed_without_target(root, target, fragment)

    def test_rejects_wrong_full_md5_and_missing_file(self):
        root, persistent, hot, _ = self.make_source("wrong")
        target = self.base / "out-wrong"
        (root / "base/table.idx").write_bytes(b"INDEX-DATA")
        self.assert_failed_without_target(root, target, "实际 MD5 与清单不一致")
        root, _, _, _ = self.make_source("missing")
        (root / "base/table.idx").unlink()
        self.assert_failed_without_target(root, self.base / "out-missing", "文件不存在")

    def test_anon_short_md5_is_compared_with_hot_not_file(self):
        root, persistent, hot, _ = self.make_source("anon-ok")
        anon = next(entry for entry in persistent if entry["name"] == ANON_NAME)
        self.assertEqual(len(anon["md5"]), 4)
        self.assertNotEqual(anon["md5"], hashlib.md5((root / ANON_NAME).read_bytes()).hexdigest())
        code, _, err = self.run_main(root)
        self.assertEqual(code, 0, err)
        root, persistent, hot, _ = self.make_source("anon-bad")
        next(entry for entry in hot if entry["name"] == ANON_NAME)["md5"] = "ffff"
        self.write_manifests(root, self.read_entries(root, PERSISTENT), hot)
        self.assert_failed_without_target(root, self.base / "out-anon", "MD5 格式无效或与热清单不一致")

    def test_rejects_unsafe_paths(self):
        for index, bad_name in enumerate(
            ("../escape.ab", "base/../../escape.ab", "/absolute.ab", "base\\..\\escape.ab", "base//empty.ab", "base/./dot.ab")
        ):
            with self.subTest(name=bad_name):
                root, persistent, hot, _ = self.make_source(f"path-{index}")
                persistent[0]["name"] = bad_name
                hot[0]["name"] = bad_name
                self.write_manifests(root, persistent, hot)
                self.assert_failed_without_target(root, self.base / f"out-path-{index}", "路径")

    def test_rejects_symlink_without_following_it(self):
        root, _, _, _ = self.make_source()
        outside = self.base / "outside.ab"
        payload = b"outside-payload"
        outside.write_bytes(payload)
        link = root / "base/table.idx"
        link.unlink()
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前系统不能创建符号链接")
        self.assert_failed_without_target(root, self.base / "out-link", "路径含符号链接")
        self.assertEqual(outside.read_bytes(), payload)

    def test_rejects_symlink_source_root(self):
        root, _, _, _ = self.make_source()
        link = self.base / "src-link"
        try:
            os.symlink(root, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("当前系统不能创建符号链接")
        self.assert_failed_without_target(link, self.base / "out-root-link", "符号链接")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "当前系统没有 FIFO")
    def test_rejects_special_file(self):
        root, _, _, _ = self.make_source()
        path = root / "base/table.idx"
        path.unlink()
        os.mkfifo(path)
        self.assert_failed_without_target(root, self.base / "out-fifo", "不是普通文件")

    def test_rejects_duplicate_names_and_duplicate_json_keys(self):
        root, persistent, hot, _ = self.make_source("dup-name")
        persistent.append(copy.deepcopy(persistent[0]))
        hot.append(copy.deepcopy(hot[0]))
        self.write_manifests(root, persistent, hot)
        self.assert_failed_without_target(root, self.base / "out-dup", "资源名重复")
        root, _, _, _ = self.make_source("dup-key")
        raw = (root / PERSISTENT).read_bytes()
        raw = raw.replace(b'"manifestVersion":1', b'"manifestVersion":1,"manifestVersion":2', 1)
        (root / PERSISTENT).write_bytes(raw)
        self.assert_failed_without_target(root, self.base / "out-key", "字段重复")

    def test_usage_and_source_inside_target_rejected(self):
        code, _, err = self.run_main()
        self.assertEqual(code, 2)
        self.assertIn("用法", err)
        root, _, _, _ = self.make_source()
        self.assert_failed_without_target(root, root / "nested-out", "不能互相包含")

    def read_entries(self, root, filename):
        return json.loads((root / filename).read_text(encoding="utf-8"))["abInfos"]


class IncrementalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, name, data):
        return {
            "name": name,
            "md5": hashlib.md5(data).hexdigest(),
            "hash": hashlib.md5(b"hash:" + data).hexdigest(),
            "abSize": len(data),
        }

    def write_manifests(self, root, persistent, hot):
        hot_doc = {
            "manifestName": "hot_update_list",
            "manifestVersion": 1,
            "versionId": "test-version",
            "packInfos": [],
            "abInfos": hot,
        }
        persistent_doc = {
            "manifestName": "persistent_res_list",
            "manifestVersion": 1,
            "abInfos": persistent,
        }
        for filename, document in ((HOT, hot_doc), (PERSISTENT, persistent_doc)):
            (root / filename).write_bytes(
                json.dumps(document, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )

    def write_file(self, root, name, data):
        path = root.joinpath(*name.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def manifest_entries(self, files, anon_short):
        entries = []
        for name, data in files.items():
            entry = self.entry(name, data)
            if name in anon_short:
                entry["md5"] = entry["md5"][:4]
            entries.append(entry)
        return entries

    def make_layers(self, label, lower_files, new_files, upper_names=(), anon_short=(), upper_manifests=True):
        base = self.base / label
        lower, upper, view, stage = (base / part for part in ("lower", "upper", "view", "stage"))
        for root in (lower, upper, view, stage):
            root.mkdir(parents=True)
        for name, data in lower_files.items():
            self.write_file(lower, name, data)
        for name, data in new_files.items():
            self.write_file(view, name, data)
        for name in upper_names:
            self.write_file(upper, name, new_files[name])
        lower_entries = self.manifest_entries(lower_files, anon_short)
        new_entries = self.manifest_entries(new_files, anon_short)
        self.write_manifests(lower, lower_entries, copy.deepcopy(lower_entries))
        self.write_manifests(view, new_entries, copy.deepcopy(new_entries))
        if upper_manifests:
            self.write_manifests(upper, new_entries, copy.deepcopy(new_entries))
        return base, lower, upper, view, stage / "Bundles"

    def run_incremental(self, lower, upper, view, target):
        return snapshot.incremental(view, lower, upper, target, os.stat(upper).st_uid)

    def identity(self, path):
        st = os.stat(path)
        return (st.st_dev, st.st_ino)

    def assert_incremental_fails(self, lower, upper, view, target, fragment):
        with self.assertRaises(snapshot.SnapshotError) as caught:
            self.run_incremental(lower, upper, view, target)
        self.assertIn(fragment, str(caught.exception))
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(list(target.parent.iterdir()), [])

    def test_changed_and_new_resources_are_hardlinked_from_upper(self):
        lower_files = {
            "base/keep.idx": b"keep-index",
            "base/old.ab": b"old-aaa",
            "base/plain.bin": b"plain",
            ANON_NAME: b"anon-old",
        }
        new_files = {
            "base/keep.idx": b"keep-index",
            "base/old.ab": b"new-bbb",
            "base/plain.bin": b"plain",
            ANON_NAME: b"anon-new",
            "base/added.usm": b"added",
        }
        _, lower, upper, view, target = self.make_layers(
            "change", lower_files, new_files, ("base/old.ab", ANON_NAME, "base/added.usm"), {ANON_NAME}
        )
        self.write_file(upper, "account.txt", b"private")
        self.write_file(upper, "base/unlisted.ab", b"unlisted")
        lower_modes = {
            name: stat.S_IMODE(os.stat(lower.joinpath(*name.split("/"))).st_mode) for name in lower_files
        }
        lower_links = {
            name: os.stat(lower.joinpath(*name.split("/"))).st_nlink for name in lower_files
        }
        hot_size = (view / HOT).stat().st_size
        persistent_size = (view / PERSISTENT).stat().st_size
        result = self.run_incremental(lower, upper, view, target)
        reused = len(lower_files["base/keep.idx"]) + len(lower_files["base/plain.bin"])
        promoted = (
            len(new_files["base/old.ab"])
            + len(new_files[ANON_NAME])
            + len(new_files["base/added.usm"])
            + hot_size
            + persistent_size
        )
        self.assertEqual(
            result,
            {
                "reused": reused,
                "promoted": promoted,
                "unchanged": False,
                "cleanup": [HOT, PERSISTENT, "base/old.ab", ANON_NAME, "base/added.usm"],
                "linked": [HOT, PERSISTENT, "base/old.ab", ANON_NAME, "base/added.usm"],
            },
        )
        self.assertEqual(
            sorted(p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file() or p.is_symlink()),
            sorted([HOT, PERSISTENT, *new_files]),
        )
        for name, data in new_files.items():
            self.assertEqual(target.joinpath(*name.split("/")).read_bytes(), data)
        for name in ("base/keep.idx", "base/plain.bin"):
            self.assertEqual(
                self.identity(target.joinpath(*name.split("/"))),
                self.identity(lower.joinpath(*name.split("/"))),
            )
            self.assertEqual(
                os.stat(lower.joinpath(*name.split("/"))).st_nlink, lower_links[name] + 1
            )
        for name in ("base/old.ab", ANON_NAME, "base/added.usm"):
            self.assertEqual(
                self.identity(target.joinpath(*name.split("/"))),
                self.identity(upper.joinpath(*name.split("/"))),
            )
            self.assertEqual(os.stat(upper.joinpath(*name.split("/"))).st_nlink, 2)
        for manifest in (HOT, PERSISTENT):
            self.assertEqual(self.identity(target / manifest), self.identity(upper / manifest))
            self.assertEqual(os.stat(upper / manifest).st_nlink, 2)
        for name, mode in lower_modes.items():
            self.assertEqual(
                stat.S_IMODE(os.stat(lower.joinpath(*name.split("/"))).st_mode), mode
            )
        for name in ("account.txt", "base/unlisted.ab"):
            path = upper.joinpath(*name.split("/"))
            self.assertEqual(path.stat().st_nlink, 1)
            self.assertNotIn(name, result["cleanup"])
            self.assertFalse(os.path.lexists(target.joinpath(*name.split("/"))))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(target / "base").st_mode), 0o755)

    def test_identical_upper_copies_are_cleanup_only_and_unchanged_skips_target(self):
        files = {"base/keep.idx": b"keep", "base/plain.bin": b"plain", ANON_NAME: b"anon"}
        _, lower, upper, view, target = self.make_layers(
            "same", files, files, ("base/keep.idx", ANON_NAME)
        )
        links_before = {
            name: os.stat(upper.joinpath(*name.split("/"))).st_nlink
            for name in (HOT, PERSISTENT, "base/keep.idx", ANON_NAME)
        }
        result = self.run_incremental(lower, upper, view, target)
        self.assertEqual(
            result,
            {
                "reused": 0,
                "promoted": 0,
                "unchanged": True,
                "cleanup": [HOT, PERSISTENT, "base/keep.idx", ANON_NAME],
                "linked": [],
            },
        )
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(list(target.parent.iterdir()), [])
        for name, links in links_before.items():
            self.assertEqual(os.stat(upper.joinpath(*name.split("/"))).st_nlink, links)

    def test_identical_upper_copy_reuses_lower_while_real_change_publishes(self):
        lower_files = {"base/keep.idx": b"keep", "base/old.ab": b"old-aaa"}
        new_files = {"base/keep.idx": b"keep", "base/old.ab": b"new-bbb"}
        _, lower, upper, view, target = self.make_layers(
            "mixed", lower_files, new_files, ("base/keep.idx", "base/old.ab")
        )
        result = self.run_incremental(lower, upper, view, target)
        self.assertFalse(result["unchanged"])
        self.assertEqual(result["cleanup"], [HOT, PERSISTENT, "base/keep.idx", "base/old.ab"])
        self.assertEqual(result["linked"], [HOT, PERSISTENT, "base/old.ab"])
        self.assertEqual(result["reused"], len(b"keep"))
        self.assertEqual(
            result["promoted"],
            len(b"new-bbb") + (view / HOT).stat().st_size + (view / PERSISTENT).stat().st_size,
        )
        self.assertEqual(self.identity(target / "base/keep.idx"), self.identity(lower / "base/keep.idx"))
        self.assertEqual(os.stat(upper / "base/keep.idx").st_nlink, 1)
        self.assertEqual(self.identity(target / "base/old.ab"), self.identity(upper / "base/old.ab"))

    def test_no_changes_with_empty_upper_creates_no_target(self):
        files = {"base/keep.idx": b"keep"}
        _, lower, upper, view, target = self.make_layers(
            "none", files, files, (), upper_manifests=False
        )
        self.write_file(upper, "account.txt", b"private")
        result = self.run_incremental(lower, upper, view, target)
        self.assertEqual(
            result,
            {"reused": 0, "promoted": 0, "unchanged": True, "cleanup": [], "linked": []},
        )
        self.assertFalse(os.path.lexists(target))
        self.assertEqual(list(target.parent.iterdir()), [])
        self.assertEqual(os.stat(lower / "base/keep.idx").st_nlink, 1)

    def test_rejects_bad_sizes_md5_and_inconsistent_sources(self):
        lower_files = {"base/keep.idx": b"keep", "base/old.ab": b"old-aaa"}
        new_files = {"base/keep.idx": b"keep", "base/old.ab": b"new-bbb"}
        _, lower, upper, view, target = self.make_layers("bad-upper", lower_files, new_files, ("base/old.ab",))
        (upper / "base/old.ab").write_bytes(b"BAD-BBB")
        self.assert_incremental_fails(lower, upper, view, target, "实际 MD5 与清单不一致")
        _, lower, upper, view, target = self.make_layers("bad-size", lower_files, new_files, ("base/old.ab",))
        (upper / "base/old.ab").write_bytes(b"new-bbb-extra")
        self.assert_incremental_fails(lower, upper, view, target, "大小与清单不一致")
        _, lower, upper, view, target = self.make_layers(
            "bad-manifest", lower_files, new_files, ("base/old.ab",)
        )
        (upper / HOT).write_bytes((upper / HOT).read_bytes() + b" ")
        self.assert_incremental_fails(lower, upper, view, target, "与合并视图不一致")
        _, lower, upper, view, target = self.make_layers(
            "hidden", lower_files, lower_files, (), upper_manifests=False
        )
        (view / "base/keep.idx").unlink()
        self.assert_incremental_fails(lower, upper, view, target, "文件不存在")
        _, lower, upper, view, target = self.make_layers(
            "bad-lower", lower_files, lower_files, (), upper_manifests=False
        )
        (lower / "base/keep.idx").write_bytes(b"KEEP")
        self.assert_incremental_fails(lower, upper, view, target, "实际 MD5 与清单不一致")
        _, lower, upper, view, target = self.make_layers("missing-upper", lower_files, new_files, ())
        self.assert_incremental_fails(lower, upper, view, target, "实际 MD5 与清单不一致")
        _, lower, upper, view, target = self.make_layers(
            "missing-upper-manifest", lower_files, new_files, (), upper_manifests=False
        )
        self.assert_incremental_fails(lower, upper, view, target, "upper 中没有该文件")

    def test_upper_requires_plain_single_link_without_overlay_metadata(self):
        lower_files = {"base/old.ab": b"old-aaa"}
        new_files = {"base/old.ab": b"new-bbb"}
        _, lower, upper, view, target = self.make_layers("links", lower_files, new_files, ("base/old.ab",))
        os.link(upper / "base/old.ab", upper / "base/extra-link.ab")
        self.assert_incremental_fails(lower, upper, view, target, "硬链接")
        _, lower, upper, view, target = self.make_layers(
            "manifest-links", lower_files, new_files, ("base/old.ab",)
        )
        os.link(upper / HOT, upper / "hot-copy.json")
        self.assert_incremental_fails(lower, upper, view, target, "硬链接")
        _, lower, upper, view, target = self.make_layers("dir", lower_files, new_files, ("base/old.ab",))
        (upper / "base/old.ab").unlink()
        (upper / "base/old.ab").mkdir()
        self.assert_incremental_fails(lower, upper, view, target, "不是普通文件")
        _, lower, upper, view, target = self.make_layers("symlink", lower_files, new_files, ("base/old.ab",))
        (upper / "base/old.ab").unlink()
        try:
            os.symlink(view / "base/old.ab", upper / "base/old.ab")
        except (OSError, NotImplementedError):
            pass
        else:
            self.assert_incremental_fails(lower, upper, view, target, "符号链接")
        if hasattr(os, "setxattr") and os.name == "posix":
            _, lower, upper, view, target = self.make_layers(
                "xattr", lower_files, new_files, ("base/old.ab",)
            )
            try:
                os.setxattr(upper / "base/old.ab", "user.overlay.metacopy", b"y")
            except OSError:
                pass
            else:
                self.assert_incremental_fails(lower, upper, view, target, "OverlayFS 特殊元数据")

    @unittest.skipUnless(
        hasattr(os, "mknod") and hasattr(os, "geteuid") and os.geteuid() == 0, "需要 root 与 mknod"
    )
    def test_whiteout_for_listed_resource_is_rejected(self):
        lower_files = {"base/old.ab": b"old-aaa"}
        new_files = {"base/old.ab": b"new-bbb"}
        _, lower, upper, view, target = self.make_layers(
            "whiteout", lower_files, new_files, ("base/old.ab",)
        )
        (upper / "base/old.ab").unlink()
        os.mknod(upper / "base/old.ab", stat.S_IFCHR | 0o600, os.makedev(0, 0))
        self.assert_incremental_fails(lower, upper, view, target, "不是普通文件")

    def test_link_failure_never_copies_and_cleans_partial_target(self):
        lower_files = {"base/keep.idx": b"keep", "base/old.ab": b"old-aaa"}
        new_files = {"base/keep.idx": b"keep", "base/old.ab": b"new-bbb"}
        for fail_at in (1, 2):
            with self.subTest(fail_at=fail_at):
                _, lower, upper, view, target = self.make_layers(
                    f"link-{fail_at}", lower_files, new_files, ("base/old.ab",)
                )
                real_link = os.link
                calls = {"count": 0}

                def flaky(src, dst, **kwargs):
                    calls["count"] += 1
                    if calls["count"] == fail_at:
                        raise OSError(errno.EXDEV, "cross-device")
                    return real_link(src, dst, **kwargs)

                with mock.patch.object(snapshot.os, "link", side_effect=flaky):
                    with self.assertRaises(snapshot.SnapshotError) as caught:
                        self.run_incremental(lower, upper, view, target)
                self.assertIn("禁用复制降级", str(caught.exception))
                self.assertFalse(os.path.lexists(target))
                self.assertEqual(list(target.parent.iterdir()), [])
                self.assertEqual(os.stat(lower / "base/keep.idx").st_nlink, 1)
                self.assertEqual(os.stat(upper / "base/old.ab").st_nlink, 1)
                self.assertEqual(os.stat(upper / HOT).st_nlink, 1)

    def test_target_must_be_new_and_separate(self):
        files = {"base/keep.idx": b"keep"}
        _, lower, upper, view, target = self.make_layers(
            "guard", files, files, (), upper_manifests=False
        )
        target.mkdir()
        (target / "keep.txt").write_text("keep", encoding="utf-8")
        with self.assertRaises(snapshot.SnapshotError) as caught:
            self.run_incremental(lower, upper, view, target)
        self.assertIn("拒绝覆盖", str(caught.exception))
        self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "keep")
        (target / "keep.txt").unlink()
        target.rmdir()
        nested = lower / "nested"
        nested.mkdir()
        with self.assertRaises(snapshot.SnapshotError) as caught:
            self.run_incremental(lower, upper, view, nested / "Bundles")
        self.assertIn("不能互相包含", str(caught.exception))
        self.assertFalse(os.path.lexists(nested / "Bundles"))
        with self.assertRaises(snapshot.SnapshotError) as caught:
            snapshot.incremental(view, lower, lower, target, os.stat(upper).st_uid)
        self.assertIn("不能相同或互相包含", str(caught.exception))
        with self.assertRaises(snapshot.SnapshotError) as caught:
            self.run_incremental(lower, upper, view, self.base / "missing" / "Bundles")
        self.assertIn("目标父目录", str(caught.exception))

    def test_rejects_invalid_uid_and_unsafe_names(self):
        files = {"base/keep.idx": b"keep"}
        _, lower, upper, view, target = self.make_layers(
            "uid", files, files, (), upper_manifests=False
        )
        for bad in ("10071", True, -1, None, 1.5, 1 << 32):
            with self.subTest(uid=bad):
                with self.assertRaises(snapshot.SnapshotError) as caught:
                    snapshot.incremental(view, lower, upper, target, bad)
                self.assertIn("uid", str(caught.exception))
                self.assertFalse(os.path.lexists(target))
        _, lower, upper, view, target = self.make_layers(
            "unsafe", files, files, (), upper_manifests=False
        )
        for filename in (HOT, PERSISTENT):
            path = view / filename
            document = json.loads(path.read_text(encoding="utf-8"))
            document["abInfos"].append(self.entry("../escape.ab", b"x"))
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        self.assert_incremental_fails(lower, upper, view, target, "相对路径")

    def test_short_anon_digest_never_stands_in_for_content(self):
        lower_files = {ANON_NAME: b"anon-old", "base/keep.idx": b"keep"}
        new_files = {ANON_NAME: b"anon-new", "base/keep.idx": b"keep"}
        _, lower, upper, view, target = self.make_layers(
            "anon-short", lower_files, new_files, (ANON_NAME,), {ANON_NAME}
        )
        result = self.run_incremental(lower, upper, view, target)
        self.assertFalse(result["unchanged"])
        self.assertEqual(result["linked"], [HOT, PERSISTENT, ANON_NAME])
        self.assertEqual(self.identity(target / ANON_NAME), self.identity(upper / ANON_NAME))
        _, lower, upper, view, target = self.make_layers(
            "anon-same", {ANON_NAME: b"anon-old"}, {ANON_NAME: b"anon-old"}, (), {ANON_NAME}
        )
        result = self.run_incremental(lower, upper, view, target)
        self.assertTrue(result["unchanged"])
        self.assertEqual(result["cleanup"], [HOT, PERSISTENT])
        self.assertFalse(os.path.lexists(target))
        _, lower, upper, view, target = self.make_layers(
            "short-normal", {"base/keep.idx": b"keep"}, {"base/keep.idx": b"keep"}, (), upper_manifests=False
        )
        for filename in (HOT, PERSISTENT):
            path = view / filename
            document = json.loads(path.read_text(encoding="utf-8"))
            for item in document["abInfos"]:
                item["md5"] = item["md5"][:4]
            path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        self.assert_incremental_fails(lower, upper, view, target, "MD5 格式无效")


if __name__ == "__main__":
    unittest.main()
