#!/usr/bin/env python3
"""从同版本受管实例只读提取用户应用，按包原子发布到预装目录。"""
from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile


VERSIONS = ('12', '16')
EXCLUDED = frozenset(('com.termux', 'com.hypergryph.arknights'))
ACTIONS = ('add', 'update', 'delete')
PACKAGE = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+')
SAFE_PART = re.compile(r'[A-Za-z0-9._=~+@-]+')
ABI = re.compile(r'[a-z][a-z0-9_]{0,15}')
LIBRARY = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._+-]*\.so')
MAX_MANIFEST = 8 * 1024 * 1024
MAX_SIGNATURE_FILE = 2 * 1024 * 1024
BOOT_TIMEOUT = 120
SIGNATURE_MAGIC = b'APK Sig Block 42'
SIGNATURE_IDS = {0x7109871a: 'v2', 0xf05368c0: 'v3'}


class PublishError(RuntimeError):
    pass


def _fail(step, reason, retry='请核对后重试。'):
    raise PublishError(f'{step}失败：{reason}。{retry}')


def _run(args, label, timeout=30):
    try:
        return subprocess.check_output(args, text=True, stderr=subprocess.PIPE,
                                       stdin=subprocess.DEVNULL, timeout=timeout)
    except FileNotFoundError:
        _fail(label, '找不到 docker 命令', '请在受管主机上运行并确认命令可用后重试。')
    except subprocess.TimeoutExpired:
        _fail(label, 'Docker 命令超时', '请检查实例状态后重试。')
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or '').strip().splitlines()
        detail = detail[-1][:200] if detail else f'退出码 {exc.returncode}'
        _fail(label, detail, '请核对实例状态后重试。')


def _root_dir(value, label):
    try:
        path = Path(value).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        _fail(label, f'路径不存在或无法访问（{exc}）', '请核对参数后重试。')
    if not path.is_dir():
        _fail(label, '路径不是目录', '请核对参数后重试。')
    return path


def _overlap(path, data_root):
    try:
        common = Path(os.path.commonpath((str(path), str(data_root))))
    except ValueError:
        return False
    return common in (path, data_root)


def _ensure_dir(parent, name):
    path = parent / name
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        try:
            os.mkdir(path, 0o755)
        except FileExistsError:
            pass
        else:
            os.chmod(path, 0o755)
            return path
        info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        _fail('准备预装目录', f'{path} 不是真实目录', '请移除同名链接或文件后重试。')
    return path


def _mount_points():
    try:
        lines = Path('/proc/self/mountinfo').read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return ()
    def decode(value):
        return re.sub(r'\\([0-7]{3})', lambda m: chr(int(m.group(1), 8)), value)
    return tuple(Path(decode(line.split()[4])) for line in lines if len(line.split()) >= 5)


def _check_unmounted(path):
    for mount in _mount_points():
        if mount == path or path in mount.parents:
            _fail('检查预装目录', f'{path} 本身是挂载点或包含已挂载内容',
                  '为保护运行实例和已有挂载，未做修改；请改在未挂载的预装目录发布后重试。')


def _check_target_free(target):
    try:
        os.lstat(target)
    except FileNotFoundError:
        return
    _fail('检查发布目标', f'{target} 已存在同名文件、目录、链接或挂载点',
          '为保护旧数据未做修改；请先人工核对并备份后重试。')


def _validate_package(package):
    if (not isinstance(package, str) or len(package) > 255
            or not PACKAGE.fullmatch(package)):
        _fail('核验包名', '包名格式不合法',
              '请传入以字母开头、至少两段的 Android 包名后重试。')
    if package in EXCLUDED:
        _fail('核验包名', f'不支持发布保留应用 {package}', '请换一个普通用户应用。')
    return package


def _walk_source(root, parts, final):
    path = root
    for index, part in enumerate(parts):
        if part in ('', '.', '..') or not SAFE_PART.fullmatch(part):
            _fail('核验源路径', f'路径片段 {part!r} 不合法', '请检查实例中的应用安装路径。')
        path = path / part
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            _fail('核验源路径', f'{path} 是符号链接', '为避免逃逸到个人数据区，请修复应用安装目录后重试。')
        if index + 1 < len(parts):
            if not stat.S_ISDIR(info.st_mode):
                _fail('核验源路径', f'{path} 不是目录', '请检查应用安装目录后重试。')
        elif final == 'dir' and not stat.S_ISDIR(info.st_mode):
            _fail('核验源路径', f'{path} 不是目录', '请检查应用安装目录后重试。')
    return path


