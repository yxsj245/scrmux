"""受管 reDroid 实例的本机发现与登记；面板不直接操作 Docker。"""
from __future__ import annotations

import asyncio
from collections import Counter
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time


NAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,28}[A-Za-z0-9])?-Android([0-9]+)')
PORT = re.compile(r'[1-9][0-9]{0,4}')
DEFAULT_IDLE_SECONDS = 1800
AUTO_FILE = '.scrmux-auto-shutdown.json'


def idle_seconds() -> int:
    raw = os.environ.get('IDLE_SECONDS', '').strip()
    if not raw:
        return DEFAULT_IDLE_SECONDS
    try:
        value = int(raw)
    except ValueError:
        raise ValueError('IDLE_SECONDS 不是整数，请修正管理配置后重试。') from None
    if value <= 0:
        raise ValueError('IDLE_SECONDS 必须为正数，请修正管理配置后重试。')
    return value


def read_auto(base: Path) -> dict[str, bool]:
    path = base / AUTO_FILE
    if not path.exists():
        return {}
    try:
        values = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError('自动关机配置读取失败，请检查管理目录后重试。') from exc
    if not isinstance(values, dict) or any(
            not isinstance(name, str) or not NAME.fullmatch(name) or type(enabled) is not bool
            for name, enabled in values.items()):
        raise ValueError('自动关机配置格式无效，请核对管理目录后重试。')
    return values


def write_auto(base: Path, values: dict[str, bool]):
    path = base / AUTO_FILE
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as tmp:
        file = Path(tmp.name)
        try:
            json.dump(values, tmp, ensure_ascii=False, sort_keys=True)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            file.replace(path)
        finally:
            file.unlink(missing_ok=True)


def stream_lock(path: Path):
    # 与采集和资源维护共用同一锁文件，活跃采集时不能取得排他锁。
    lock = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise RuntimeError('实例投屏锁不是常规文件')
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock
    except BaseException:
        os.close(lock)
        raise


def container_state(cid: str) -> str:
    try:
        value = subprocess.check_output(
            ['docker', 'inspect', '--type', 'container', '-f', '{{.Id}}|{{.State.Status}}', cid],
            text=True, timeout=5).strip()
    except subprocess.SubprocessError:
        raise ValueError('实例身份或状态已变化，请刷新列表后重试。') from None
    actual, _, state = value.partition('|')
    if actual != cid or state not in ('running', 'exited', 'created'):
        raise ValueError('实例身份或状态已变化，请刷新列表后重试。')
    return state


def stop_container(cid: str):
    # 与存储管理发布停机使用相同的 60 秒宽限，避免强杀游戏写入或数据落盘。
    result = subprocess.run(['docker', 'stop', '--time', '60', cid], stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, text=True, timeout=90)
    if result.returncode:
        raise ValueError('停止实例失败，请检查 Docker 和实例状态后重试。')


def start_prepared(port: int, cid: str):
    # 复用面板按需开机的受保护入口，由 video.sh/prepare.sh 做运行时、磁盘和初始化检查。
    path = os.environ.get('ARK_VIDEO', '')
    if not path:
        raise ValueError('未配置硬编接口，无法启动实例，请检查服务配置后重试。')
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(75)
            client.connect(path)
            client.sendall(f'prepare {port}\n'.encode())
            with client.makefile('rb') as reader:
                reply = reader.readline(32)
    except OSError:
        raise ValueError('启动实例失败或超时，请查看按需开机日志后重试。') from None
    if reply != b'ready\n':
        raise ValueError('实例开机或安卓连接检查失败，请查看按需开机日志后重试。')
    if container_state(cid) != 'running':
        raise ValueError('实例未处于运行状态，请查看按需开机日志后重试。')
    return {'ok': True}


