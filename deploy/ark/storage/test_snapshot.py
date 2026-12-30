import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest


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


if __name__ == "__main__":
    unittest.main()