def _open_regular(root, parts, label):
    flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_BINARY', 0)
    try:
        if os.name == 'posix':
            dir_flags = flags | os.O_DIRECTORY
            fd = os.open(root, dir_flags)
            try:
                for part in parts[:-1]:
                    nxt = os.open(part, dir_flags | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = nxt
                file_fd = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            finally:
                os.close(fd)
        else:
            file_fd = os.open(_walk_source(root, parts, 'file'), flags)
    except OSError as exc:
        _fail(label, f'路径缺失、含符号链接或无法访问（{exc.strerror or exc}）',
              '请确认应用完整且路径未被替换后重试。')
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            _fail(label, '路径不是普通文件', '请检查应用安装内容后重试。')
        return file_fd, info
    except BaseException:
        os.close(file_fd)
        raise


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _instance_config(manager, name, version, expected_data):
    label = '读取实例配置'
    try:
        fd, _ = _open_regular(manager, (name, '.env'), label)
    except PublishError:
        _fail('核验受管实例', f'{manager / name / ".env"} 缺失或不可安全读取',
              '请确认实例名和权限后重试。')
    try:
        with os.fdopen(fd, encoding='utf-8') as file:
            settings = dict(line.rstrip('\r\n').split('=', 1) for line in file if '=' in line)
    except (OSError, UnicodeError) as exc:
        _fail(label, f'内容不是可读取的 UTF-8 配置（{exc}）',
              '请修复实例的 .env 文件后重试。')
    if settings.get('ANDROID_VERSION') != version:
        _fail('核验受管实例', f'{name}/.env 的 ANDROID_VERSION 不是 {version}',
              '请选择与实例一致的安卓版本。')
    if settings.get('COMPOSE_PROJECT_NAME') != name.lower():
        _fail('核验受管实例', f'{name}/.env 的 COMPOSE_PROJECT_NAME 不匹配', '请修复实例配置后重试。')
    if settings.get('INSTANCE_NAME', name) != name:
        _fail('核验受管实例', f'{name}/.env 的 INSTANCE_NAME 不匹配', '请修复实例配置后重试。')
    if 'DATA_DIR' in settings and os.path.normpath(settings['DATA_DIR']) != str(expected_data):
        _fail('核验受管实例', f'{name}/.env 的 DATA_DIR 与传入的 DATA_ROOT 不一致',
              '请核对数据盘和 DATA_ROOT 后重试。')


def _check_instance(manager, data_root, version):
    name = f'xiaozhu-Android{version}'
    expected_data = data_root / name / 'data'
    try:
        _walk_source(data_root, (name, 'data'), 'dir')
    except (FileNotFoundError, PublishError) as exc:
        _fail('核验实例 /data', f'找不到安全的 {expected_data}（{exc}）',
              '请核对外置数据盘、DATA_ROOT 和实例数据目录后重试。')
    _instance_config(manager, name, version, expected_data)
    output = _run(['docker', 'inspect', '--type', 'container', name], '核验 Docker 实例')
    try:
        detail = json.loads(output)
        if not isinstance(detail, list) or len(detail) != 1:
            raise ValueError('返回的实例数量不是 1')
        detail = detail[0]
    except (ValueError, TypeError) as exc:
        _fail('核验 Docker 实例', f'无法解析 inspect 结果（{exc}）', '请检查 Docker 后重试。')
    labels = (detail.get('Config') or {}).get('Labels') or {}
    state = detail.get('State') or {}
    mounts = detail.get('Mounts') or []
    if (detail.get('Name') != '/' + name
            or labels.get('com.docker.compose.project') != name.lower()
            or labels.get('com.docker.compose.service') != 'android'):
        _fail('核验 Docker 实例', '容器名或 Compose 身份不是受管的同版本实例',
              '请由管理脚本展开实例后重试。')
    if (state.get('Running') is not True or state.get('Status') != 'running'
            or type(state.get('Pid')) is not int or state['Pid'] <= 0):
        _fail('核验 Docker 实例', f'{name} 不在运行中', '请先正常启动实例，确认安卓就绪后重试。')
    data_mounts = [item for item in mounts
                   if isinstance(item, dict) and item.get('Destination') == '/data']
    if len(data_mounts) != 1:
        _fail('核验实例 /data', f'应有一个 /data 挂载，实际为 {len(data_mounts)} 个',
              '请修复实例挂载后重试。')
    if any(isinstance(item, dict) and str(item.get('Destination', '')).startswith('/data/')
           for item in mounts):
        _fail('核验实例 /data', '/data 内还有额外挂载，可能遮蔽应用文件', '请修复实例挂载后重试。')
    mount = data_mounts[0]
    source = mount.get('Source')
    if (mount.get('Type') != 'bind' or mount.get('RW') is not True
            or not isinstance(source, str) or os.path.normpath(source) != str(expected_data)):
        _fail('核验实例 /data', f'/data 不是指向 {expected_data} 的可写 bind 挂载',
              '请核对实例数据目录和数据盘后重试。')
    container_stat = _run(['docker', 'exec', name, 'stat', '-c', '%d:%i', '/data'],
                          '核对容器 /data').strip()
    host_stat = os.stat(expected_data)
    if container_stat != f'{host_stat.st_dev}:{host_stat.st_ino}':
        _fail('核对容器 /data', '容器内 /data 与宿主数据目录的设备和 inode 不一致',
              '请停止变更并检查实例挂载后重试。')
    return name, expected_data


def _list_packages(name, pattern=None):
    args = ['docker', 'exec', name, 'pm', 'list', 'packages', '-3']
    if pattern:
        args.append(pattern)
    output = _run(args, '列举已安装应用')
    packages = set()
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith('package:'):
            _fail('列举已安装应用', '实例返回了无法识别的内容', '请确认安卓包管理器正常后重试。')
        package = line[len('package:'):]
        if len(package) > 255 or not PACKAGE.fullmatch(package):
            _fail('列举已安装应用', f'实例返回了不合法的包名 {package!r}', '请勿继续，检查实例环境后重试。')
        packages.add(package)
    return sorted(packages)


def _choose_package(name, packages, target):
    packages = [package for package in packages if package not in EXCLUDED]
    if not packages:
        _fail('选择应用', f'{name} 中没有可发布的普通用户应用', '请先安装应用后重试。')
    print(f'{name} 中可发布的普通用户应用：')
    for number, package in enumerate(packages, 1):
        print(f'  {number}. {package}')
    while True:
        try:
            choice = input('请输入编号（0 取消）：').strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if choice == '0':
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(packages):
            selected = packages[int(choice) - 1]
            try:
                answer = input(f'将 {selected} 作为普通系统应用发布到 {target.parent}，所有同版实例下次启动时加载。仅发布可信软件，确认？[y/N] ')
            except (EOFError, KeyboardInterrupt):
                print()
                return None
            return selected if answer.strip().lower() in ('y', 'yes', '是') else None
        print('编号无效，请输入列表中的编号，或输入 0 取消。')


def _container_relative(path, package):
    if not path.startswith('/data/'):
        _fail('核验包路径', f'{path} 不在 /data/app 下', '请确认应用为普通用户应用后重试。')
    pieces = path.split('/')
    relative = tuple(pieces[2:])
    if (pieces[:2] != ['', 'data'] or len(relative) < 3 or relative[0] != 'app'
            or any(part in ('', '.', '..') or not SAFE_PART.fullmatch(part) for part in relative)):
        _fail('核验包路径', f'{path} 不是正常的用户应用安装路径', '请确认应用完整后重试。')
    if not relative[-1].endswith('.apk'):
        _fail('核验包路径', f'{path} 不是 APK 文件', '请确认实例返回了正确的安装包。')
    code_name = relative[-2]
    if code_name != package and not code_name.startswith(package + '-'):
        _fail('核验包路径', f'{path} 的目录不属于包 {package}', '请确认应用安装路径后重试。')
    return relative


def _pm_paths(name, package):
    output = _run(['docker', 'exec', name, 'pm', 'path', package], '查询应用安装包')
    paths = []
    for raw in output.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith('package:'):
            _fail('查询应用安装包', '实例返回了无法识别的内容', '请确认应用完整后重试。')
        path = line[len('package:'):]
        if not path.startswith('/'):
            _fail('查询应用安装包', f'{path!r} 不是绝对路径', '请确认应用完整后重试。')
        paths.append(path)
    if not paths:
        _fail('查询应用安装包', f'{name} 中没有 {package}', '请确认应用已安装后重试。')
    if len(set(paths)) != len(paths):
        _fail('查询应用安装包', '实例返回了重复的 APK 路径', '请重新启动实例确认包管理器状态后重试。')
    return paths


def _discover_libs(data_root, code):
    try:
        lib_dir = _walk_source(data_root, code + ('lib',), 'dir')
    except FileNotFoundError:
        return []
    with os.scandir(lib_dir) as iterator:
        abis = sorted(iterator, key=lambda item: item.name)
    libraries = []
    for entry in abis:
        if entry.name == 'oat':
            continue
        if not ABI.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            _fail('核验 native 库', f'lib 下包含无法识别或不安全的条目 {entry.name!r}',
                  '为避免复制 oat 或越界链接，请修复应用安装目录后重试。')
        with os.scandir(entry.path) as iterator:
            files = sorted(iterator, key=lambda item: item.name)
        for item in files:
            if item.name == 'oat':
                continue
            if item.is_symlink() or not item.is_file(follow_symlinks=False):
                _fail('核验 native 库', f'lib/{entry.name} 下包含链接或非普通文件 {item.name!r}',
                      '请修复应用安装目录后重试。')
            if not LIBRARY.fullmatch(item.name):
                _fail('核验 native 库', f'lib/{entry.name}/{item.name} 不是可发布的 .so',
                      '请确认应用使用标准 native 库布局后重试。')
            libraries.append(code + ('lib', entry.name, item.name))
    return libraries


def _collect_package(data_root, package, paths):
    relatives = [_container_relative(path, package) for path in paths]
    code = relatives[0][:-1]
    if any(relative[:-1] != code for relative in relatives):
        _fail('核验包路径', '同一个应用的 APK 不在同一安装目录', '请确认应用未在更新后重试。')
    bases = [relative for relative in relatives if relative[-1] == 'base.apk']
    if len(bases) != 1:
        _fail('核验包路径', f'应恰有一个 base.apk，实际为 {len(bases)} 个', '请确认应用完整后重试。')
    if len({relative[-1] for relative in relatives}) != len(relatives):
        _fail('核验包路径', '多个 APK 使用了相同文件名', '请确认应用未在更新后重试。')
    base = bases[0]
    splits = sorted((relative for relative in relatives if relative != base), key=lambda item: item[-1])
    libraries = _discover_libs(data_root, code)
    expected = {}
    for relative in [base, *splits, *libraries]:
        fd, info = _open_regular(data_root, relative, '读取应用文件')
        os.close(fd)
        expected[relative] = _identity(info)
    return base, splits, libraries, expected


def _copy_file(data_root, relative, identity, destination):
    fd, info = _open_regular(data_root, relative, '读取应用文件')
    try:
        if _identity(info) != identity:
            _fail('读取应用文件', f'{relative[-1]} 在复制前发生变化', '应用可能正在更新，请稍后重试。')
        flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
                 | getattr(os, 'O_NOFOLLOW', 0))
        out = os.open(destination, flags, 0o600)
        try:
            total = 0
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                view = memoryview(chunk)
                while view:
                    written = os.write(out, view)
                    view = view[written:]
            after = os.fstat(fd)
            if total != info.st_size or _identity(after) != identity:
                _fail('读取应用文件', f'{relative[-1]} 在复制过程中发生变化',
                      '应用可能正在更新，请稍后重试。')
            if hasattr(os, 'fchmod'):
                os.fchmod(out, 0o644)
            os.fsync(out)
        finally:
            os.close(out)
    finally:
        os.close(fd)


