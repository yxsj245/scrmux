#!/usr/bin/env python3
"""从同版本受管实例只读提取用户应用，按包原子发布到预装目录。"""
from __future__ import annotations

import argparse
import ctypes
import errno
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
import zipfile


VERSIONS = ('12', '16')
EXCLUDED = frozenset(('com.termux', 'com.hypergryph.arknights'))
PACKAGE = re.compile(r'[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+')
SAFE_PART = re.compile(r'[A-Za-z0-9._=~+@-]+')
ABI = re.compile(r'[a-z][a-z0-9_]{0,15}')
LIBRARY = re.compile(r'[A-Za-z0-9_][A-Za-z0-9._+-]*\.so')
MAX_MANIFEST = 8 * 1024 * 1024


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


def _fsync_dir(path):
    if os.name != 'posix':
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, 'O_CLOEXEC', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rename_noreplace(source, target):
    if os.name == 'nt':
        os.rename(source, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError:
        _fail('原子发布', '当前 libc 不支持 renameat2', '请在支持 renameat2 的 Linux 环境运行。')
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    if result:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))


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
    base, splits, libraries, expected = _collect_package(source_data, package, paths)
    outputs = [(relative, (relative[-1],)) for relative in [base, *splits]]
    outputs += [(relative, ('lib', relative[-2], relative[-1])) for relative in libraries]
    stage = Path(tempfile.mkdtemp(prefix='.publish-', dir=preload_root))
    published = False
    try:
        for relative, destination in outputs:
            destination = stage.joinpath(*destination)
            destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            _copy_file(source_data, relative, expected[relative], destination)
        _verify_manifests(stage, package, base, splits)
        if _pm_paths(name, package) != paths:
            _fail('复核应用路径', '源应用在复制期间发生变更', '请等更新完成后重试。')
        _commit(stage, version_dir, target)
        published = True
        try:
            _fsync_dir(version_dir)
            _fsync_dir(preload_root)
        except OSError:
            # 已原子发布；目录项同步留给系统落盘，不误报为未发布。
            pass
        return {'package': package, 'target': str(target),
                'files': ['/'.join(destination) for _, destination in outputs]}
    finally:
        if not published and stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='从受管安卓实例发布应用到系统预装目录。')
    parser.add_argument('manager', help='管理根，例如 /opt/redroid')
    parser.add_argument('data_root', help='外置数据盘根目录 DATA_ROOT')
    parser.add_argument('version', help='安卓版本：12 或 16')
    parser.add_argument('package', nargs='?', help='包名；省略时中文交互选择')
    args = parser.parse_args(argv)
    try:
        result = publish(args.manager, args.data_root, args.version, args.package)
    except PublishError as exc:
        print(f'发布失败：{exc}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('\n已取消，未做修改。', file=sys.stderr)
        return 130
    if result is None:
        print('已取消，未做修改。')
        return 0
    print(f'已发布 {result["package"]}：{len(result["files"])} 个文件 -> {result["target"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
