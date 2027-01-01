"""受管安卓：空闲降载与按设备关机；多屏共用一张 RGA 画布和一个 MPP 会话。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import importlib
import json
import math
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import time

from local_android import auto_shutdown, discover, idle_seconds, registry


TILE = (288, 480)
FPS = 10
FAILURES = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


def ports_from(raw):
    obj = json.loads(raw)
    ports = obj.get('ports') if isinstance(obj, dict) else None
    if (not isinstance(ports, list) or not 2 <= len(ports) <= 16 or set(obj) != {'ports'}
            or any(type(p) is not int or not 1 <= p <= 65535 for p in ports)
            or len(set(ports)) != len(ports)):
        raise ValueError('请选择 2 至 16 台不同的本机安卓后重试')
    return ports


@contextmanager
def instances(base):
    with (base / '.manage.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        entries = registry(Path(os.environ['ARK_LOCAL_DEVICES']))
        # 一次批量核对身份与 PID；绝不把内部标识返回网页，也不按可复用的名字执行命令。
        yield {row['port']: (row['name'], row['cid'], Path(f"/proc/{row['pid']}/root/ipc"))
               for row in discover(base, entries, internal=True)
               if row['registered'] and row['state'] == 'running' and row['pid'] > 0 and not row.get('reason')}


def check_display(cid):
    if b'Override size:' in subprocess.check_output(['docker', 'exec', cid, 'wm', 'size'], timeout=3):
        raise RuntimeError('存在安卓尺寸覆盖，请恢复原生尺寸后重试')
    return mpp.boot_mode(cid)


def idle(base):
    # 仅在容器、合成器或采集代次改变时进入安卓；常态不持有任何画面连接。
    applied = {}
    seen = {}
    try:
        limit = idle_seconds()
    except ValueError as exc:
        limit = None
        print(f'自动关机已禁用：{exc}', file=sys.stderr)
    while True:
        try:
            with instances(base) as devices:
                for name, cid, ipc in devices.values():
                    try:
                        mode = ipc / 'hwc-mode.sock'
                        lock_path = base / name / '.stream.lock'
                        key = (cid, mode.stat().st_ino, lock_path.stat().st_mtime_ns if lock_path.exists() else None)
                        if applied.get(name) == key:
                            continue
                        lock = mpp.stream_lock(lock_path)
                        try:
                            target = mpp.low_mode(check_display(cid))
                            mpp.set_mode(str(mode), *target)
                            mpp.wait_mode(cid, *target, idle=True, mode_socket=str(mode))
                            applied[name] = key
                            print(f'{name} 空闲降载：{target}，不采集、不编码')
                        finally:
                            os.close(lock)
                    except BlockingIOError:
                        continue
                    except FAILURES as exc:
                        print(f'{name} 空闲降载失败：{exc}，稍后重试', file=sys.stderr)
                if limit is not None:
                    try:
                        auto_shutdown(base, [(n, cid) for n, cid, _ in devices.values()], seen, limit)
                    except FAILURES as exc:
                        print(f'自动关机检查失败：{exc}，稍后重试', file=sys.stderr)
                applied = {n: applied[n] for n, _, _ in devices.values() if n in applied}
                seen = {n: seen[n] for n, _, _ in devices.values() if n in seen}
        except FAILURES as exc:
            print(f'空闲巡检失败：{exc}，稍后重试', file=sys.stderr)
        time.sleep(8)


def tile(index, columns, width, height):
    tw, th = TILE
    scale = min(tw / width, th / height)
    w, h = (int(v * scale) & ~1 for v in (width, height))
    return (index % columns * tw + (tw - w) // 2,
            index // columns * th + (th - h) // 2, w, h)


def restore(mode, boot):
    try:
        mpp.set_mode(mode, *mpp.low_mode(boot))
    except FAILURES as exc:
        print(f'预览退出降载失败：{exc}，由空闲巡检重试', file=sys.stderr)


def pid_namespace(path):
    # PID 名称空间由内核在进程创建时固定，容器内无法改写，不能拿容器可写的文件或参数充当凭据。
    info = os.stat(path)
    return info.st_dev, info.st_ino


@contextmanager
def encoder_display(base, peer_pid):
    """ADB 硬编采集：核对来源属于哪个受管实例，独占其采集锁并只恢复启动刷新率，退出交给空闲巡检降档。"""
    if type(peer_pid) is not int or peer_pid <= 0:
        raise ValueError('采集进程标识无效，已拒绝调整显示')
    try:
        peer = pid_namespace(f'/proc/{peer_pid}/ns/pid')
    except OSError:
        raise ValueError('采集进程已退出或不可见，请重新连接后重试') from None
    with instances(base) as devices:
        matches = []
        for name, cid, ipc in devices.values():
            try:
                if pid_namespace(ipc.parents[1] / 'ns' / 'pid') == peer:
                    matches.append((name, cid, ipc))
            except OSError:
                continue
        if len(matches) != 1:
            raise ValueError('采集进程不属于唯一受管安卓实例，已拒绝调整显示')
        name, cid, ipc = matches[0]
        lock_path = base / name / '.stream.lock'
        try:
            lock = mpp.stream_lock(lock_path, deadline=time.monotonic() + 3)
        except BlockingIOError:
            raise RuntimeError('实例正在串流或切换显示，请退出其它采集后重试') from None
        try:
            os.utime(lock)
            mode = str(ipc / 'hwc-mode.sock')
            boot = check_display(cid)
            # 只提刷新率，分辨率沿用当前物理尺寸；改尺寸会让安卓编码器重建，采集端反复重连。
            target = mpp.display_geometry(cid, wake=True)[5]
            mpp.set_mode(mode, target, boot[1])
            mpp.wait_mode(cid, target, boot[1], mode_socket=mode)
            print(f'{name} ADB 硬编采集：保持当前物理尺寸 {target[0]}×{target[1]}，'
                  f'恢复启动刷新率 {boot[1]} Hz', file=sys.stderr)
            yield cid
            print(f'{name} ADB 硬编采集结束，由空闲巡检降档', file=sys.stderr)
        finally:
            with suppress(OSError):
                os.utime(lock)
            os.close(lock)


def prepare(cid, ipc, cleanup):
    boot = check_display(cid)
    mpp.display_geometry(cid, wake=True)
    mode = str(ipc / 'hwc-mode.sock')
    target = mpp.low_mode(boot, preview=True)
    cleanup.callback(restore, mode, boot)
    mpp.set_mode(mode, *target)
    return mpp.wait_mode(cid, *target, mode_socket=mode)


def refresh(cid):
    subprocess.run(['docker', 'exec', cid, 'service', 'call', 'SurfaceFlinger', '1004'],
                   check=True, stdout=subprocess.DEVNULL, timeout=4)


def compose(client, sources, library):
    from rga import Canvas

    columns = math.ceil(math.sqrt(len(sources)))
    width, height = columns * TILE[0], math.ceil(len(sources) / columns) * TILE[1]
    with ExitStack() as stack:
        cleanups = [stack.enter_context(ExitStack()) for _ in sources]
        # 即使某台启动失败，也要等其余模式请求结束再逐台恢复。
        workers = stack.enter_context(ThreadPoolExecutor(max_workers=4))
        jobs = [workers.submit(prepare, cid, ipc, cleanup)
                for (cid, ipc), cleanup in zip(sources, cleanups)]
        geometry = [job.result() for job in jobs]
        buffers = stack.enter_context(ExitStack())
        canvas = buffers.enter_context(Canvas(width, height))
        encoder = mpp.Encoder(library, width, height, canvas.stride, FPS, 4_000_000, 0, web=True)
        stack.callback(encoder.close)
        streams = {}
        for i, (_, ipc) in enumerate(sources):
            hwc = stack.enter_context(socket.socket(socket.AF_UNIX))
            hwc.settimeout(0.6)
            hwc.connect(str(ipc / 'hwcomposer.sock'))
            streams[hwc] = i
        updates = [workers.submit(refresh, cid) for cid, _ in sources]
        seen = set()
        now = time.monotonic()
        deadline, next_check, next_encode = now + 8, now + 2, now
        first = True
        while True:
            ready = select.select([client, *streams], [], [], max(0, next_encode - time.monotonic()))[0]
            if client in ready:
                return
            for hwc in ready:
                i = streams[hwc]
                fields, fd = mpp.receive_frame(hwc)
                try:
                    w, h, stride = mpp.frame_layout(fields, os.fstat(fd).st_size)
                    rotation, lw, lh, _, _, expected = geometry[i]
                    if (w, h) != expected:
                        if i not in seen:
                            continue
                        raise RuntimeError('预览中物理尺寸改变，请关闭后重试')
                    canvas.blit(fd, w, h, stride, (-rotation) % 4, *tile(i, columns, lw, lh))
                    seen.add(i)
                finally:
                    os.close(fd)
                    hwc.sendall(b'\1')
            now = time.monotonic()
            if now >= next_check and all(job.done() for job in updates):
                current = [job.result() for job in updates]
                if current[0] and current != geometry:
                    if any(a[5] != b[5] for a, b in zip(current, geometry)):
                        raise RuntimeError('预览视口发生变化，请检查显示设置后重新连接')
                    # 横竖切换后重建清零的画布，避免边缘残留上一方向的内容。
                    geometry = current
                    buffers.close()
                    canvas = buffers.enter_context(Canvas(width, height))
                    seen.clear()
                    deadline = now + 8
                    updates = [workers.submit(refresh, cid) for cid, _ in sources]
                else:
                    updates = [workers.submit(mpp.display_geometry, cid) for cid, _ in sources]
                next_check = now + 2
            if now < next_encode:
                continue
            next_encode = now + 1 / FPS
            if len(seen) < len(sources):
                if now > deadline:
                    raise RuntimeError('等待安卓预览首帧超时，请检查屏幕状态后重试')
                continue
            data = encoder.encode(canvas.fd, canvas.size)
            if not data or (first and (not data.startswith(b'\0\0\0\1\x67') or b'\0\0\1\x65' not in data)):
                raise RuntimeError('预览硬编帧不完整，请检查 MPP 后重试')
            client.sendall(struct.pack('>I', len(data)) + data)
            first = False


def mosaic(base, stream):
    started = False
    with socket.socket(fileno=0) as client:
        client.settimeout(3)
        try:
            with client.makefile('rb') as reader:
                raw = reader.readline(1025)
            if not raw.endswith(b'\n') or len(raw) > 1024:
                raise ValueError('预览请求过长或不完整，请重新选择设备')
            ports = ports_from(raw)
            with ExitStack() as stack:
                with instances(base) as devices:
                    if not all(p in devices for p in ports):
                        raise ValueError('实例未运行或未通过受管核对，请刷新后重试')
                    # 空闲巡检可能正在确认刷新周期。整组共用一个等待预算，不按实例累加。
                    deadline = time.monotonic() + 4
                    locks = []
                    for p in sorted(ports):
                        lock = mpp.stream_lock(base / devices[p][0] / '.stream.lock', deadline=deadline)
                        stack.callback(os.close, lock)
                        locks.append(lock)
                    sources = [devices[p][1:] for p in ports]
                    for lock in locks:
                        os.utime(lock)
                client.sendall(b'OK\n')
                started = True
                client.settimeout(0.5)
                compose(client, sources, (stream / 'mpp-library').read_text().strip())
        except (BrokenPipeError, ConnectionResetError):
            return
        except FAILURES as exc:
            print(f'多屏预览失败：{exc}', file=sys.stderr)
            if isinstance(exc, BlockingIOError):
                reason = '实例正在串流或维护，请关闭占用后重试'
            elif isinstance(exc, (ValueError, RuntimeError)):
                reason = str(exc).splitlines()[0][:200]
            else:
                reason = '预览设备或硬件调用失败，请检查板端日志后重试'
            client.sendall((b'\0' * 4 if started else b'ERR ') + reason.encode() + b'\n')


if __name__ == '__main__':
    base = Path(os.environ['ARK_MANAGER']).parent
    stream = base / 'stream'
    sys.path.insert(0, str(stream))
    mpp = importlib.import_module('redroid-mpp')
    if sys.argv[1:] == ['idle']:
        idle(base)
    elif sys.argv[1:] == ['mosaic']:
        def stop(*_):
            raise SystemExit
        signal.signal(signal.SIGTERM, stop)
        mosaic(base, stream)