def _pool_strings(raw, offset, header_size, size, end):
    if header_size < 28:
        raise ValueError('字符串池头过短')
    count, _styles, flags, strings_start, _styles_start = struct.unpack_from('<5I', raw, offset + 8)
    if count > size // 4 or header_size + count * 4 > size or strings_start < header_size:
        raise ValueError('字符串池边界非法')
    start = offset + strings_start
    if start > end:
        raise ValueError('字符串数据越界')
    offsets = struct.unpack_from(f'<{count}I', raw, offset + header_size)
    strings = []
    for item in offsets:
        pos = start + item
        if pos >= end:
            raise ValueError('字符串偏移越界')
        if flags & 0x100:
            first, pos = _length8(raw, pos, end)
            del first
            length, pos = _length8(raw, pos, end)
            if pos + length >= end:
                raise ValueError('UTF-8 字符串越界')
            value = raw[pos:pos + length].decode('utf-8')
            if raw[pos + length] != 0:
                raise ValueError('UTF-8 字符串缺少终止符')
        else:
            length, pos = _length16(raw, pos, end)
            stop = pos + length * 2
            if stop + 2 > end or raw[stop:stop + 2] != b'\0\0':
                raise ValueError('UTF-16 字符串越界或缺少终止符')
            value = raw[pos:stop].decode('utf-16le')
        strings.append(value)
    return strings


def _length8(raw, pos, end):
    if pos >= end:
        raise ValueError('长度字段越界')
    first = raw[pos]
    if first & 0x80:
        if pos + 1 >= end:
            raise ValueError('长度字段越界')
        return ((first & 0x7f) << 8) | raw[pos + 1], pos + 2
    return first, pos + 1


def _length16(raw, pos, end):
    if pos + 2 > end:
        raise ValueError('长度字段越界')
    first = struct.unpack_from('<H', raw, pos)[0]
    if first & 0x8000:
        if pos + 4 > end:
            raise ValueError('长度字段越界')
        return ((first & 0x7fff) << 16) | struct.unpack_from('<H', raw, pos + 2)[0], pos + 4
    return first, pos + 2


def _element(raw, offset, header_size, size, strings):
    ext = offset + header_size
    end = offset + size
    if ext + 20 > end:
        raise ValueError('元素头越界')
    _ns, name_index, attr_start, attr_size, attr_count, *_ = struct.unpack_from('<IIHHHHHH', raw, ext)
    if name_index >= len(strings) or attr_size < 20 or attr_count > 4096:
        raise ValueError('元素属性非法')
    attr_at = ext + attr_start
    if attr_at + attr_count * attr_size > end:
        raise ValueError('元素属性越界')
    attributes = {}
    for index in range(attr_count):
        pos = attr_at + index * attr_size
        _ans, aname, raw_value, _vsize, _res0, value_type, data = struct.unpack_from(
            '<IIIHBBI', raw, pos)
        if aname >= len(strings):
            raise ValueError('属性名越界')
        attributes.setdefault(strings[aname], []).append((raw_value, value_type, data))
    return strings[name_index], attributes


def _string_attr(values, strings):
    if not values or len(values) != 1:
        return None
    raw_value, value_type, data = values[0]
    if raw_value != 0xffffffff:
        return strings[raw_value] if raw_value < len(strings) else None
    if value_type == 0x03 and data < len(strings):
        return strings[data]
    return None


def _int_attr(values, strings):
    if not values or len(values) != 1:
        return None
    raw_value, value_type, data = values[0]
    if raw_value != 0xffffffff:
        text = strings[raw_value] if raw_value < len(strings) else ''
        try:
            return int(text, 10)
        except ValueError:
            return None
    if value_type in (0x10, 0x11):
        return data
    if value_type == 0x03 and data < len(strings):
        try:
            return int(strings[data], 10)
        except ValueError:
            return None
    return None


def _parse_manifest(raw):
    if len(raw) < 8:
        raise ValueError('清单过短')
    kind, header_size, total = struct.unpack_from('<HHI', raw, 0)
    if kind != 0x0003 or header_size != 8 or total > len(raw) or total < header_size:
        raise ValueError('清单文件头非法')
    strings = None
    root = None
    pos = header_size
    while pos < total:
        if pos + 8 > total:
            raise ValueError('清单块头越界')
        chunk_type, chunk_header, chunk_size = struct.unpack_from('<HHI', raw, pos)
        if chunk_size < chunk_header or chunk_header < 8 or pos + chunk_size > total:
            raise ValueError('清单块边界非法')
        if chunk_type == 0x0001:
            strings = _pool_strings(raw, pos, chunk_header, chunk_size, pos + chunk_size)
        elif chunk_type == 0x0102 and root is None:
            if strings is None:
                raise ValueError('元素出现在字符串池之前')
            name, attributes = _element(raw, pos, chunk_header, chunk_size, strings)
            if name != 'manifest':
                raise ValueError('根节点不是 manifest')
            root = attributes
        pos += chunk_size
    if strings is None or root is None:
        raise ValueError('缺少字符串池或 manifest 根节点')
    package = _string_attr(root.get('package'), strings)
    if not package:
        raise ValueError('manifest 缺少 package')
    return {'package': package, 'version_code': _int_attr(root.get('versionCode'), strings)}


def _apk_manifest(path, label):
    try:
        with zipfile.ZipFile(path) as archive:
            entries = [item for item in archive.infolist() if item.filename == 'AndroidManifest.xml']
            if len(entries) != 1 or entries[0].file_size > MAX_MANIFEST:
                raise ValueError('AndroidManifest.xml 缺失、重复或过大')
            with archive.open(entries[0]) as manifest:
                raw = manifest.read(MAX_MANIFEST + 1)
            if len(raw) > MAX_MANIFEST:
                raise ValueError('AndroidManifest.xml 过大')
    except Exception as exc:
        _fail('核验应用清单', f'{label} 不是可读取的 APK（{exc}）',
              '请确认应用文件完整且未被修改后重试。')
    try:
        return _parse_manifest(raw)
    except (ValueError, struct.error, UnicodeDecodeError, IndexError) as exc:
        _fail('核验应用清单', f'{label} 的 AndroidManifest.xml 无法解析（{exc}）',
              '请勿继续使用该应用，稍后重试或换一个应用。')


def _verify_manifests(stage, package, base, splits):
    version = None
    for relative in [base, *splits]:
        label = relative[-1]
        detail = _apk_manifest(stage / label, label)
        if detail['package'] != package:
            _fail('核验应用清单', f'{label} 的包名是 {detail["package"]}，不是 {package}',
                  '安装路径与包名不一致，请确认应用完整后重试。')
        code = detail['version_code']
        if code is None:
            _fail('核验应用清单', f'{label} 缺少 versionCode',
                  '请确认应用完整且未损坏后重试。')
        if version is None:
            version = code
        elif code != version:
            _fail('核验应用清单', f'{label} 的 versionCode 与 base.apk 不一致',
                  '应用可能正在更新，请稍后重试。')
    return version


def _sha256(value):
    return hashlib.sha256(value).digest()


def _der_item(data, offset):
    if offset + 2 > len(data):
        raise ValueError('DER 头越界')
    tag = data[offset]
    first = data[offset + 1]
    pos = offset + 2
    if first & 0x80:
        count = first & 0x7f
        if count == 0 or count > 4 or pos + count > len(data):
            raise ValueError('DER 长度非法')
        length = int.from_bytes(data[pos:pos + count], 'big')
        pos += count
    else:
        length = first
    end = pos + length
    if end > len(data):
        raise ValueError('DER 内容越界')
    return tag, data[pos:end], end


def _der_children(data):
    result = []
    pos = 0
    while pos < len(data):
        start = pos
        tag, value, pos = _der_item(data, pos)
        result.append((tag, value, data[start:pos]))
    return result