def auto_shutdown(base: Path, devices, seen: dict[str, float], limit: int, now: float | None = None):
    # 先取得排他锁再检查，活跃采集或维护期间绝不关机。
    if now is None:
        now = time.time()
    auto = read_auto(base)
    path = os.environ.get('ARK_LOCAL_DEVICES', '')
    if not path:
        raise ValueError('未配置本机设备清单，无法检查自动关机，请检查服务配置后重试。')
    registered = set(registry(Path(path)).values())
    stopped = []
    for name, cid in devices:
        lock_path = base / name / '.stream.lock'
        try:
            lock = stream_lock(lock_path)
        except BlockingIOError:
            seen[name] = now
            continue
        except (OSError, RuntimeError) as exc:
            print(f'{name} 自动关机无法取得采集锁：{exc}，稍后重试', file=sys.stderr)
            continue
        try:
            # 首次观察到运行实例（含刚按需开机）先给完整空闲窗口，避免拿旧锁时间立即关机。
            if name not in seen:
                seen[name] = now
            if not auto.get(name) or name not in registered:
                continue
            last = max(seen[name], lock_path.stat().st_mtime)
            seen[name] = last
            if now - last < limit or container_state(cid) != 'running' or not read_auto(base).get(name):
                continue
            stop_container(cid)
            seen.pop(name, None)
            stopped.append(name)
            print(f'{name} 空闲已超过 {limit} 秒，已自动关机', file=sys.stderr)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f'{name} 自动关机失败：{exc}，稍后重试', file=sys.stderr)
        finally:
            os.close(lock)
    return stopped


def registry(path: Path) -> dict[int, str]:
    result = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        fields = line.partition('#')[0].split()
        if not fields:
            continue
        if (len(fields) != 2 or not PORT.fullmatch(fields[0]) or int(fields[0]) > 65535
                or not NAME.fullmatch(fields[1]) or int(fields[0]) in result or fields[1] in result.values()):
            raise ValueError(f'{path.name} 第 {number} 行格式错误或设备重复，请修正后重试。')
        result[int(fields[0])] = fields[1]
    return result


def publish(path: Path, devices: dict[int, str], gid: int | None = None):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as tmp:
        file = Path(tmp.name)
        try:
            for port, name in devices.items():
                tmp.write(f'{port} {name}\n')
            tmp.flush()
            if gid is not None:
                os.fchown(tmp.fileno(), 0, gid)
                os.fchmod(tmp.fileno(), 0o640)
            os.fsync(tmp.fileno())
            tmp.close()
            file.replace(path)
        finally:
            file.unlink(missing_ok=True)


