"""受管 reDroid 实例的本机发现与登记；面板不直接操作 Docker。"""
from __future__ import annotations

import asyncio
from collections import Counter
import json
import logging
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import threading
import time


NAME = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,28}[A-Za-z0-9])?-Android([0-9]+)')
PORT = re.compile(r'[1-9][0-9]{0,4}')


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


def discover(base: Path, registered: dict[int, str]) -> list[dict]:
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
    lines = subprocess.check_output(['docker', 'inspect', '--type', 'container', '-f', fmt, *targets],
                                    text=True, timeout=8).splitlines()
    rows = []
    for target, line in zip(targets, lines, strict=True):
        name, project, service, state, bindings, runtime, data, hwc = line.split('|')
        config = configs[target]
        port = int(config['ADB_PORT'])
        if name != '/' + target or project != target.lower() or service != 'android':
            continue
        row = dict(name=target, port=port, state=state, registered=registered.get(port) == target)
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
        import fcntl

        if not isinstance(message, dict) or message.get('action') not in ('list', 'add'):
            raise ValueError('不支持的本机设备请求，请刷新后重试。')
        # 与管理菜单互斥。提交时重新获取配置和容器身份，不信任列表快照。
        with (self.base / '.manage.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            devices = self.read()
            if registry(self.runtime) != devices:
                publish(self.runtime, devices, self.gid)
            rows = discover(self.base, devices)
            if message['action'] == 'list':
                return {'devices': rows}
            port = message.get('port')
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
                return {'device': row}
            raise ValueError('实例不存在或端口已变更，请刷新列表后重新选择。')

    async def handle(self, reader, writer):
        try:
            try:
                raw = await asyncio.wait_for(reader.readline(), 3)
                if self.busy.locked():
                    raise ValueError('正在核对其他实例，请稍后重试。')
                async with self.busy:
                    result = await asyncio.to_thread(self.request, json.loads(raw))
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


if __name__ == '__main__':
    # 旧巡检入口只在启动时读取一次清单。复用其每实例监控线程，新增时不打断其他设备的计时。
    bin_dir = Path(sys.argv[1])
    sys.path.insert(0, str(bin_dir))
    idle = runpy.run_path(str(bin_dir / 'ark-idle.py'))
    limit = int(os.environ['IDLE_SECONDS'])
    if limit <= 0:
        sys.exit('空闲时长必须为正数，请检查配置后重试。')
    watched = set()
    while True:
        for pair in idle['devices']().items():
            if pair not in watched:
                threading.Thread(target=idle['worker'], args=(*pair, limit), daemon=True).start()
                watched.add(pair)
        time.sleep(5)