def _v1_signers(blob):
    tag, content, _ = _der_item(blob, 0)
    if tag != 0x30:
        raise ValueError('PKCS#7 根节点不是序列')
    top = _der_children(content)
    signed = next((item for item in top if item[0] == 0xa0), None)
    if signed is None:
        raise ValueError('PKCS#7 缺少 SignedData')
    tag, content, _ = _der_item(signed[1], 0)
    if tag != 0x30:
        raise ValueError('SignedData 不是序列')
    sections = _der_children(content)
    certificate_data = next((item[1] for item in sections if item[0] == 0xa0), None)
    signer_data = next((item[1] for item in reversed(sections) if item[0] == 0x31), None)
    if certificate_data is None or signer_data is None:
        raise ValueError('SignedData 缺少证书或签名者')
    certificates = []
    for tag, value, raw in _der_children(certificate_data):
        if tag != 0x30:
            continue
        fields = _der_children(value)
        if len(fields) < 3 or fields[0][0] != 0x30:
            continue
        tbs = _der_children(fields[0][1])
        index = 1 if tbs and tbs[0][0] == 0xa0 else 0
        if len(tbs) <= index + 2:
            continue
        serial = tbs[index][1]
        issuer = tbs[index + 2][2]
        certificates.append((issuer, serial, raw))
    selected = set()
    for tag, value, _ in _der_children(signer_data):
        if tag != 0x30:
            continue
        fields = _der_children(value)
        if len(fields) < 2 or fields[1][0] != 0x30:
            continue
        sid = _der_children(fields[1][1])
        if len(sid) < 2:
            continue
        issuer, serial = sid[0][2], sid[1][1]
        matches = [raw for cert_issuer, cert_serial, raw in certificates
                   if cert_issuer == issuer and cert_serial == serial]
        if len(matches) != 1:
            raise ValueError('无法唯一匹配 v1 签名证书')
        selected.add(matches[0])
    if not selected:
        raise ValueError('v1 缺少签名者')
    return selected


def _length_prefixed(data, offset=0):
    if offset + 4 > len(data):
        raise ValueError('签名数据长度越界')
    length = struct.unpack_from('<I', data, offset)[0]
    offset += 4
    if offset + length > len(data):
        raise ValueError('签名数据内容越界')
    return data[offset:offset + length], offset + length


def _scheme_signers(value):
    signers, _ = _length_prefixed(value)
    result = set()
    pos = 0
    while pos < len(signers):
        signer, pos = _length_prefixed(signers, pos)
        signed_data, _ = _length_prefixed(signer)
        _digests, offset = _length_prefixed(signed_data)
        certificates, _ = _length_prefixed(signed_data, offset)
        certificate, _ = _length_prefixed(certificates)
        if not certificate:
            raise ValueError('签名证书为空')
        result.add(certificate)
    if not result:
        raise ValueError('缺少签名者')
    return result


def _signing_block(path):
    try:
        with zipfile.ZipFile(path) as archive:
            directory = archive.start_dir
        with open(path, 'rb') as file:
            if directory < 32:
                return None
            file.seek(directory - 24)
            footer = file.read(24)
            if footer[8:] != SIGNATURE_MAGIC:
                return None
            size = struct.unpack_from('<Q', footer, 0)[0]
            if size < 24 or size + 8 > directory or size > MAX_SIGNATURE_FILE:
                raise ValueError('APK 签名块长度非法')
            file.seek(directory - size - 8)
            block = file.read(size + 8)
    except (OSError, zipfile.BadZipFile, struct.error) as exc:
        _fail('核验应用签名', f'{Path(path).name} 无法读取签名块（{exc}）',
              '请确认 APK 完整且未损坏后重试。')
    if (struct.unpack_from('<Q', block, 0)[0] != size
            or block[size - 16:size - 8] != struct.pack('<Q', size)):
        raise ValueError('APK 签名块头尾长度不一致')
    pairs = block[8:8 + size - 24]
    result = []
    pos = 0
    while pos < len(pairs):
        if pos + 12 > len(pairs):
            raise ValueError('APK 签名块条目越界')
        length = struct.unpack_from('<Q', pairs, pos)[0]
        pos += 8
        if length < 4 or pos + length > len(pairs):
            raise ValueError('APK 签名块条目长度非法')
        ident = struct.unpack_from('<I', pairs, pos)[0]
        if ident in SIGNATURE_IDS:
            result.append((SIGNATURE_IDS[ident], pairs[pos + 4:pos + length]))
        pos += length
    return result


def _signature_identity(path, label):
    try:
        pairs = _signing_block(path)
        certificates = set()
        if pairs:
            for _scheme, value in pairs:
                certificates.update(_scheme_signers(value))
        else:
            with zipfile.ZipFile(path) as archive:
                names = [name for name in archive.namelist()
                         if name.startswith('META-INF/')
                         and name.upper().endswith(('.RSA', '.DSA', '.EC'))]
                for name in names:
                    if archive.getinfo(name).file_size > MAX_SIGNATURE_FILE:
                        raise ValueError(f'{name} 过大')
                    with archive.open(name) as file:
                        certificates.update(_v1_signers(file.read(MAX_SIGNATURE_FILE + 1)))
    except (OSError, zipfile.BadZipFile, ValueError, struct.error, IndexError) as exc:
        _fail('核验应用签名', f'{label} 无法解析签名证书（{exc}）',
              '请使用正常签名且未损坏的 APK 后重试。')
    if not certificates:
        _fail('核验应用签名', f'{label} 没有可识别的 APK 签名证书',
              '无法确认签名一致，请使用正常签名且未损坏的 APK 后重试。')
    return frozenset(_sha256(certificate) for certificate in certificates)


def _package_signers(directory, label):
    signers = None
    for path in sorted(Path(directory).glob('*.apk')):
        if path.is_symlink() or not path.is_file():
            _fail('核验应用签名', f'{label} 中包含链接或非普通 APK', '请修复应用目录后重试。')
        current = _signature_identity(path, f'{label}/{path.name}')
        if signers is None:
            signers = current
        elif signers != current:
            _fail('核验应用签名', f'{label} 中 {path.name} 与其它 APK 的签名证书不一致',
                  '请确认应用完整且来自同一签发者后重试。')
    if signers is None:
        _fail('核验应用签名', f'{label} 中没有 APK', '请确认应用目录完整后重试。')
    return signers


def _fsync_dir(path):
    if os.name != 'posix':
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _renameat2(source, target, flags):
    if os.name == 'nt':
        if flags == 1 and os.path.lexists(target):
            raise OSError(errno.EEXIST, '目标已存在')
        if flags == 2:
            temporary = Path(target).with_name(Path(target).name + f'.exchange-{os.getpid()}')
            os.rename(target, temporary)
            try:
                os.rename(source, target)
            except BaseException:
                os.rename(temporary, target)
                raise
            os.rename(temporary, source)
            return
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError:
        _fail('原子发布', '当前 libc 不支持 renameat2', '请在支持 renameat2 的 Linux 环境运行。')
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    result = rename(-100, os.fsencode(source), -100, os.fsencode(target), flags)
    if result:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


def _rename_noreplace(source, target):
    _renameat2(source, target, 1)


def _rename_exchange(source, target):
    _renameat2(source, target, 2)


def _commit(stage, version_dir, target):
    _check_target_free(target)
    _check_unmounted(version_dir)
    if os.stat(stage).st_dev != os.stat(version_dir).st_dev:
        _fail('原子发布', '暂存目录与预装版本目录不在同一文件系统',
              '请将预装目录放在同一文件系统，或恢复到无额外嵌套挂载的原布局后重试。')
    for directory, _, _ in os.walk(stage):
        os.chmod(directory, 0o755)
    _fsync_dir(stage)
    try:
        _rename_noreplace(stage, target)
    except OSError as exc:
        if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
            _check_target_free(target)
        if exc.errno == errno.EXDEV:
            _fail('原子发布', '暂存目录与发布目标不在同一文件系统',
                  '请恢复同一文件系统后重试。')
        _fail('原子发布', f'无法将暂存目录改名为目标（{exc.strerror or exc}）',
              '请检查权限、磁盘空间和目录状态后重试；目标未被覆盖。')


def _commit_update(stage, version_dir, target):
    _check_unmounted(version_dir)
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        _fail('更新发布目标', f'{target} 不存在', '请先核对预装版本目录后重试。')
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        _fail('更新发布目标', f'{target} 不是真实目录', '为保护旧内容，请先人工核对后重试。')
    if os.stat(stage).st_dev != os.stat(version_dir).st_dev:
        _fail('原子更新', '暂存目录与预装版本目录不在同一文件系统',
              '请将预装目录放在同一文件系统后重试。')
    for directory, _, _ in os.walk(stage):
        os.chmod(directory, 0o755)
    _fsync_dir(stage)
    try:
        _rename_exchange(stage, target)
    except OSError as exc:
        _fail('原子更新', f'无法交换暂存目录与目标目录（{exc.strerror or exc}）',
              '请检查权限、磁盘空间和目录状态后重试；旧目标未被覆盖。')
    # 交换后先由调用方登记回滚状态，再同步目录，避免同步报错时丢弃旧版。