def discover(base: Path, registered: dict[int, str], *, internal=False) -> list[dict]:
    # 只读管理脚本的实例配置，既不执行 .env，也不向面板返回配置内容。
    storage = dict(line.split('=', 1) for line in (base / 'storage.env').read_text().splitlines() if '=' in line)
    root = Path(storage.get('DATA_ROOT', ''))
    if not root.is_absolute() or not storage.get('GUARDED_RUNTIME'):
        raise ValueError('管理脚本的存储配置不完整，请核对数据根目录和保护运行时后重试。')
    configs = {}
    for directory in sorted(base.iterdir()):
        match = NAME.fullmatch(directory.name)
        env = directory / '.env'
        if not match or directory.is_symlink() or env.is_symlink() or not env.is_file():
            continue
        settings = dict(line.split('=', 1) for line in env.read_text().splitlines() if '=' in line)
        name = directory.name
        port = settings.get('ADB_PORT', '')
        if (settings.get('ANDROID_VERSION') == match[1] and settings.get('INSTANCE_NAME', name) == name
                and settings.get('COMPOSE_PROJECT_NAME') == name.lower() and PORT.fullmatch(port) and int(port) <= 65535):
            configs[name] = settings
    if not configs:
        return []
    counts = Counter(c['ADB_PORT'] for c in configs.values())
    names = subprocess.check_output(['docker', 'ps', '-a', '--filter', 'label=com.docker.compose.service=android',
                                     '--format', '{{.Names}}'], text=True, timeout=5).splitlines()
    targets = sorted(configs.keys() & set(names))
    if not targets:
        return []
    fmt = ('{{.Name}}|{{index .Config.Labels "com.docker.compose.project"}}|'
           '{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Status}}|'
           '{{range index .HostConfig.PortBindings "5555/tcp"}}{{.HostIp}}:{{.HostPort}} {{end}}|'
           '{{.HostConfig.Runtime}}|{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}|'
           '{{range .Mounts}}{{if and (eq .Destination "/vendor/lib64/hw/hwcomposer.redroid.so") (not .RW)}}ro{{end}}{{end}}')
    if internal:
        fmt += '|{{.Id}}|{{.State.Pid}}'
    lines = subprocess.check_output(['docker', 'inspect', '--type', 'container', '-f', fmt, *targets],
                                    text=True, timeout=8).splitlines()
    rows = []
    for target, line in zip(targets, lines, strict=True):
        name, project, service, state, bindings, runtime, data, hwc, *identity = line.split('|')
        config = configs[target]
        port = int(config['ADB_PORT'])
        if name != '/' + target or project != target.lower() or service != 'android':
            continue
        row = dict(name=target, port=port, state=state, registered=registered.get(port) == target)
        if internal:
            cid, pid = identity
            row.update(cid=cid, pid=int(pid))
        if counts[str(port)] != 1 or (not row['registered'] and (port in registered or target in registered.values())):
            row['reason'] = '端口或名称与其他登记冲突，请核对清单后刷新。'
        elif bindings.split() != [f'127.0.0.1:{port}'] or config.get('ACCESS_POLICY', 'local') != 'local':
            row['reason'] = '需要仅绑定本机的 ADB，请先在管理脚本中核对访问策略。'
        elif runtime != storage['GUARDED_RUNTIME'] or data != config.get('DATA_DIR') or data != str(root / target / 'data'):
            row['reason'] = '运行时或数据挂载与实例配置不符，请修复后刷新。'
        elif hwc != 'ro':
            row['reason'] = '缺少动态显示只读挂载，请更新安卓模板和容器后刷新。'
        elif state not in ('running', 'exited', 'created') or not (root / target / '.initialized').is_file():
            row['reason'] = '请先用管理脚本正常启动实例，再刷新。'
        rows.append(row)
    return rows


