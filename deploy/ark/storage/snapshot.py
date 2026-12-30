"""把合并后的方舟 Bundles 目录校验并发布为只读游戏资源快照。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile


HOT_NAME = "hot_update_list.json"
PERSISTENT_NAME = "persistent_res_list.json"
ALLOWED = (".ab", ".idx", ".bin", ".usm")
MANIFEST_LIMIT = 64 * 1024 * 1024
COPY_CHUNK = 1024 * 1024
FILE_MODE = 0o644
DIR_MODE = 0o755
POSIX = os.name == "posix"
FULL_MD5 = re.compile(r"[0-9a-f]{32}")
SHORT_MD5 = re.compile(r"[0-9a-f]{4}")
ROOT_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
DIR_FLAGS = ROOT_FLAGS | getattr(os, "O_NOFOLLOW", 0)
FILE_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
CREATE_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)


class SnapshotError(Exception):
    pass


def _fail(message: str):
    raise SnapshotError(f"{message}；修正后重试。")


def _reason(exc: OSError) -> str:
    if exc.errno == errno.ELOOP:
        return "路径含符号链接"
    if exc.errno == errno.ENOENT:
        return "文件不存在"
    if exc.errno == errno.ENOTDIR:
        return "父路径不是目录"
    return exc.strerror or str(exc)


def _is_link(st: os.stat_result) -> bool:
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & reparse)


def _open_root(root: str):
    try:
        st = os.lstat(root)
    except OSError as exc:
        _fail(f"源目录 {root} 无法访问：{_reason(exc)}")
    if _is_link(st):
        _fail(f"源路径 {root} 是符号链接或重解析点")
    if not stat.S_ISDIR(st.st_mode):
        _fail(f"源路径 {root} 不是目录")
    if not POSIX:
        return None
    try:
        fd = os.open(root, ROOT_FLAGS | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        _fail(f"源目录 {root} 无法打开：{_reason(exc)}")
    opened = os.fstat(fd)
    if (opened.st_dev, opened.st_ino) != (st.st_dev, st.st_ino):
        os.close(fd)
        _fail("源目录在打开时发生变化")
    return fd


def _open_regular(root: str, root_fd, name: str):
    parts = name.split("/")
    if POSIX:
        parent_fd = os.dup(root_fd)
        try:
            for part in parts[:-1]:
                try:
                    child_fd = os.open(part, DIR_FLAGS, dir_fd=parent_fd)
                except OSError as exc:
                    _fail(f"无法进入源资源 {name} 的目录：{_reason(exc)}")
                os.close(parent_fd)
                parent_fd = child_fd
            try:
                fd = os.open(parts[-1], FILE_FLAGS, dir_fd=parent_fd)
            except OSError as exc:
                _fail(f"无法读取源资源 {name}：{_reason(exc)}")
        finally:
            os.close(parent_fd)
    else:
        # shortcut: 非 POSIX 只用逐级 lstat 防链接，仅供本地测试；板端走 openat/O_NOFOLLOW。
        current = root
        for part in parts[:-1]:
            current = os.path.join(current, part)
            try:
                st = os.lstat(current)
            except OSError as exc:
                _fail(f"无法进入源资源 {name} 的目录：{_reason(exc)}")
            if _is_link(st):
                _fail(f"源资源 {name} 的路径含符号链接")
            if not stat.S_ISDIR(st.st_mode):
                _fail(f"源资源 {name} 的父路径不是目录")
        current = os.path.join(current, parts[-1])
        try:
            st = os.lstat(current)
        except OSError as exc:
            _fail(f"无法读取源资源 {name}：{_reason(exc)}")
        if _is_link(st):
            _fail(f"源资源 {name} 的路径含符号链接")
        if not stat.S_ISREG(st.st_mode):
            _fail(f"源资源 {name} 不是普通文件（拒绝符号链接、目录或特殊文件）")
        try:
            fd = os.open(current, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0))
        except OSError as exc:
            _fail(f"无法读取源资源 {name}：{_reason(exc)}")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            _fail(f"源资源 {name} 不是普通文件（拒绝符号链接、目录或特殊文件）")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 对象字段重复：{key}")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"不支持的 JSON 数值：{value}")


def _parse_manifest(raw: bytes, filename: str):
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        _fail(f"清单 {filename} 不是 UTF-8 文本")
    try:
        return json.loads(text, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        _fail(f"解析清单 {filename} 失败：{exc}")


def _validate_manifest(data, filename: str) -> dict:
    if type(data) is not dict:
        _fail(f"清单 {filename} 顶层必须是 JSON 对象")
    if not isinstance(data.get("manifestName"), str) or not data["manifestName"]:
        _fail(f"清单 {filename} 缺少有效的 manifestName")
    version = data.get("manifestVersion")
    if isinstance(version, bool) or not isinstance(version, (str, int)) or version == "":
        _fail(f"清单 {filename} 缺少有效的 manifestVersion")
    if filename == HOT_NAME:
        version_id = data.get("versionId")
        if isinstance(version_id, bool) or not isinstance(version_id, (str, int)) or version_id == "":
            _fail(f"清单 {filename} 缺少有效的 versionId")
        if type(data.get("packInfos")) is not list:
            _fail(f"清单 {filename} 缺少 packInfos 列表")
    ab_infos = data.get("abInfos")
    if type(ab_infos) is not list:
        _fail(f"清单 {filename} 缺少 abInfos 列表")
    entries = {}
    for index, entry in enumerate(ab_infos, 1):
        if type(entry) is not dict:
            _fail(f"清单 {filename} 的 abInfos 第 {index} 项不是对象")
        name = entry.get("name")
        md5 = entry.get("md5")
        item_hash = entry.get("hash")
        size = entry.get("abSize")
        if not isinstance(name, str) or not name:
            _fail(f"清单 {filename} 的 abInfos 第 {index} 项缺少有效 name")
        if not isinstance(md5, str) or not md5:
            _fail(f"清单 {filename} 的 abInfos 第 {index} 项缺少有效 md5")
        if not isinstance(item_hash, str) or not item_hash:
            _fail(f"清单 {filename} 的 abInfos 第 {index} 项缺少有效 hash")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            _fail(f"清单 {filename} 的 abInfos 第 {index} 项缺少有效 abSize")
        if name in entries:
            _fail(f"清单 {filename} 的 abInfos 资源名重复")
        entries[name] = entry
    return entries


def _read_manifest(root: str, root_fd, filename: str):
    fd, st = _open_regular(root, root_fd, filename)
    try:
        if st.st_size > MANIFEST_LIMIT:
            _fail(f"清单 {filename} 超过 {MANIFEST_LIMIT} 字节上限")
        chunks = []
        total = 0
        while True:
            try:
                chunk = os.read(fd, 1 << 20)
            except OSError as exc:
                _fail(f"读取清单 {filename} 失败：{_reason(exc)}")
            if not chunk:
                break
            total += len(chunk)
            if total > MANIFEST_LIMIT:
                _fail(f"清单 {filename} 超过 {MANIFEST_LIMIT} 字节上限")
            chunks.append(chunk)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    return raw, _validate_manifest(_parse_manifest(raw, filename), filename)


def _safe_parts(name: str):
    if "\\" in name or ":" in name or any(ord(char) < 32 or ord(char) == 127 for char in name):
        _fail("资源路径含不允许的字符")
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _fail("资源路径必须是目录内的相对路径")
    return parts


def _anon_bin(name: str) -> bool:
    return name.startswith("anon/") and name.endswith(".bin") and "/" not in name[5:]


def _fingerprint(name: str, persistent: dict, hot: dict):
    if persistent["abSize"] != hot["abSize"]:
        _fail(f"资源 {name} 的大小与热清单不一致")
    if persistent["hash"].lower() != hot["hash"].lower():
        _fail(f"资源 {name} 的 hash 与热清单不一致")
    p_md5 = persistent["md5"].lower()
    h_md5 = hot["md5"].lower()
    if FULL_MD5.fullmatch(p_md5) and FULL_MD5.fullmatch(h_md5):
        if p_md5 != h_md5:
            _fail(f"资源 {name} 的 MD5 与热清单不一致")
        return persistent["abSize"], p_md5
    if _anon_bin(name):
        if SHORT_MD5.fullmatch(p_md5) and p_md5 == h_md5:
            return persistent["abSize"], None
        if FULL_MD5.fullmatch(p_md5) and SHORT_MD5.fullmatch(h_md5) and p_md5.startswith(h_md5):
            return persistent["abSize"], p_md5
        if SHORT_MD5.fullmatch(p_md5) and FULL_MD5.fullmatch(h_md5) and h_md5.startswith(p_md5):
            return persistent["abSize"], h_md5
    _fail(f"资源 {name} 的 MD5 格式无效或与热清单不一致")


def _prepare(persistent: dict, hot: dict):
    selected = []
    names = {}
    for name, entry in persistent.items():
        if not name.endswith(ALLOWED):
            continue
        _safe_parts(name)
        hot_entry = hot.get(name)
        if hot_entry is None:
            _fail(f"持久资源 {name} 不在热清单中")
        size, expected_md5 = _fingerprint(name, entry, hot_entry)
        key = os.path.normcase(name)
        if key in names:
            _fail("持久清单中的资源名在目标文件系统上冲突")
        names[key] = name
        selected.append((name, size, expected_md5))
    return selected


def _load_bundle(root: str, root_fd):
    hot_raw, hot = _read_manifest(root, root_fd, HOT_NAME)
    persistent_raw, persistent = _read_manifest(root, root_fd, PERSISTENT_NAME)
    return hot_raw, persistent_raw, _prepare(persistent, hot)


def _write_all(fd: int, data: bytes, name: str):
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except OSError as exc:
            _fail(f"写入暂存资源 {name} 失败：{_reason(exc)}")
        if written <= 0:
            _fail(f"写入暂存资源 {name} 失败：没有写入任何数据")
        view = view[written:]


def _copy_checked(src_fd: int, name: str, size: int, expected_md5, dst_fd):
    digest = hashlib.md5() if expected_md5 is not None else None
    total = 0
    while True:
        try:
            chunk = os.read(src_fd, COPY_CHUNK)
        except OSError as exc:
            _fail(f"读取源资源 {name} 失败：{_reason(exc)}")
        if not chunk:
            break
        total += len(chunk)
        if total > size:
            _fail(f"源资源 {name} 的实际大小超过清单值")
        if digest is not None:
            digest.update(chunk)
        if dst_fd is not None:
            _write_all(dst_fd, chunk, name)
    if total != size:
        _fail(f"源资源 {name} 的大小与清单不一致（清单 {size}，实际 {total}）")
    if digest is not None and digest.hexdigest() != expected_md5:
        _fail(f"源资源 {name} 的实际 MD5 与清单不一致")


def _check_size(name: str, expected: int, st: os.stat_result):
    if st.st_size != expected:
        _fail(f"源资源 {name} 的大小与清单不一致（清单 {expected}，实际 {st.st_size}）")


def _make_parent(stage: str, parts):
    current = stage
    for part in parts[:-1]:
        current = os.path.join(current, part)
        try:
            os.mkdir(current, DIR_MODE)
        except FileExistsError:
            pass
        except OSError as exc:
            _fail(f"创建暂存目录失败：{_reason(exc)}")
        try:
            st = os.lstat(current)
        except OSError as exc:
            _fail(f"检查暂存目录失败：{_reason(exc)}")
        if not stat.S_ISDIR(st.st_mode) or _is_link(st):
            _fail("暂存目录中出现链接或非目录")
        os.chmod(current, DIR_MODE)


def _create(path: str, name: str) -> int:
    try:
        return os.open(path, CREATE_FLAGS, FILE_MODE)
    except OSError as exc:
        _fail(f"创建暂存资源 {name} 失败：{_reason(exc)}")


def _copy_manifest(stage: str, filename: str, raw: bytes):
    dest = os.path.join(stage, filename)
    fd = _create(dest, filename)
    try:
        _write_all(fd, raw, filename)
    finally:
        os.close(fd)
    os.chmod(dest, FILE_MODE)


def _copy_plan(root: str, root_fd, stage: str, plan):
    for name, size, expected_md5 in plan:
        parts = _safe_parts(name)
        src_fd, st = _open_regular(root, root_fd, name)
        try:
            _check_size(name, size, st)
            _make_parent(stage, parts)
            dest = os.path.join(stage, *parts)
            dst_fd = _create(dest, name)
            try:
                _copy_checked(src_fd, name, size, expected_md5, dst_fd)
            finally:
                os.close(dst_fd)
            os.chmod(dest, FILE_MODE)
        finally:
            os.close(src_fd)


def _verify_plan(root: str, root_fd, plan):
    for name, size, expected_md5 in plan:
        src_fd, st = _open_regular(root, root_fd, name)
        try:
            _check_size(name, size, st)
            _copy_checked(src_fd, name, size, expected_md5, None)
        finally:
            os.close(src_fd)


def _normal_path(path) -> str:
    return os.path.realpath(os.path.abspath(os.fsdecode(os.fspath(path))))


def _within(path: str, root: str) -> bool:
    a, b = os.path.normcase(path), os.path.normcase(root)
    try:
        return os.path.commonpath((a, b)) == b
    except ValueError:
        return False


def verify(source) -> int:
    """只读校验目录内的两份清单及其持久资源。"""
    root = os.path.abspath(os.fsdecode(os.fspath(source)))
    root_fd = _open_root(root)
    try:
        _, _, plan = _load_bundle(root, root_fd)
        _verify_plan(root, root_fd, plan)
    finally:
        if root_fd is not None:
            os.close(root_fd)
    return len(plan)


def publish(source, target) -> int:
    """校验后把快照发布到不存在的新目录；失败不留下目标目录。"""
    root = os.path.abspath(os.fsdecode(os.fspath(source)))
    root_real = os.path.realpath(root)
    requested = os.path.abspath(os.fsdecode(os.fspath(target)))
    if os.path.lexists(requested):
        _fail("发布失败：目标已存在，拒绝覆盖")
    parent = _normal_path(os.path.dirname(requested))
    leaf = os.path.basename(requested)
    if not leaf or leaf in (".", ".."):
        _fail("发布失败：目标目录名无效")
    target_path = os.path.join(parent, leaf)
    if os.path.lexists(target_path):
        _fail("发布失败：目标已存在，拒绝覆盖")
    if not os.path.isdir(parent):
        _fail("发布失败：目标父目录不存在或不是目录")
    if _within(target_path, root_real) or _within(root_real, target_path):
        _fail("发布失败：源目录与目标目录不能互相包含")
    root_fd = _open_root(root)
    staging = None
    try:
        hot_raw, persistent_raw, plan = _load_bundle(root, root_fd)
        try:
            staging = tempfile.mkdtemp(prefix=".snapshot-", dir=parent)
        except OSError as exc:
            _fail(f"创建暂存目录失败：{_reason(exc)}")
        try:
            _copy_manifest(staging, HOT_NAME, hot_raw)
            _copy_manifest(staging, PERSISTENT_NAME, persistent_raw)
            _copy_plan(root, root_fd, staging, plan)
            os.chmod(staging, DIR_MODE)
            if os.path.lexists(target_path):
                _fail("发布失败：目标在发布期间出现，拒绝覆盖")
            try:
                os.rename(staging, target_path)
            except OSError as exc:
                _fail(f"发布目标失败：{_reason(exc)}")
            staging = None
        except BaseException:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            raise
    finally:
        if root_fd is not None:
            os.close(root_fd)
    return len(plan)


USAGE = "用法：python snapshot.py <Bundles目录> [<新目标Bundles目录>]"


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) not in (1, 2):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        if len(args) == 1:
            count = verify(args[0])
            print(f"校验通过：{count} 个资源，2 个清单。")
        else:
            count = publish(args[0], args[1])
            print(f"已发布：{count} 个资源，2 个清单 -> {args[1]}")
    except SnapshotError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"失败：文件操作失败（{exc.strerror or exc}）；修正后重试。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