def _stage_package(preload_root, source_data, name, package, paths):
    base, splits, libraries, expected = _collect_package(source_data, package, paths)
    outputs = [(relative, (relative[-1],)) for relative in [base, *splits]]
    outputs += [(relative, ('lib', relative[-2], relative[-1])) for relative in libraries]
    stage = Path(tempfile.mkdtemp(prefix='.publish-', dir=preload_root))
    staged = {'stage': stage, 'outputs': outputs, 'base': base, 'splits': splits,
              'code': (name, 'data') + base[:-1], 'version_code': None}
    try:
        for relative, destination in outputs:
            destination = stage.joinpath(*destination)
            destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            _copy_file(source_data, relative, expected[relative], destination)
        staged['version_code'] = _verify_manifests(stage, package, base, splits)
        if _pm_paths(name, package) != paths:
            _fail('复核应用路径', '源应用在复制期间发生变更', '请等更新完成后重试。')
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return staged


def publish(manager, data_root, version, package=None):
    try:
        return _publish(manager, data_root, version, package)
    except PublishError:
        raise
    except (OSError, UnicodeError) as exc:
        _fail('发布应用', f'文件操作错误（{getattr(exc, "strerror", None) or exc}）',
              '请核对权限、磁盘空间和目录状态后重试；已有同名内容未被覆盖。')


def _publish(manager, data_root, version, package):
    manager = _root_dir(manager, '核验管理根')
    data_root = _root_dir(data_root, '核验数据根')
    if version not in VERSIONS:
        _fail('核验安卓版本', f'只支持 {" 或 ".join(VERSIONS)}，收到 {version!r}',
              '请改用 12 或 16。')
    if package is not None:
        package = _validate_package(package)
    prospective = manager / 'template' / 'preload' / version
    if _overlap(prospective, data_root):
        _fail('核验目录', '预装目录与 DATA_ROOT 重叠',
              '为避免写入个人数据区，请修正路径后重试。')
    name, source_data = _check_instance(manager, data_root, version)
    if package is None:
        package = _choose_package(name, _list_packages(name), prospective / '<包名>')
        if package is None:
            return None
        package = _validate_package(package)
    else:
        installed = _list_packages(name, package)
        if package not in installed:
            _fail('核验已安装应用', f'{name} 中没有第三方应用 {package}',
                  '请确认包名且应用已为当前用户安装后重试。')
    template = _ensure_dir(manager, 'template')
    preload_root = _ensure_dir(template, 'preload')
    version_dir = _ensure_dir(preload_root, version)
    if _overlap(version_dir, data_root):
        _fail('核验目录', '解析后的预装目录与 DATA_ROOT 重叠',
              '为避免写入个人数据区，请修正路径后重试。')
    _check_unmounted(version_dir)
    target = version_dir / package
    _check_target_free(target)
    # 系统分区出现同名且签名不同的应用，可能导致安卓清掉个人安装。发现冲突就停止。
    for other in manager.glob(f'*-Android{version}'):
        if other.name == name or not (other / '.env').is_file():
            continue
        fd, _ = _open_regular(data_root, (other.name, 'data', 'system', 'packages.list'), '检查同版实例包名')
        with os.fdopen(fd, 'rb') as listing:
            if any(line.split(None, 1)[:1] == [package.encode()] for line in listing):
                _fail('检查同版实例包名', f'{other.name} 已有 {package}', '请先核对已有应用及数据，不自动覆盖。')
    paths = _pm_paths(name, package)
    staged = None
    published = False
    try:
        staged = _stage_package(preload_root, source_data, name, package, paths)
        _commit(staged['stage'], version_dir, target)
        staged['stage'] = None
        published = True
        try:
            _fsync_dir(version_dir)
            _fsync_dir(preload_root)
        except OSError:
            # 已原子发布；目录项同步留给系统落盘，不误报为未发布。
            pass
        return {'package': package, 'target': str(target),
                'files': ['/'.join(destination) for _, destination in staged['outputs']]}
    finally:
        if not published and staged is not None and staged['stage'] is not None:
            shutil.rmtree(staged['stage'], ignore_errors=True)


def _inspect_instance(name):
    output = _run(['docker', 'inspect', '--type', 'container', name], '核验 Docker 实例')
    try:
        detail = json.loads(output)
        if not isinstance(detail, list) or len(detail) != 1:
            raise ValueError('返回的实例数量不是 1')
        detail = detail[0]
    except (ValueError, TypeError) as exc:
        _fail('核验 Docker 实例', f'无法解析 inspect 结果（{exc}）', '请检查 Docker 后重试。')
    labels = (detail.get('Config') or {}).get('Labels') or {}
    if (detail.get('Name') != '/' + name
            or labels.get('com.docker.compose.project') != name.lower()
            or labels.get('com.docker.compose.service') != 'android'):
        _fail('核验 Docker 实例', f'{name} 的容器名或 Compose 身份不受管',
              '请由管理脚本展开实例后重试。')
    return detail


def _is_running(detail):
    state = detail.get('State') or {}
    return state.get('Running') is True


def _require_stopped(name, detail):
    state = detail.get('State') or {}
    if state.get('Running') is not False or state.get('Status') not in ('created', 'exited'):
        _fail('检查同版实例', f'{name} 当前未停机（状态 {state.get("Status")!r}）',
              '请先停止所有同版实例，保留更新机运行，再重新执行并确认。')


def _same_version_instances(manager, data_root, version, source):
    names = []
    try:
        entries = sorted(os.scandir(manager), key=lambda item: item.name)
    except OSError as exc:
        _fail('枚举同版实例', f'无法读取管理根（{exc.strerror or exc}）', '请检查管理根权限后重试。')
    for entry in entries:
        if entry.name != source and not entry.name.endswith(f'-Android{version}'):
            continue
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            if entry.name == source:
                _fail('核验受管实例', f'{manager / source} 不是真实目录', '请修复实例目录后重试。')
            continue
        if not (Path(entry.path) / '.env').exists():
            if entry.name == source:
                _fail('核验受管实例', f'{source}/.env 缺失', '请修复实例配置后重试。')
            continue
        data_path = data_root / entry.name / 'data'
        try:
            _walk_source(data_root, (entry.name, 'data'), 'dir')
        except FileNotFoundError:
            _fail('核验受管实例', f'{data_path} 缺失', '请核对外置数据盘和 DATA_ROOT 后重试。')
        _instance_config(manager, entry.name, version, data_path)
        names.append(entry.name)
    if source not in names:
        _fail('核验受管实例', f'缺少同版更新机 {source}', '请先创建并配置更新机后重试。')
    return names


def _docker_stop(name):
    try:
        _run(['docker', 'stop', '--time', '60', name], '停止实例', timeout=90)
    except PublishError as exc:
        _fail('停止实例', f'{name} 停止命令失败：{exc}',
              '请确认实例未投屏、没有其它管理操作，并手动核对状态后重试。')
    if _is_running(_inspect_instance(name)):
        _fail('停止实例', f'{name} 停止后仍在运行', '请手动检查 Docker 后重试。')


def _docker_start(name):
    try:
        _run(['docker', 'start', name], '启动实例', timeout=60)
    except PublishError as exc:
        _fail('启动实例', f'{name} 启动命令失败：{exc}', '请检查容器日志后重试。')


def _wait_ready(name, timeout=None):
    timeout = BOOT_TIMEOUT if timeout is None else timeout
    deadline = time.monotonic() + timeout
    while True:
        try:
            booted = _run(['docker', 'exec', name, 'getprop', 'sys.boot_completed'],
                          '等待实例启动', timeout=15).strip()
            preload = _run(['docker', 'exec', name, 'getprop', 'sys.redroid.preload'],
                           '等待实例启动', timeout=15).strip()
            if booted == '1' and preload == 'ready':
                return
        except PublishError:
            pass
        if time.monotonic() >= deadline:
            _fail('等待实例启动', f'{name} 在 {timeout} 秒内未完成开机或预装挂载',
                  '请检查实例日志；未通过验收时会尝试恢复本机副本与旧预装版本。')
        time.sleep(1)