class LocalAndroid:
    def __init__(self, base: Path, original: Path, runtime: Path, gid: int):
        self.base = base
        self.original = original
        self.extra = base / '.scrmux-devices.list'
        self.runtime = runtime
        self.gid = gid
        self.busy = asyncio.Lock()
        self.config_busy = asyncio.Lock()
        publish(runtime, self.read(), gid)

    def read(self):
        devices = registry(self.original)
        if self.extra.exists():
            for port, name in registry(self.extra).items():
                if devices.get(port) == name:
                    continue
                if port in devices or name in devices.values():
                    raise ValueError('面板登记与原设备清单冲突，请核对端口和名称后重试。')
                devices[port] = name
        return devices

    def request(self, message):
        action = message.get('action') if isinstance(message, dict) else None
        if action not in ('list', 'add', 'power', 'auto_shutdown'):
            raise ValueError('不支持的本机设备请求，请刷新后重试。')
        pending_start = None
        # 与管理菜单互斥。提交时重新获取配置和容器身份，不信任列表快照。
        with (self.base / '.manage.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            devices = self.read()
            if registry(self.runtime) != devices:
                publish(self.runtime, devices, self.gid)
            rows = discover(self.base, devices, internal=action == 'power')
            if action == 'list':
                auto = read_auto(self.base)
                for row in rows:
                    row['auto_shutdown'] = auto.get(row['name'], False)
                return {'devices': rows}
            port = message.get('port')
            if action == 'auto_shutdown':
                enabled = message.get('auto_shutdown')
                if type(port) is not int or not 1 <= port <= 65535 or type(enabled) is not bool:
                    raise ValueError('请求无效，请刷新后重试。')
                name = devices.get(port)
                row = next((r for r in rows if r['port'] == port and r['name'] == name), None)
                if row is None or not row['registered']:
                    raise ValueError('实例未登记，请刷新列表后重试。')
                if enabled and row.get('reason'):
                    raise ValueError(row['reason'])
                auto = read_auto(self.base)
                if enabled:
                    auto[name] = True
                else:
                    auto.pop(name, None)
                write_auto(self.base, auto)
                return {'ok': True, 'auto_shutdown': enabled}
            if action == 'power':
                mode = message.get('power')
                if type(port) is not int or not 1 <= port <= 65535 or mode not in ('start', 'stop'):
                    raise ValueError('请求无效，请刷新后重试。')
                name = devices.get(port)
                row = next((r for r in rows if r['port'] == port and r['name'] == name), None)
                if row is None or not row['registered']:
                    raise ValueError('实例未登记，请刷新列表后重试。')
                if row.get('reason'):
                    raise ValueError(row['reason'])
                if (mode == 'stop' and row['state'] != 'running') or (
                        mode == 'start' and row['state'] not in ('created', 'exited')):
                    raise ValueError('实例未运行，请刷新后重试。' if mode == 'stop' else '实例已在运行，请刷新后重试。')
                if mode == 'start' and read_auto(self.base).get(name):
                    raise ValueError('该设备已开启自动关机，请先关闭自动关机后再手动开机。')
                cid = row.get('cid')
                if not isinstance(cid, str) or not cid:
                    raise ValueError('实例身份核对失败，请刷新后重试。')
                lock_path = self.base / name / '.stream.lock'
                try:
                    stream = stream_lock(lock_path)
                except BlockingIOError:
                    raise ValueError('实例正在串流或维护，请先退出串流后重试。') from None
                try:
                    if mode == 'start':
                        if read_auto(self.base).get(name):
                            raise ValueError('该设备已开启自动关机，请先关闭自动关机后再手动开机。')
                        # 只刷新空闲计时，随后释放采集锁，避免受保护的按需开机入口自锁。
                        os.utime(lock_path)
                        pending_start = (port, cid)
                    else:
                        if container_state(cid) != row['state']:
                            raise ValueError('实例状态或身份已变化，请刷新后重试。')
                        stop_container(cid)
                        return {'ok': True}
                finally:
                    os.close(stream)
            if action == 'add':
                for row in rows:
                    if type(port) is not int or row['port'] != port or row['name'] != message.get('name'):
                        continue
                    if row.get('reason'):
                        raise ValueError(row['reason'])
                    if not row['registered']:
                        extra = registry(self.extra) if self.extra.exists() else {}
                        devices[port] = extra[port] = row['name']
                        publish(self.extra, extra)
                    publish(self.runtime, devices, self.gid)
                    row['registered'] = True
                    row['auto_shutdown'] = read_auto(self.base).get(row['name'], False)
                    return {'device': row}
                raise ValueError('实例不存在或端口已变更，请刷新列表后重新选择。')
        if pending_start is not None:
            # 管理锁和采集锁均已释放，交由现有受保护按需开机入口执行。
            return start_prepared(*pending_start)
        raise ValueError('不支持的本机设备请求，请刷新后重试。')

    async def handle(self, reader, writer):
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), 3)
                message = json.loads(raw)
                # 自动关机开关只读写小配置，不应被长时间的电源或视频操作阻塞。
                config_only = isinstance(message, dict) and message.get('action') == 'auto_shutdown'
                if self.busy.locked() and not config_only:
                    raise ValueError('正在核对其他实例，请稍后重试。')
                lock = self.config_busy if config_only else self.busy
                async with lock:
                    result = await asyncio.to_thread(self.request, message)
            except BlockingIOError:
                result = {'error': '管理脚本正在操作实例，请稍后重试。'}
            except (OSError, ValueError, subprocess.SubprocessError, asyncio.TimeoutError) as exc:
                logging.warning('核对本机安卓失败：%s', exc)
                result = {'error': str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError)
                          else '核对本机安卓失败，请检查 Docker、管理目录和服务日志后重试。'}
            writer.write(json.dumps(result, ensure_ascii=False).encode() + b'\n')
            await asyncio.wait_for(writer.drain(), 3)
        finally:
            writer.close()
