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
OVERLAY_META = ("trusted.overlay.", "user.overlay.")
OVERLAY_PATH_META = ("redirect", "metacopy")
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
    if exc.errno == errno.EXDEV:
        return "源与目标不在同一文件系统，不能硬链接（禁用复制降级）"
    if exc.errno == errno.ENOENT:
        return "文件不存在"
    if exc.errno == errno.ENOTDIR:
        return "父路径不是目录"
    return exc.strerror or str(exc)


def _is_link(st: os.stat_result) -> bool:
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & reparse)


def _overlay_attrs(fd: int, label: str):
    if not hasattr(os, "listxattr"):
        return []
    try:
        names = os.listxattr(fd)
    except OSError as exc:
        _fail(f"无法读取 {label} 的扩展属性：{_reason(exc)}")
    return [name.decode("utf-8", "replace") if isinstance(name, bytes) else name for name in names]


def _check_upper_dir(fd: int, name: str):
    for attr in _overlay_attrs(fd, f"upper 路径 {name}"):
        if attr.startswith(OVERLAY_META) and attr.endswith(OVERLAY_PATH_META):
            _fail(f"upper 路径 {name} 带 OverlayFS 特殊元数据 {attr}，拒绝发布")


def _check_upper_file(fd: int, st: os.stat_result, name: str):
    if st.st_nlink != 1:
        _fail(f"upper 文件 {name} 有 {st.st_nlink} 个硬链接（要求单链接），拒绝硬链接")
    for attr in _overlay_attrs(fd, f"upper 文件 {name}"):
        # 内核复制旧文件到写层时记录来源。它不重定向正文，脱离写层后清除。
        if attr == "trusted.overlay.origin":
            continue
        if attr.startswith(OVERLAY_META):
            _fail(f"upper 文件 {name} 带 OverlayFS 特殊元数据 {attr}，拒绝硬链接")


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


def _open_regular(root: str, root_fd, name: str, missing_ok: bool = False, check_overlay_dirs: bool = False):
    parts = name.split("/")
    if POSIX:
        parent_fd = os.dup(root_fd)
        try:
            for part in parts[:-1]:
                try:
                    child_fd = os.open(part, DIR_FLAGS, dir_fd=parent_fd)
                except OSError as exc:
                    if missing_ok and exc.errno == errno.ENOENT:
                        return None, None
                    _fail(f"无法进入源资源 {name} 的目录：{_reason(exc)}")
                try:
                    if check_overlay_dirs:
                        _check_upper_dir(child_fd, name)
                except BaseException:
                    os.close(child_fd)
                    raise
                os.close(parent_fd)
                parent_fd = child_fd
            try:
                # 先拒绝字符设备（包括 OverlayFS 白化）和 FIFO，不对特殊文件做 open。
                mode = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode):
                    _fail(f"源资源 {name} 的路径含符号链接")
                if not stat.S_ISREG(mode):
                    _fail(f"源资源 {name} 不是普通文件")
                fd = os.open(parts[-1], FILE_FLAGS, dir_fd=parent_fd)
            except OSError as exc:
                if missing_ok and exc.errno == errno.ENOENT:
                    return None, None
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
                if missing_ok and exc.errno == errno.ENOENT:
                    return None, None
                _fail(f"无法进入源资源 {name} 的目录：{_reason(exc)}")
            if _is_link(st):
                _fail(f"源资源 {name} 的路径含符号链接")
            if not stat.S_ISDIR(st.st_mode):
                _fail(f"源资源 {name} 的父路径不是目录")
        current = os.path.join(current, parts[-1])
        try:
            st = os.lstat(current)
        except OSError as exc:
            if missing_ok and exc.errno == errno.ENOENT:
                return None, None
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


def _read_once(fd: int, name: str, size: int, expected_md5) -> str:
    """流式读取一次，核对大小与完整 MD5（expected_md5 为空时只核对大小），返回实际 MD5。"""
    digest = hashlib.md5()
    total = 0
    while True:
        try:
            chunk = os.read(fd, COPY_CHUNK)
        except OSError as exc:
            _fail(f"读取源资源 {name} 失败：{_reason(exc)}")
        if not chunk:
            break
        total += len(chunk)
        if total > size:
            _fail(f"源资源 {name} 的实际大小超过清单值")
        digest.update(chunk)
    actual = digest.hexdigest()
    if total != size:
        _fail(f"源资源 {name} 的大小与清单不一致（清单 {size}，实际 {total}）")
    if expected_md5 is not None and actual != expected_md5:
        _fail(f"源资源 {name} 的实际 MD5 与清单不一致")
    return actual