def _start_and_wait(name):
    _docker_start(name)
    _wait_ready(name)


def _package_uid(data_root, instance, package):
    fd, _ = _open_regular(
        data_root, (instance, 'data', 'system', 'packages.list'), '读取实例应用 UID')
    found = set()
    try:
        with os.fdopen(fd, 'rb') as listing:
            for line in listing:
                fields = line.split()
                if not fields or fields[0] != package.encode():
                    continue
                if len(fields) < 2:
                    _fail('读取实例应用 UID', f'{instance}/data/system/packages.list 条目不完整',
                          '请修复实例系统文件后重试。')
                try:
                    value = int(fields[1])
                except ValueError:
                    _fail('读取实例应用 UID', f'{instance} 中 {package} 的 UID 不是整数',
                          '请核对实例包管理器状态后重试。')
                found.add(value)
    except OSError as exc:
        _fail('读取实例应用 UID', f'{instance} 的 packages.list 无法读取（{exc}）',
              '请确认实例数据目录完整后重试。')
    if not found:
        return None
    if len(found) != 1:
        _fail('读取实例应用 UID', f'{instance} 中 {package} 对应多个 UID',
              '无法证明 UID 不变，请人工核对后重试。')
    value = found.pop()
    if not 10000 <= value <= 19999:
        _fail('读取实例应用 UID', f'{instance} 中 {package} 的 UID {value} 不在普通应用范围',
              '无法安全校验数据归属，请人工核对后重试。')
    return value


def _apk_names(root, label):
    directory = Path(root)
    names = []
    try:
        with os.scandir(directory) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
    except OSError as exc:
        _fail(label, f'无法读取 {directory}（{exc.strerror or exc}）', '请修复应用目录后重试。')
    for entry in entries:
        if not entry.name.endswith('.apk'):
            continue
        if (entry.is_symlink() or not entry.is_file(follow_symlinks=False)
                or not SAFE_PART.fullmatch(entry.name)):
            _fail(label, f'{directory} 中包含不安全的 APK 条目 {entry.name!r}',
                  '请修复应用目录后重试。')
        names.append(entry.name)
    return sorted(names)


