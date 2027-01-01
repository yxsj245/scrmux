#!/usr/bin/env python3
"""方舟 Scrmux 单服务 supervisor（由 systemd 管 cgroup 和失败重启）。"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import socket
import struct
import sys

from local_android import LocalAndroid

ROOT = Path('/opt/scrmux')
RUNTIME = Path('/run/scrmux-ark')
SOCKET = RUNTIME / 'video.sock'
BIN = ROOT / 'bin'
PANEL = ROOT / 'ark' / 'scrmux'
VENV = ROOT / 'venv' / 'bin' / 'python'
ADB = Path('/usr/bin/adb')
FFMPEG = BIN / 'ffmpeg'
CONNECT = BIN / 'connect.sh'
VIDEO = BIN / 'video.sh'
RENDER = Path(__file__).with_name('render.py')
OMX = Path(__file__).with_name('omx.py')
MEDIA_CODEC_UID = 1046  # Android AID_MEDIA_CODEC
ROOT_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
CHILD_PATH = '/usr/bin:/bin:/opt/scrmux/ark'
DEVNULL = asyncio.subprocess.DEVNULL
log = logging.getLogger('scrmux-ark')
SERVICE_UID = SERVICE_GID = -1
video_procs: set[asyncio.subprocess.Process] = set()
video_start = asyncio.Lock()

def child_env(home: str, path: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(HOME=home, PATH=path, ARK_VIDEO=str(SOCKET))
    env.pop('REDROID_WEB_REFRESH', None)
    return env

def adb_env() -> dict[str, str]:
    env = child_env(os.environ['ARK_DATA'], ROOT_PATH)
    env.update(
        ADB_SERVER_SOCKET=os.environ['ADB_SERVER_SOCKET'],
        ADB_LOCAL_TRANSPORT_MAX_PORT='5554', ADB_MDNS_AUTO_CONNECT='0',
    )
    return env

def adb_port() -> int:
    raw = os.environ.get('ADB_SERVER_SOCKET', '')
    match = re.fullmatch(r'tcp:(?:(?:127\.0\.0\.1|localhost):)?([1-9][0-9]{0,4})', raw)
    if not match or int(match[1]) > 65535:
        raise ValueError(f'ADB_SERVER_SOCKET 不是回环端口：{raw!r}')
    port = int(match[1])
    if os.environ.get('ANDROID_ADB_SERVER_PORT', '').strip() not in ('', str(port)):
        raise ValueError('ANDROID_ADB_SERVER_PORT 与 ADB_SERVER_SOCKET 不一致')
    return port

def check() -> int:
    errors: list[str] = []
    manager = Path(os.environ.get('ARK_MANAGER', ''))
    data = Path(os.environ.get('ARK_DATA', ''))
    paths = (
        PANEL, VIDEO, BIN / 'prepare.sh', CONNECT, BIN / 'devices.py', RENDER, OMX,
        OMX.with_name('virtual_display.py'),
        manager, manager.parent / 'stream' / 'redroid-mpp.py', manager.parent / 'stream' / 'rga.py',
        manager.parent / 'stream' / 'venv' / 'bin' / 'python',
        manager.parent / 'stream' / 'mpp-library', FFMPEG, VENV, Path('/usr/bin/setpriv'),
        Path(os.environ.get('ARK_DEVICES', '')), data,
    )
    for path in paths:
        if not path.exists():
            errors.append(f'缺少依赖：{path}')
    for name in (
        'ARK_DATA', 'ARK_DEVICES', 'ARK_MANAGER', 'ADB_SERVER_SOCKET',
    ):
        if not os.environ.get(name, '').strip():
            errors.append(f'缺少环境变量 {name}')
    try:
        adb_port()
    except ValueError as exc:
        errors.append(str(exc))
    adb = shutil.which('adb', path=CHILD_PATH)
    if not adb or Path(adb).resolve() != ADB.resolve():
        errors.append(f'PATH 中的 adb 必须解析到 {ADB}，当前为 {adb}')
    ffmpeg = shutil.which('ffmpeg', path=CHILD_PATH)
    if not ffmpeg or Path(ffmpeg).resolve() != FFMPEG.resolve():
        errors.append(f'PATH 中的 ffmpeg 必须解析到 {FFMPEG}，当前为 {ffmpeg}')
    if SOCKET.parent != RUNTIME:
        errors.append(f'socket 必须位于 {RUNTIME}')
    if not data.is_dir():
        errors.append(f'数据目录不是目录：{data}')
    for error in errors:
        log.error('自检失败：%s', error)
    if not errors:
        log.info('自检通过：socket=%s，panel=%s，adb=127.0.0.1:%s', SOCKET, PANEL, adb_port())
    return int(bool(errors))

def bind_socket(path: Path) -> socket.socket:
    RUNTIME.mkdir(mode=0o755, exist_ok=True)
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    os.chmod(path, 0o660)
    os.chown(path, 0, SERVICE_GID)
    listener.listen(16)
    listener.setblocking(False)
    return listener


async def spawn(argv: list[str], env: dict[str, str], **kwargs) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        *argv, env=env, cwd=str(ROOT), stdin=DEVNULL, stdout=None, stderr=None,
        start_new_session=True, **kwargs,
    )

def kill_group(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


async def watch(name: str, proc: asyncio.subprocess.Process) -> None:
    rc = await proc.wait()
    raise RuntimeError(f'{name} 已退出（退出码 {rc}）')


async def reap_video(proc: asyncio.subprocess.Process) -> None:
    await proc.wait()
    video_procs.discard(proc)


async def accept_loop(listener: socket.socket, mosaic=False, *, omx=False) -> None:
    loop = asyncio.get_running_loop()
    while True:
        client, _ = await loop.sock_accept(listener)
        with client:
            if omx:
                pid, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != MEDIA_CODEC_UID or pid <= 0:
                    continue
            client.setblocking(True)
            # 单机与拼屏共用最后一个名额，创建子进程会让出事件循环，须登记后再放行。
            async with video_start:
                if len(video_procs) >= 2:
                    log.warning('硬编接口并发连接已达上限 2，拒绝新连接')
                    continue
                command = [str(VENV), '-EsBu', str(RENDER), 'mosaic'] if mosaic else ['/bin/bash', str(VIDEO)]
                if omx:
                    command = [str(VENV), '-EsBu', str(OMX), str(pid)]
                proc = await asyncio.create_subprocess_exec(
                    *command, stdin=client.fileno(), stdout=client.fileno(),
                    stderr=None, env=child_env(str(ROOT), ROOT_PATH) | {'REDROID_WEB_REFRESH': '1'},
                    cwd=str(ROOT), start_new_session=True,
                )
                video_procs.add(proc)
                asyncio.create_task(reap_video(proc))


async def connect_loop() -> None:
    await asyncio.sleep(2)
    while True:
        proc = await spawn(['/bin/bash', str(CONNECT)], child_env(str(ROOT), ROOT_PATH))
        try:
            rc = await asyncio.wait_for(proc.wait(), 12)
            if rc:
                log.warning('connect.sh 退出码 %s，稍后重试', rc)
        except asyncio.TimeoutError:
            log.warning('connect.sh 超时，终止后重试')
            kill_group(proc)
            await proc.wait()
        await asyncio.sleep(15)


async def run() -> None:
    listener = bind_socket(SOCKET)
    mosaic = RUNTIME / 'mosaic.sock'
    preview = bind_socket(mosaic)
    # 容器只读挂载此独立目录，不暴露面板管理套接字；重启后仍使用同一目录。
    directory = Path(os.environ['ARK_MANAGER']).parent / 'stream' / 'omx'
    directory.mkdir(exist_ok=True)
    directory.chmod(0o711)
    endpoint = directory / 'encode.sock'
    encoder = bind_socket(endpoint)
    os.chmod(endpoint, 0o600)
    os.chown(endpoint, MEDIA_CODEC_UID, -1)
    os.environ['ARK_MOSAIC'] = str(mosaic)
    os.environ['ARK_VIDEO'] = str(SOCKET)
    local = LocalAndroid(Path(os.environ['ARK_MANAGER']).parent, Path(os.environ['ARK_DEVICES']),
                         RUNTIME / 'devices.list', SERVICE_GID)
    os.environ['ARK_DEVICES'] = os.environ['ARK_LOCAL_DEVICES'] = str(local.runtime)
    local_socket = RUNTIME / 'local-android.sock'
    os.environ['ARK_LOCAL_ANDROID'] = str(local_socket)
    server = await asyncio.start_unix_server(local.handle, sock=bind_socket(local_socket), limit=1024)
    ids = {'user': SERVICE_UID, 'group': SERVICE_GID, 'extra_groups': [SERVICE_GID]}
    adb = await spawn(
        # 板载 ADB 不支持带主机名的监听参数；不传 -a 时 tcp:端口仅绑定回环。
        [str(ADB), '-L', f'tcp:{adb_port()}', 'server', 'nodaemon'],
        adb_env(), **ids,
    )
    idle = await spawn([str(VENV), '-EsBu', str(RENDER), 'idle'], child_env(str(ROOT), ROOT_PATH))
    panel = await spawn([str(PANEL)], child_env(os.environ['ARK_DATA'], CHILD_PATH), **ids)
    log.info('已启动面板、ADB、空闲巡检和视频 socket；连接巡检 2 秒后开始')
    tasks = {
        asyncio.create_task(server.serve_forever()),
        asyncio.create_task(accept_loop(listener)),
        asyncio.create_task(accept_loop(preview, True)),
        asyncio.create_task(accept_loop(encoder, omx=True)),
        asyncio.create_task(connect_loop()),
        asyncio.create_task(watch('adb', adb)),
        asyncio.create_task(watch('idle', idle)),
        asyncio.create_task(watch('panel', panel)),
    }
    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in done:
        task.result()
    raise RuntimeError('supervisor 任务意外结束')

def main() -> int:
    global SOCKET, SERVICE_UID, SERVICE_GID
    parser = argparse.ArgumentParser(description='方舟 Scrmux 单服务 supervisor')
    parser.add_argument('--socket', default=str(SOCKET))
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format='%(message)s', stream=sys.stderr)
    SOCKET = Path(args.socket)
    try:
        entry = pwd.getpwnam(os.environ.get('ARK_SERVICE_USER', 'scrmux'))
        if entry.pw_uid == 0 or entry.pw_gid == 0:
            raise ValueError('拒绝使用 root 作为降权用户')
        SERVICE_UID, SERVICE_GID = entry.pw_uid, entry.pw_gid
    except (KeyError, ValueError) as exc:
        log.error('服务用户配置错误：%s', exc)
        return 2
    if args.check:
        return check()
    if os.geteuid() != 0:
        log.error('服务必须由 systemd 以 root 启动，用于管理 video.sh 和降权子进程')
        return 1
    try:
        asyncio.run(run())
    except Exception as exc:
        log.error('服务失败：%s；由 systemd 失败重启', exc)
        return 1
    return 1


if __name__ == '__main__':
    sys.exit(main())