def _read_small(fd: int, filename: str) -> bytes:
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
    return b"".join(chunks)


def _identity(st: os.stat_result):
    return (st.st_dev, st.st_ino, st.st_size, st.st_nlink, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_uid, st.st_gid)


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


def _link_verified(root: str, root_fd, name: str, dest: str, expected):
    fd, st = _open_regular(root, root_fd, name)
    try:
        if _identity(st) != expected:
            _fail(f"源文件 {name} 在校验后发生变化，拒绝链接")
        try:
            if POSIX:
                os.link(name, dest, src_dir_fd=root_fd, follow_symlinks=False)
            else:
                os.link(os.path.join(root, *name.split("/")), dest)
        except OSError as exc:
            _fail(f"硬链接 {name} 到暂存目标失败：{_reason(exc)}")
        try:
            linked_st = os.lstat(dest)
        except OSError as exc:
            _fail(f"无法核对暂存文件 {name}：{_reason(exc)}")
        if not stat.S_ISREG(linked_st.st_mode) or (linked_st.st_dev, linked_st.st_ino) != (st.st_dev, st.st_ino):
            _fail(f"暂存文件 {name} 不是已校验源文件的硬链接，拒绝发布")
    finally:
        os.close(fd)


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


def incremental(view, lower, upper, target, uid) -> dict:
    """把停机更新机的 upper 与公共 lower 的增量结果硬链接到不存在的 target。

    未变资源与清单硬链接 lower；变更资源与清单只硬链接 upper 中的单链接普通文件，
    不复制降级。全部未变时不创建 target。reused/promoted 为各文件逻辑字节数（含清单）。
    """
    if isinstance(uid, bool) or not isinstance(uid, int) or not 0 <= uid < 1 << 32:
        _fail("更新机 uid 必须是非负整数")
    roots = [os.path.abspath(os.fsdecode(os.fspath(path))) for path in (view, lower, upper)]
    requested = os.path.abspath(os.fsdecode(os.fspath(target)))
    if os.path.lexists(requested):
        _fail("增量发布失败：目标已存在，拒绝覆盖")
    parent = _normal_path(os.path.dirname(requested))
    leaf = os.path.basename(requested)
    if not leaf or leaf in (".", ".."):
        _fail("增量发布失败：目标目录名无效")
    target_path = os.path.join(parent, leaf)
    if os.path.lexists(target_path):
        _fail("增量发布失败：目标已存在，拒绝覆盖")
    if not os.path.isdir(parent):
        _fail("增量发布失败：目标父目录不存在或不是目录")
    reals = [_normal_path(path) for path in roots]
    for index, real in enumerate(reals):
        for other in reals[index + 1:]:
            if _within(real, other) or _within(other, real):
                _fail("增量发布失败：视图、lower、upper 目录不能相同或互相包含")
        if _within(target_path, real) or _within(real, target_path):
            _fail("增量发布失败：源目录与目标目录不能互相包含")
    try:
        parent_dev = os.stat(parent).st_dev
    except OSError as exc:
        _fail(f"增量发布失败：目标父目录无法访问：{_reason(exc)}")
    view_fd = _open_root(roots[0])
    lower_fd = upper_fd = None
    try:
        lower_fd = _open_root(roots[1])
        upper_fd = _open_root(roots[2])
        if POSIX and os.lstat(roots[2]).st_uid != uid:
            _fail(f"upper 目录 {roots[2]} 不属于更新机 uid {uid}，拒绝发布")
        if os.lstat(roots[1]).st_dev != parent_dev or os.lstat(roots[2]).st_dev != parent_dev:
            _fail("增量发布失败：lower、upper 与目标不在同一文件系统，无法硬链接")
        hot_raw, persistent_raw, plan = _load_bundle(roots[0], view_fd)
        links, cleanup, linked = [], [], []
        reused = promoted = 0
        changed = False
        for filename, raw in ((HOT_NAME, hot_raw), (PERSISTENT_NAME, persistent_raw)):
            manifest_fd, manifest_st = _open_regular(roots[1], lower_fd, filename)
            try:
                lower_raw = _read_small(manifest_fd, filename)
            finally:
                os.close(manifest_fd)
            upper_manifest_fd, upper_manifest_st = _open_regular(
                roots[2], upper_fd, filename, missing_ok=True, check_overlay_dirs=True
            )
            if upper_manifest_fd is not None:
                try:
                    _check_upper_file(upper_manifest_fd, upper_manifest_st, filename)
                    if _read_small(upper_manifest_fd, filename) != raw:
                        _fail(f"upper 清单 {filename} 与合并视图不一致")
                finally:
                    os.close(upper_manifest_fd)
                cleanup.append(filename)
            if raw == lower_raw:
                links.append(("lower", filename, _identity(manifest_st), len(raw)))
                reused += len(raw)
            elif upper_manifest_fd is not None:
                links.append(("upper", filename, _identity(upper_manifest_st), len(raw)))
                linked.append(filename)
                promoted += len(raw)
                changed = True
            else:
                _fail(f"清单 {filename} 在合并视图中与 lower 不同，但 upper 中没有该文件")
        for name, size, expected_md5 in plan:
            view_fd_one, view_st = _open_regular(roots[0], view_fd, name)
            os.close(view_fd_one)
            _check_size(name, size, view_st)
            source_fd, source_st = _open_regular(
                roots[2], upper_fd, name, missing_ok=True, check_overlay_dirs=True
            )
            if source_fd is None:
                # upper 没有该路径：视图里就是 lower 的文件，只读 lower 一次核对清单，不重复读 view。
                lower_fd_one, lower_st = _open_regular(roots[1], lower_fd, name)
                try:
                    _check_size(name, size, lower_st)
                    _read_once(lower_fd_one, name, size, expected_md5)
                finally:
                    os.close(lower_fd_one)
                links.append(("lower", name, _identity(lower_st), size))
                reused += size
                continue
            try:
                _check_upper_file(source_fd, source_st, name)
                if source_st.st_size != size:
                    _fail(f"upper 资源 {name} 的大小与清单不一致（清单 {size}，实际 {source_st.st_size}）")
                source_md5 = _read_once(source_fd, name, size, expected_md5)
            finally:
                os.close(source_fd)
            same_as_lower = False
            lower_fd_one, lower_st = _open_regular(roots[1], lower_fd, name, missing_ok=True)
            if lower_fd_one is not None:
                try:
                    if lower_st.st_size == size:
                        same_as_lower = _read_once(lower_fd_one, name, size, None) == source_md5
                finally:
                    os.close(lower_fd_one)
            cleanup.append(name)
            if same_as_lower:
                links.append(("lower", name, _identity(lower_st), size))
                reused += size
            else:
                links.append(("upper", name, _identity(source_st), size))
                linked.append(name)
                promoted += size
                changed = True
        if not changed:
            return {"reused": 0, "promoted": 0, "unchanged": True, "cleanup": cleanup, "linked": []}
        try:
            os.mkdir(target_path, DIR_MODE)
        except FileExistsError:
            _fail("增量发布失败：目标已存在，拒绝覆盖")
        except OSError as exc:
            _fail(f"创建暂存目标失败：{_reason(exc)}")
        try:
            os.chmod(target_path, DIR_MODE)
            for source, name, identity, _ in links:
                parts = _safe_parts(name)
                _make_parent(target_path, parts)
                dest = os.path.join(target_path, *parts)
                if source == "lower":
                    _link_verified(roots[1], lower_fd, name, dest, identity)
                else:
                    _link_verified(roots[2], upper_fd, name, dest, identity)
        except BaseException:
            shutil.rmtree(target_path, ignore_errors=True)
            raise
        return {"reused": reused, "promoted": promoted, "unchanged": False, "cleanup": cleanup, "linked": linked}
    finally:
        for fd in (upper_fd, lower_fd, view_fd):
            if fd is not None:
                os.close(fd)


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