def _payload(root, code, label, cache=None):
    root = Path(root)
    if code:
        directory = _walk_source(root, code, 'dir')
    else:
        directory = root
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            _fail(label, f'{directory} 不是真实目录', '请修复应用目录后重试。')
    relatives = [(name,) for name in _apk_names(directory, label)]
    for relative in _discover_libs(root, code):
        relatives.append(relative[len(code):])
    result = {}
    for relative in relatives:
        full = tuple(code) + relative
        key = (str(root), full)
        if cache is not None and key in cache:
            result[relative] = cache[key]
            continue
        fd, info = _open_regular(root, full, label)
        try:
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = os.read(fd, 1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                digest.update(chunk)
            if total != info.st_size:
                _fail(label, f'{relative[-1]} 读取期间大小发生变化', '请稍后重试。')
        finally:
            os.close(fd)
        result[relative] = (total, digest.digest())
        if cache is not None:
            cache[key] = result[relative]
    return result


def _same_payload(data_root, code, reference_root, reference_code, label, cache=None):
    return (_payload(data_root, code, label, cache)
            == _payload(reference_root, reference_code, label, cache))


def _matches_code_name(name, package):
    return name == package or (name.startswith(package + '-') and bool(SAFE_PART.fullmatch(name)))


def _find_local_codes(data_root, instance, package):
    code_root = (instance, 'data', 'app')
    try:
        app = _walk_source(data_root, code_root, 'dir')
    except FileNotFoundError:
        return []
    result = []
    try:
        with os.scandir(app) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
        for entry in entries:
            if _matches_code_name(entry.name, package):
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    _fail('检查本地安装', f'{instance} 的 {entry.path} 不是真实目录',
                          '无法证明是重复副本，为保护私人安装已停止。')
                result.append(code_root + (entry.name,))
                continue
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            with os.scandir(entry.path) as children:
                for child in children:
                    if not _matches_code_name(child.name, package):
                        continue
                    if child.is_symlink() or not child.is_dir(follow_symlinks=False):
                        _fail('检查本地安装', f'{instance} 的 {child.path} 不是真实目录',
                              '无法证明是重复副本，为保护私人安装已停止。')
                    result.append(code_root + (entry.name, child.name))
    except OSError as exc:
        _fail('检查本地安装', f'{instance} 的 /data/app 无法遍历（{exc.strerror or exc}）',
              '请核对实例数据目录后重试。')
    return sorted(set(result))


def _pool_packages(version_dir):
    if not os.path.lexists(version_dir):
        return []
    result = []
    try:
        with os.scandir(version_dir) as iterator:
            entries = sorted(iterator, key=lambda item: item.name)
    except OSError as exc:
        _fail('读取预装目录', f'{version_dir} 无法读取（{exc.strerror or exc}）',
              '请检查预装目录权限后重试。')
    for entry in entries:
        if (entry.name in EXCLUDED or not PACKAGE.fullmatch(entry.name)
                or entry.is_symlink() or not entry.is_dir(follow_symlinks=False)):
            continue
        result.append(entry.name)
    return result


def _pool_info(version_dir, package):
    directory = _walk_source(version_dir, (package,), 'dir')
    apks = _apk_names(directory, '核验旧预装应用')
    if apks.count('base.apk') != 1:
        _fail('核验旧预装应用', f'{directory} 应恰有一个 base.apk',
              '请人工核对旧预装目录后重试。')
    splits = [(name,) for name in apks if name != 'base.apk']
    version = _verify_manifests(directory, package, ('base.apk',), splits)
    return version, apks


def _confirm(text):
    try:
        return input(text + ' [y/N] ').strip().lower() in ('y', 'yes', '是')
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def _choose_action_package(action, candidates, detail):
    if not candidates:
        _fail('选择应用', '没有可操作的应用', '请先在更新机安装应用或放宽操作范围后重试。')
    labels = {'add': '新增', 'update': '更新', 'delete': '删除'}
    print(f'可{labels[action]}的应用：')
    for number, package in enumerate(candidates, 1):
        print(f'  {number}. {package}')
    while True:
        try:
            choice = input('请输入编号（0 取消）：').strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if choice == '0':
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(candidates):
            package = candidates[int(choice) - 1]
            return package if _confirm(f'{detail(package)} 确认操作？') else None
        print('编号无效，请输入列表中的编号，或输入 0 取消。')


def _plan_cleanup(instances, data_root, package, source, old_root, new_root,
                  action, source_code):
    cache = {}
    plans = []
    for instance in instances:
        uid = _package_uid(data_root, instance, package)
        codes = _find_local_codes(data_root, instance, package)
        if instance == source:
            if uid is None:
                _fail('核验更新机应用', f'{source} 中没有 {package} 的 UID 记录',
                      '请确认应用已安装且实例系统文件完整后重试。')
            if source_code not in codes:
                _fail('核验更新机应用', f'{source} 的当前安装目录无法定位为完整的普通应用目录',
                      '请确认应用完整后重试。')
        if uid is None:
            # 未登记安装的残留目录不属于已安装应用，保持原样。
            continue
        if not codes:
            if action == 'add':
                _fail('保护私人安装',
                      f'{instance} 已安装 {package}，但找不到可证明与新版完全一致的 /data/app 副本',
                      '可能已有同包名系统应用或私人安装被移走；未做修改，请人工核对后重试。')
            continue
        for code in codes:
            matched = False
            if old_root is not None:
                matched = _same_payload(data_root, code, old_root, (package,),
                                        '核对重复本地安装', cache)
            if not matched:
                matched = _same_payload(data_root, code, new_root, (),
                                        '核对重复本地安装', cache)
            if not matched:
                _fail('保护私人安装',
                      f'{instance} 的 {package} 本地安装与可发布的新版及旧预装都不完全一致',
                      '未移出该目录，避免删除私人版本；请先备份并人工处理该应用后重试。')
        plans.append({'name': instance, 'uid': uid, 'codes': codes})
    if not any(plan['name'] == source for plan in plans):
        _fail('核验更新机应用', f'{source} 中没有可安全移交的本地 {package}',
              '请确认应用位于 /data/app 后再试。')
    return plans


def _quarantine_codes(record, data_root):
    instance_root = _walk_source(data_root, (record['name'],), 'dir')
    quarantine = Path(tempfile.mkdtemp(prefix='.preload-quarantine-', dir=instance_root))
    os.chmod(quarantine, 0o700)
    record['quarantine_root'] = quarantine
    for code in record['codes']:
        source = data_root.joinpath(*code)
        directory = _walk_source(data_root, code, 'dir')
        parents = []
        current = instance_root
        for part in source.parent.relative_to(instance_root).parts:
            current /= part
            info = os.lstat(current)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                _fail('隔离本地安装', f'{current} 不是真实目录', '未做修改，请修复应用目录后重试。')
            parents.append((str(current), stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid))
        destination = quarantine.joinpath(*code[1:])
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.stat(directory).st_dev != os.stat(quarantine).st_dev:
            _fail('隔离本地安装', f'{source} 与隔离区不在同一文件系统',
                  '为保留可恢复性未移动，请核对数据盘布局后重试。')
        try:
            _rename_noreplace(source, destination)
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                _fail('隔离本地安装', f'{source} 与隔离区不在同一文件系统',
                      '为保留可恢复性未移动，请核对数据盘布局后重试。')
            _fail('隔离本地安装', f'无法原子移出 {source}（{exc.strerror or exc}）',
                  '未覆盖原目录；请检查权限和磁盘状态后重试。')
        record['moves'].append({'original': source, 'quarantine': destination,
                                'parents': parents})
        _fsync_dir(source.parent)
        _fsync_dir(destination.parent)


def _restore_record(record):
    errors = []
    for move in reversed(record['moves']):
        original = move['original']
        quarantine = move['quarantine']
        try:
            if not os.path.lexists(quarantine):
                raise FileNotFoundError(f'隔离副本缺失：{quarantine}')
            for path, mode, uid, gid in move['parents']:
                if os.path.lexists(path):
                    info = os.lstat(path)
                    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                        raise NotADirectoryError(f'{path} 已不是真实目录')
                    continue
                os.mkdir(path, mode)
                if os.name == 'posix' and hasattr(os, 'chown'):
                    os.chown(path, uid, gid)
                os.chmod(path, mode)
            if os.path.lexists(original):
                raise FileExistsError(f'原路径被占用：{original}')
            _rename_noreplace(quarantine, original)
            _fsync_dir(original.parent)
        except (OSError, PublishError) as exc:
            errors.append(f'{original}：{getattr(exc, "strerror", None) or exc}')
    if not errors:
        record['moves'] = []
    return errors


def _remove_tree(path):
    if path is None or not os.path.lexists(path):
        return
    shutil.rmtree(path)


def _rollback_transaction(data_root, records, action, target, old_backup,
                          source, pool_changed, source_stopped):
    errors = []
    stopped = True
    for record in records:
        try:
            if _is_running(_inspect_instance(record['name'])):
                _docker_stop(record['name'])
        except (PublishError, OSError) as exc:
            stopped = False
            errors.append(f'停止 {record["name"]}：{exc}')
    if stopped:
        for record in records:
            failures = _restore_record(record)
            errors.extend(failures)
        if pool_changed:
            try:
                if action == 'add':
                    if os.path.lexists(target):
                        backup = Path(target).parent.parent / (
                            f'.rollback-{Path(target).name}-{os.getpid()}')
                        _rename_noreplace(target, backup)
                        _fsync_dir(Path(target).parent)
                        _remove_tree(backup)
                elif not old_backup or not os.path.lexists(old_backup):
                    raise FileNotFoundError('旧预装隔离目录缺失')
                else:
                    _rename_exchange(old_backup, target)
                    _fsync_dir(Path(target).parent)
                    _remove_tree(old_backup)
            except (OSError, PublishError) as exc:
                errors.append(f'恢复旧预装 {target}：{getattr(exc, "strerror", None) or exc}')
        if not errors and source_stopped:
            try:
                _start_and_wait(source)
            except (PublishError, OSError) as exc:
                errors.append(f'恢复启动 {source}：{exc}')
    for record in records:
        if not record['moves'] and record.get('quarantine_root') is not None:
            try:
                _remove_tree(record['quarantine_root'])
            except OSError as exc:
                errors.append(f'清理空隔离区 {record["quarantine_root"]}：{exc.strerror or exc}')
    return errors


def _execute_delete(manager, data_root, version_dir, preload_root, version, package):
    files = _apk_names(_walk_source(version_dir, (package,), 'dir'), '核验待删除应用')
    _check_unmounted(version_dir)
    quarantine = Path(tempfile.mkdtemp(prefix='.preload-delete-', dir=preload_root))
    os.chmod(quarantine, 0o700)
    target = version_dir / package
    destination = quarantine / package
    try:
        _rename_noreplace(target, destination)
    except OSError as exc:
        shutil.rmtree(quarantine, ignore_errors=True)
        _fail('删除预装', f'无法原子移出 {target}（{exc.strerror or exc}）',
              '目标未被覆盖；请检查权限、磁盘和挂载状态后重试。')
    try:
        _fsync_dir(version_dir)
        _remove_tree(quarantine)
    except OSError as exc:
        _fail('删除预装', f'已从预装池移出，但清理隔离区 {quarantine} 失败（{exc.strerror or exc}）',
              '预装已不生效；请人工核对并删除该隔离区后重试。')
    return {'action': 'delete', 'package': package, 'version': version,
            'target': str(target), 'files': files, 'removed': True}


def manage(manager, data_root, version, action='add', package=None):
    try:
        return _manage(manager, data_root, version, action, package)
    except PublishError:
        raise
    except (OSError, UnicodeError) as exc:
        _fail('管理预装应用', f'文件操作错误（{getattr(exc, "strerror", None) or exc}）',
              '请核对实例状态、权限和隐藏隔离目录后重试；个人数据未被主动改写。')


def _manage(manager, data_root, version, action, package):
    if action not in ACTIONS:
        _fail('核验操作', f'不支持 {action!r}', '请使用 add、update 或 delete。')
    manager = _root_dir(manager, '核验管理根')
    data_root = _root_dir(data_root, '核验数据根')
    if version not in VERSIONS:
        _fail('核验安卓版本', f'只支持 {" 或 ".join(VERSIONS)}，收到 {version!r}',
              '请改用 12 或 16。')
    if package is not None:
        package = _validate_package(package)
    version_dir = manager / 'template' / 'preload' / version
    preload_root = version_dir.parent
    if _overlap(version_dir, data_root):
        _fail('核验目录', '预装目录与 DATA_ROOT 重叠',
              '为避免写入个人数据区，请修正路径后重试。')
    source = f'xiaozhu-Android{version}'
    instances = _same_version_instances(manager, data_root, version, source)
    for name in instances:
        detail = _inspect_instance(name)
        if action in ('add', 'update') and name == source:
            if not _is_running(detail):
                _fail('核验 Docker 实例', f'{source} 不在运行中',
                      '请先正常启动更新机，确认安卓就绪后重试。')
        else:
            _require_stopped(name, detail)
    if action in ('add', 'update'):
        _check_instance(manager, data_root, version)
    if os.path.lexists(version_dir):
        version_dir = _walk_source(manager, ('template', 'preload', version), 'dir')
    elif action != 'add':
        _fail('核验预装目录', f'{version_dir} 不存在', '请确认安卓版本和预装目录后重试。')
    _check_unmounted(version_dir)
    existing = _pool_packages(version_dir)
    if action == 'add':
        installed = _list_packages(source)
        candidates = [name for name in installed
                      if name not in EXCLUDED and name not in existing]
    else:
        candidates = existing
    detail_text = {
        'add': lambda item: (
            f'新增 {item} 到安卓 {version} 预装池；将停止同版实例，'
            '只原子移出已证实与本包完全一致的本地 /data/app 副本，个人数据保留。'),
        'update': lambda item: (
            f'更新安卓 {version} 预装的 {item}；将替换池中旧目录并停止同版实例，'
            '仅移出与旧池或新包完全一致的本地副本，签名不一致时拒绝。'),
        'delete': lambda item: (
            f'从安卓 {version} 预装池删除 {item}；要求全部同版实例已停机，'
            '不会主动卸载私人应用，但安卓下次启动可能清除已移除系统应用的数据，请先备份。'),
    }[action]
    if package is None:
        package = _choose_action_package(action, candidates, detail_text)
        if package is None:
            return None
        package = _validate_package(package)
    else:
        if package not in candidates:
            _fail('核验应用范围', f'{package} 不在本次可选应用列表中',
                  '请核对版本、预装池和更新机已安装应用后重试。')
        if not _confirm(f'{detail_text(package)} 确认操作？'):
            return None
    target = version_dir / package
    if action == 'add':
        _check_target_free(target)
    else:
        _walk_source(version_dir, (package,), 'dir')
    if action == 'delete':
        template = _ensure_dir(manager, 'template')
        preload = _ensure_dir(template, 'preload')
        if _overlap(preload, data_root):
            _fail('核验目录', '解析后的预装目录与 DATA_ROOT 重叠',
                  '为避免写入个人数据区，请修正路径后重试。')
        _ensure_dir(preload, version)
        return _execute_delete(manager, data_root, version_dir, preload_root, version, package)
    template = _ensure_dir(manager, 'template')
    preload = _ensure_dir(template, 'preload')
    version_dir = _ensure_dir(preload, version)
    if _overlap(version_dir, data_root):
        _fail('核验目录', '解析后的预装目录与 DATA_ROOT 重叠',
              '为避免写入个人数据区，请修正路径后重试。')
    paths = _pm_paths(source, package)
    if not any(path.startswith('/data/app/') for path in paths):
        _fail('核验更新机应用', f'{package} 当前安装不在 /data/app',
              '请在更新机内安装或升级该应用后重试。')
    staged = None
    pool_changed = False
    source_stopped = False
    records = []
    old_backup = None
    try:
        staged = _stage_package(preload, data_root / source / 'data', source, package, paths)
        old_version = None
        if action == 'update':
            old_version, _old_apks = _pool_info(version_dir, package)
            if staged['version_code'] <= old_version:
                _fail('核验更新版本',
                      f'新包 versionCode {staged["version_code"]} 不大于旧版 {old_version}',
                      '请安装更高版本的应用后重试；降级或同版替换不使用此功能。')
            old_signers = _package_signers(version_dir / package, f'旧预装 {package}')
            new_signers = _package_signers(staged['stage'], f'新包 {package}')
            if old_signers != new_signers:
                _fail('核验应用签名', f'{package} 新旧版本签名证书不一致',
                      '为避免安卓清理个人安装或数据，未做修改；请使用同一签发者的升级包。')
        # 在要求更新机重启前先排除其它手机上的私人安装冲突。
        plans = _plan_cleanup(
            instances, data_root, package, source,
            version_dir if action == 'update' else None, staged['stage'],
            action, staged['code'])
        source_stopped = True
        _docker_stop(source)
        for name in instances:
            _require_stopped(name, _inspect_instance(name))
        # 更新机停机前仍可能收到安装操作，停机后重新核验活动目录和内容。
        if (_find_local_codes(data_root, source, package) != [staged['code']]
                or not _same_payload(data_root, staged['code'], staged['stage'], (), '复核更新机安装')):
            _fail('复核更新机安装', '安装目录或内容发生了变化', '请等应用更新完成后重试。')
        if action == 'add':
            _commit(staged['stage'], version_dir, target)
            staged['stage'] = None
        else:
            _commit_update(staged['stage'], version_dir, target)
            old_backup = staged['stage']
        pool_changed = True
        _fsync_dir(version_dir)
        _fsync_dir(preload)
        for plan in plans:
            record = {'name': plan['name'], 'uid': plan['uid'],
                      'codes': plan['codes'], 'moves': [], 'quarantine_root': None}
            records.append(record)
            _quarantine_codes(record, data_root)
        for record in records:
            _start_and_wait(record['name'])
            verify_paths = _pm_paths(record['name'], package)
            expected = {f'/system/app/Redroid-{package}/{name}'
                        for name in _apk_names(target, '核验已发布预装')}
            if set(verify_paths) != expected:
                _fail('验收预装路径', f'{record["name"]} 的 {package} 未从预期系统路径加载',
                      f'实际为 {verify_paths}；将尝试恢复原本地副本与旧预装版本。')
            uid = _package_uid(data_root, record['name'], package)
            if uid != record['uid']:
                _fail('验收应用 UID', f'{record["name"]} 的 {package} UID 发生变化',
                      f'原为 {record["uid"]}，现为 {uid}；将尝试恢复原状。')
            personal = data_root / record['name'] / 'data' / 'data' / package
            try:
                info = os.lstat(personal)
            except OSError:
                info = None
            if info is None or not stat.S_ISDIR(info.st_mode) or (os.name == 'posix' and os.geteuid() == 0 and info.st_uid != uid):
                _fail('验收个人数据', f'{record["name"]} 的 {package} 个人数据目录缺失',
                      '将尝试恢复原本地副本与旧预装版本。')
    except BaseException as exc:
        if staged is not None or records or pool_changed:
            try:
                errors = _rollback_transaction(
                    data_root, records, action, target, old_backup, source,
                    pool_changed, source_stopped)
            except BaseException as rollback_exc:
                if staged is not None:
                    staged['stage'] = None
                _fail('恢复原状', f'自动恢复出现异常（{rollback_exc}）',
                      '请保留所有隐藏隔离目录，停机核对后再人工恢复。')
            if errors:
                if staged is not None:
                    staged['stage'] = None
                _fail('恢复原状', f'自动恢复未完全成功：{"；".join(errors)}',
                      '请保留所有隐藏隔离目录，停机核对后再人工恢复。')
            if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                raise
            if isinstance(exc, OSError):
                _fail('管理预装应用', f'文件操作错误（{exc.strerror or exc}）',
                      '已恢复原本地副本和旧预装，请检查权限与磁盘后重试。')
            raise
        raise
    finally:
        if staged is not None:
            try:
                _remove_tree(staged['stage'])
            except OSError:
                pass
    for record in records:
        if record['name'] != source:
            _docker_stop(record['name'])
    for record in records:
        try:
            _remove_tree(record['quarantine_root'])
        except OSError as exc:
            _fail('清理隔离区', f'已验收生效，但 {record["quarantine_root"]} 未删除（{exc.strerror or exc}）',
                  '请人工删除该隔离区；个人数据未被改写。')
    if old_backup is not None:
        try:
            _remove_tree(old_backup)
        except OSError as exc:
            _fail('清理旧预装', f'已验收生效，但 {old_backup} 未删除（{exc.strerror or exc}）',
                  '请人工删除该旧预装隔离目录；新版本已在使用。')
    try:
        _fsync_dir(version_dir)
        _fsync_dir(preload)
    except OSError:
        pass
    return {
        'action': action, 'package': package, 'version': version,
        'target': str(target), 'version_code': staged['version_code'],
        'files': ['/'.join(destination) for _, destination in staged['outputs']],
        'cleaned': [{'instance': record['name'], 'uid': record['uid'],
                     'paths': ['/'.join(code[1:]) for code in record['codes']]}
                    for record in records],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description='增删改受管安卓实例的预装应用。')
    parser.add_argument('manager', help='管理根，例如 /opt/redroid')
    parser.add_argument('data_root', help='外置数据盘根目录 DATA_ROOT')
    parser.add_argument('version', help='安卓版本：12 或 16')
    parser.add_argument('package', nargs='?', help='包名；省略时中文交互选择')
    parser.add_argument('--action', choices=ACTIONS, default='add',
                        help='add 新增、update 更新、delete 删除（默认 add）')
    args = parser.parse_args(argv)
    try:
        result = manage(args.manager, args.data_root, args.version,
                        args.action, args.package)
    except PublishError as exc:
        print(f'操作失败：{exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\n操作被中断，请按提示核对实例和隔离区。', file=sys.stderr)
        return 130
    if result is None:
        print('已取消，未执行修改。')
        return 0
    if result['action'] == 'delete':
        print(f'已删除预装 {result["package"]}（原目录 {result["target"]}）')
        return 0
    cleaned = result.get('cleaned', [])
    detail = f'，已验收清理 {len(cleaned)} 个实例的重复本地副本' if cleaned else ''
    label = '新增' if result['action'] == 'add' else '更新'
    print(f'已{label} {result["package"]}（versionCode {result["version_code"]}）：'
          f'{len(result["files"])} 个文件 -> {result["target"]}{detail}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
