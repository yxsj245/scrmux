"""板端：把 reDroid 合成器的线性 RGBA DMA-BUF 直接交给 VEPU。"""

from concurrent.futures import ThreadPoolExecutor
import ctypes as c
import fcntl
import os
import re
import select
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time


P = c.c_void_p
ref = c.byref
RGBA = 0x1000D  # mpp_frame.h: MPP_FMT_RGBA8888


class BufferInfo(c.Structure):
    _fields_ = [('type', c.c_int), ('size', c.c_size_t), ('ptr', P),
                ('handle', P), ('fd', c.c_int), ('index', c.c_int)]


def check(rc, step):
    if rc:
        raise RuntimeError(f'{step}失败，MPP 返回 {rc}，请检查驱动和库后重试')


def checked_size(width, height):
    if (min(width, height) < 200 or min(width, height) > 2160 or
            max(width, height) > 3840 or (width | height) & 1):
        raise ValueError('尺寸须为偶数，短边 200 至 2160，长边不超过 3840')
    return width, height


def aligned_rows(height):
    return (height + 15) & ~15


class InsufficientRows(RuntimeError):
    pass


def physical(size, rotation):
    return size[::-1] if rotation % 2 else size


def set_mode(path, size, fps=None, *, retry=False):
    width, height = checked_size(*size)
    payload, reply = struct.pack('<II', width, height), b'1'
    if fps is not None:
        if not 1 <= fps <= 240:
            raise ValueError('安卓物理刷新率须在 1 至 240 Hz 之间')
        flag = 0xc0000000 if retry else 0x80000000
        payload, reply = struct.pack('<III', width | flag, height, fps), b'2'
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(3)
        sock.connect(path)
        sock.sendall(payload)
        if sock.recv(1) != reply:
            raise RuntimeError('合成器拒绝物理模式，请核对动态刷新率组件后重试')


def boot_mode(container):
    props = subprocess.check_output(['docker', 'exec', container, 'getprop'], timeout=5)
    values = dict(re.findall(rb'(?m)^\[ro.boot.redroid_(width|height|fps)\]: \[(\d+)\]', props))
    if len(values) != 3 or not 1 <= int(values[b'fps']) <= 240:
        raise RuntimeError('安卓启动显示参数无效，请核对实例配置后重试')
    return checked_size(int(values[b'width']), int(values[b'height'])), int(values[b'fps'])


def low_mode(boot, preview=False):
    size, fps = boot
    edge = min(max(size), 1152 if preview else 960)
    target = tuple(max(200, round(v * edge / max(size) / 2) * 2) for v in size)
    return target, min(fps, 10 if preview else 5)


class Encoder:
    def __init__(self, library, width, height, stride, fps, bitrate, rotation, *, web=False):
        m = self.m = c.CDLL(library)
        m.mpp_packet_get_pos.restype = P
        m.mpp_packet_get_length.restype = c.c_size_t
        self.ctx, self.frame = P(), P()
        api = c.POINTER(P)()
        check(m.mpp_create(ref(self.ctx), ref(api)), '创建编码器')
        # rk_mpi.h 的 MppApi：首项是两个 uint32，随后为函数指针表。
        if c.sizeof(P) != 8 or c.cast(api, c.POINTER(c.c_uint32))[0] != 184 or c.sizeof(BufferInfo) != 40:
            raise RuntimeError('MPP 接口布局不兼容，请先核实板端头文件')
        self.put = c.CFUNCTYPE(c.c_int, P, P)(api[5])
        self.get = c.CFUNCTYPE(c.c_int, P, P)(api[6])
        control = c.CFUNCTYPE(c.c_int, P, c.c_int, P)(api[14])
        self.control = control
        check(control(self.ctx, 0x200007, ref(c.c_int64(500))), '设置输出超时')
        check(m.mpp_init(self.ctx, 1, 7), '启动 AVC 硬编码')
        cfg = P()
        check(m.mpp_enc_cfg_init(ref(cfg)), '创建编码参数')
        check(control(self.ctx, 0x320002, cfg), '读取编码参数')
        layout = dict(width=width, height=height, hor_stride=stride, ver_stride=aligned_rows(height))
        params = {f'prep:{key}': value for key, value in layout.items()}
        params.update({'prep:format': RGBA, 'prep:rotation': rotation, 'rc:mode': 1, 'rc:gop': fps,
                       'rc:bps_target': bitrate, 'rc:bps_max': bitrate * 17 // 16,
                       'rc:bps_min': bitrate * 15 // 16, 'rc:fps_in_num': fps,
                       'rc:fps_out_num': fps, 'rc:fps_in_denom': 1, 'rc:fps_out_denom': 1,
                       'h264:profile': 100, 'h264:level': 52 if width * height > 1920 * 1080 or bitrate > 62500000 else 42,
                       'h264:cabac_en': 1})
        if web:
            # 网页只发逐行 I/P 帧，按解码顺序显示。MPP 高 16 位选中约束 4、5，低 16 位启用它们。
            params.update({'h264:poc_type': 2, 'h264:constraint_set': 0x00300030})
        for key, value in params.items():
            check(m.mpp_enc_cfg_set_s32(cfg, key.encode(), value), f'设置 {key}')
        check(control(self.ctx, 0x320001, cfg), '应用编码参数')
        m.mpp_enc_cfg_deinit(cfg)
        check(m.mpp_frame_init(ref(self.frame)), '创建输入帧')
        for key, value in layout.items():
            getattr(m, 'mpp_frame_set_' + key)(self.frame, value)
        m.mpp_frame_set_fmt(self.frame, RGBA)

    def encode(self, fd, size):
        m = self.m
        info = BufferInfo(2, size, None, None, fd, -1)  # MPP_BUFFER_TYPE_EXT_DMA
        buf, packet = P(), P()
        check(m.mpp_buffer_import_with_tag(None, ref(info), ref(buf), b'hwc', b'encode'), '导入 DMA-BUF')
        m.mpp_frame_set_buffer(self.frame, buf)
        m.mpp_buffer_put_with_caller(buf, b'encode')
        check(self.put(self.ctx, self.frame), '提交画面')
        check(self.get(self.ctx, ref(packet)), '取编码帧')
        if not packet:
            raise RuntimeError('硬编码超时，请检查 VEPU 状态后重试')
        data = c.string_at(m.mpp_packet_get_pos(packet), m.mpp_packet_get_length(packet))
        m.mpp_packet_deinit(ref(packet))
        m.mpp_frame_set_buffer(self.frame, None)
        return data

    def close(self):
        self.m.mpp_frame_deinit(ref(self.frame))
        self.m.mpp_destroy(self.ctx)


def write_frame(out, data, pts, width, height, logical_width, logical_height, first):
    # scrcpy 会话、编解码配置及关键帧使用不同的包标志。
    if not data:
        raise RuntimeError('硬编码器返回空帧')
    if first:
        end = re.search(b'\x00\x00\x00?\x01[\x06\x65]', data)
        if not data.startswith(b'\0\0\0\1\x67') or not end or b'\0\0\1\x68' not in data[:end.start()]:
            raise RuntimeError('无法分离 H.264 参数集')
        out.write(struct.pack('>IIIII', 1 << 31, width, height, logical_width, logical_height))
        out.write(struct.pack('>QI', 1 << 62, end.start()))
        out.write(data[:end.start()])
        data = data[end.start():]
    if b'\0\0\1\x65' in data:
        pts |= 1 << 61
    out.write(struct.pack('>QI', pts, len(data)))
    out.write(data)
    out.flush()


def receive_frame(hwc):
    raw, fds = bytearray(), []
    try:
        # 安卓 12 可能先送 64 字节头，再用最后一个字节附带 DMA-BUF。
        while len(raw) < 65:
            part, received, flags, _ = socket.recv_fds(hwc, 65 - len(raw), 1)
            fds.extend(received)
            if not part or len(fds) > 1 or flags & (socket.MSG_CTRUNC | socket.MSG_TRUNC):
                raise RuntimeError('合成器连接已断开或帧传输不完整')
            raw.extend(part)
        if len(fds) != 1:
            raise RuntimeError('合成器未发送单个 DMA-BUF')
        return struct.unpack('<16IB', raw), fds.pop()
    finally:
        for fd in fds:
            os.close(fd)


def frame_layout(fields, size):
    width, height, fmt, _, stride = fields[6:11]
    if (fields[:3] != (12, 1, 12) or fmt != 1 or not 0 < width <= 4096 or
            not 0 < height <= 4096 or (width | height) & 1 or stride % 4 or
            not width * 4 <= stride <= 16384 or stride * height > size or any(fields[11:16])):
        raise RuntimeError('DMA-BUF 不是有效的线性 RGBA 画面，请检查合成器后重试')
    return width, height, stride


def display_geometry(container, wake=False):
    dump = subprocess.check_output(['docker', 'exec', container, 'dumpsys', 'input'], timeout=3)
    inactive = rb'Viewport INTERNAL: displayId=0, [^\r\n]*isActive=\[0\]'
    if wake and re.search(inactive, dump):
        print('主屏休眠，正在为网页串流唤醒', file=sys.stderr)
        subprocess.run(['docker', 'exec', container, 'input', 'keyevent', 'KEYCODE_WAKEUP'],
                       stdout=subprocess.DEVNULL, timeout=3, check=True)
        deadline = time.monotonic() + 2
        while re.search(inactive, dump):
            if time.monotonic() >= deadline:
                raise RuntimeError('安卓主屏唤醒超时，请检查电源状态后重连')
            time.sleep(0.08)
            dump = subprocess.check_output(['docker', 'exec', container, 'dumpsys', 'input'], timeout=3)
    match = re.search(
        rb'Viewport INTERNAL: displayId=0, [^\r\n]*?orientation=([0-3]), '
        rb'logicalFrame=\[0, 0, (\d+), (\d+)\], physicalFrame=\[(\d+), (\d+), (\d+), (\d+)\], '
        rb'deviceSize=\[(\d+), (\d+)\], isActive=\[1\]', dump)
    if not match:
        raise RuntimeError('无法确认主屏幕的完整显示区域，已停止以免触控错位')
    rot, lw, lh, x, y, right, bottom, pw, ph = map(int, match.groups())
    if not (0 <= x < right <= pw and 0 <= y < bottom <= ph and
            abs(x+right-pw) <= 2 and abs(y+bottom-ph) <= 2):
        raise RuntimeError('安卓显示区域超出主屏或未居中')
    cw, ch = right-x, bottom-y
    if abs(cw*lh-ch*lw) > 3*max(lw,lh):
        raise RuntimeError('安卓显示比例异常')
    crop = (ch, cw) if rot % 2 else (cw, ch)
    return rot, lw, lh, pw, ph, crop


def verify_gpu(dump):
    if not re.search(rb'(?m)^\s*GLES:[^\n]*\bMali-G610\b', dump):
        raise RuntimeError('未确认 Mali-G610 硬件渲染，拒绝软件回退')


def wait_mode(container, target, fps=None, *, idle=False, mode_socket=None):
    start = time.monotonic()
    deadline = start + 6
    while time.monotonic() < deadline:
        dump = subprocess.check_output(['docker', 'exec', container, 'dumpsys', 'SurfaceFlinger'], timeout=3)
        verify_gpu(dump)
        # Android 16 将宽高改为 resolution，ProjectionSpace 也改用了花括号。
        mode = (re.search(rb'activeMode=\{[^}]*width=(\d+), height=(\d+)', dump) or
                re.search(rb'activeMode=\{[^}]*resolution=(\d+)x(\d+),', dump))
        fb = re.search(rb'framebufferSpace=ProjectionSpace[({]bounds *= *Rect\(0, 0, (\d+), (\d+)\)', dump)
        rate = re.search(rb'activeMode=\{[^}]*?(?:refreshRate|vsyncRate)=([\d.]+)', dump)
        # 安卓 12 切回高刷时 activeMode 可能先变，实际调度仍停留在旧周期。
        ideal = re.search(rb'mIdealPeriod=([\d.]+)', dump)
        if (mode and fb and all(tuple(map(int, m.groups())) == target for m in (mode, fb))
                and (fps is None or rate and abs(float(rate[1]) - fps) < 0.1)):
            if fps and ideal and abs(float(ideal[1]) - 1000 / fps) >= 0.1:
                if mode_socket and time.monotonic() - start >= 1.0:
                    set_mode(mode_socket, target, fps, retry=True)
                    mode_socket = None
                time.sleep(0.08)
                continue
            if idle:
                return
            geo = display_geometry(container)
            if geo[1:3] == geo[3:5] == physical(target, geo[0]) and geo[5] == target:
                return geo
        time.sleep(0.08)
    raise RuntimeError('物理屏、刷新率、合成缓冲与触控视口未同步，请检查显示覆盖后重试')


def read_resize():
    with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as control:
        packet = bytearray()
        deadline = time.monotonic() + 3
        while len(packet) < 8:
            if not select.select([control], [], [], max(0, deadline - time.monotonic()))[0]:
                raise RuntimeError('等待尺寸请求超时，请重连')
            part = control.recv(8 - len(packet))
            if not part:
                break
            packet.extend(part)
    if not packet:
        return None
    if len(packet) != 8:
        raise RuntimeError('尺寸请求不完整，请重连')
    return checked_size(*struct.unpack('>II', packet))


def stream_lock(lock_path, *, deadline=0):
    # 每个实例锁定自己的合成器，互不影响。
    lock = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise RuntimeError('实例投屏锁不是常规文件')
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lock
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    except BaseException:
        os.close(lock)
        raise


def stream(container, library, bitrate, lock_path):
    try:
        lock = stream_lock(lock_path, deadline=time.monotonic() + 3)
    except BlockingIOError:
        raise RuntimeError('已有投屏或正在切换显示模式，请稍后重试') from None
    try:
        os.utime(lock)
        serve(container, library, bitrate)
    finally:
        os.close(lock)


def serve(container, library, bitrate):
    pid = int(subprocess.check_output(['docker', 'inspect', '-f', '{{.State.Pid}}', container], timeout=5))
    if pid <= 0:
        raise RuntimeError('安卓未运行，请启动实例后重试')
    display_socket = f'/proc/{pid}/root/ipc/hwcomposer.sock'
    if not stat.S_ISSOCK(os.stat(display_socket).st_mode):
        raise RuntimeError('未找到画面采集接口，请核对安卓启动状态和模板')
    native, fps = boot_mode(container)
    bitrate = int(bitrate)
    if not 100000 <= bitrate <= 100000000:
        raise ValueError('码率不合法')
    out = sys.stdout.buffer
    web = os.environ.get('REDROID_WEB_REFRESH') == '1'
    out.write(b'VEPU3\n' if web else b'VEPU2\n')
    out.flush()
    if os.read(0, 1) != b'1':
        return
    mode_socket = f'/proc/{pid}/root/ipc/hwc-mode.sock'
    current = display_geometry(container, wake=web)
    if b'Override size:' in subprocess.check_output(['docker', 'exec', container, 'wm', 'size'], timeout=3):
        raise RuntimeError('存在安卓尺寸覆盖，请先恢复主屏原生尺寸')
    display = os.environ.get('REDROID_WEB_DISPLAY') if web else None
    requested = checked_size(*map(int, display.split('x'))) if display else physical(native, current[0])
    def terminate(*_):
        raise InterruptedError('串流结束或输出超时')
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGALRM, terminate)
    run_modes(container, mode_socket, native, current, requested,
              lambda geo: capture(container, library, bitrate, display_socket, fps, web, out, geo), fps)


def run_modes(container, mode_socket, native, current, requested, capture_mode, fps):
    try:
        while requested:
            # 关闭旧采集连接后再发模式请求，避免 HWC 等待旧帧确认时无法重绘。
            target = physical(requested, current[0])
            for attempt in range(2):
                set_mode(mode_socket, target, fps)
                current = wait_mode(container, target, fps, mode_socket=mode_socket)
                # 应用可指定与客户端相反的方向，不再反复切换物理屏追逐逻辑方向。
                try:
                    requested = capture_mode(current)
                    break
                except InsufficientRows:
                    if attempt or target[0] == target[1]:
                        raise
                    # 只交换物理长短边，重新校验另一种布局，不缩放、不放宽容量限制。
                    target = target[::-1]
            if requested:
                current = display_geometry(container)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        set_mode(mode_socket, *low_mode((native, fps)))


def refresh_idle(container, stop, frame):
    # 部分手机解码器要收到下一帧才显示上一帧。复用一次容器连接，不重复发送旧码流。
    command = 'while read -r tick; do service call SurfaceFlinger 1004 >/dev/null || exit 1; printf 1; done'
    try:
        with subprocess.Popen(['docker', 'exec', '-i', container, 'sh', '-c', command],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as proc:
            try:
                while not stop.is_set():
                    if frame.wait(0.08):
                        frame.clear()
                        continue
                    if stop.is_set():
                        break
                    proc.stdin.write(b'1\n')
                    # 每次只允许一个请求在途，避免合成器繁忙时积压重绘。
                    if not select.select([proc.stdout], [], [], 1)[0]:
                        raise TimeoutError('等待重绘确认超时')
                    if proc.stdout.read(1) != b'1':
                        raise OSError('重绘通道已关闭')
            finally:
                proc.stdin.close()
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    proc.kill()
    except OSError as exc:
        if not stop.is_set():
            print(f'静止画面补帧失败：{exc}，已保留原有关键帧刷新，可重连重试', file=sys.stderr)


def capture(container, library, bitrate, display_socket, fps, web, out, geometry):
    encoder = None
    padding = None
    source = geometry[5]
    stop = threading.Event()
    frame = threading.Event() if web else None
    last_idr = 0

    def watch_display():
        nonlocal geometry
        # 合成器等主线程确认每个缓冲区，不能让它等 docker exec 查询或重绘。
        while not stop.is_set():
            subprocess.run(['docker', 'exec', container, 'service', 'call', 'SurfaceFlinger', '1004'],
                           check=True, stdout=subprocess.DEVNULL, timeout=4)
            while not stop.wait(0.5):
                current = display_geometry(container)
                if current != geometry:
                    geometry = current
                    break
                if web and time.monotonic_ns() // 1000 - last_idr >= 1_000_000:
                    break

    with ThreadPoolExecutor(max_workers=2) as worker, socket.socket(socket.AF_UNIX) as hwc:
        hwc.settimeout(2)
        hwc.connect(display_socket)
        first_deadline = time.monotonic() + 5
        try:
            watcher = worker.submit(watch_display)
            if web:
                worker.submit(refresh_idle, container, stop, frame)
            while True:
                ready, _, _ = select.select([hwc, sys.stdin], [], [], 0.5)
                if sys.stdin in ready:
                    return read_resize() if web else None
                if watcher.done():
                    watcher.result()  # 查询失败时停止，不沿用不可信的触控尺寸。
                if encoder is None and time.monotonic() >= first_deadline:
                    raise RuntimeError('合成器没有送出首帧，请检查显示状态后重试')
                if hwc not in ready:
                    continue
                fields, fd = receive_frame(hwc)
                pts = time.monotonic_ns() // 1000
                try:
                    if web:
                        frame.set()
                    size = os.fstat(fd).st_size
                    width, height, stride = frame_layout(fields, size)
                    # 本帧只读取一次，避免方向更新后编码参数和包头来自两次采样。
                    snapshot = geometry
                    rotation, logical_width, logical_height, physical_width, physical_height, crop = snapshot
                    if web and (width, height) != source:
                        if encoder is None:
                            continue
                        raise RuntimeError('合成缓冲尺寸意外改变，已暂停采集以免触控错位')
                    video_width, video_height = (height, width) if rotation % 2 else (width, height)
                    needs_padding = stride * aligned_rows(height) > size
                    layout = width, height, stride, snapshot, needs_padding
                    if (video_width, video_height) != (physical_width, physical_height):
                        if web and encoder is None:
                            continue
                        raise RuntimeError('硬编帧与安卓主屏幕不一致，已停止以免触控错位')
                    if crop != (width, height) or (logical_width, logical_height) != (video_width, video_height):
                        raise RuntimeError('画面与触控不一致，不能使用 CPU 缩放，请恢复原生尺寸')
                    # 直通行数不足才使用 RGA，保持原行距及可见尺寸，不映射像素。
                    if needs_padding:
                        from rga import Canvas
                        try:
                            if padding is None or (padding.stride, padding.height) != (stride, height):
                                if padding is not None:
                                    padding.close()
                                padding = Canvas(stride // 4, height)
                            padding.blit(fd, width, height, stride, 0, 0, 0, width, height)
                        except (OSError, RuntimeError, ValueError) as exc:
                            raise InsufficientRows(f'MPP 直通行数不足且 RGA 补齐失败：{exc}，请调整窗口尺寸后重试') from exc
                    first = encoder is None or initial != layout
                    if first:
                        if encoder is not None:
                            encoder.close()
                            encoder = None
                        initial = layout
                        encoder = Encoder(library, width, height, stride, fps, bitrate, (-rotation) % 4, web=web)
                        route = 'RGA 行对齐' if needs_padding else '原生直通'
                        print(f'MPP 输入 {width}×{height}，{route}，目标码率 {bitrate} bps', file=sys.stderr)
                    elif web and pts - last_idr >= 1_000_000:
                        # 安卓不再编码视频，浏览器的重置请求无法触发安卓关键帧。
                        check(encoder.control(encoder.ctx, 0x320009, None), '请求 MPP 关键帧')
                    data = encoder.encode(padding.fd, padding.size) if needs_padding else encoder.encode(fd, size)
                    if web and b'\0\0\1\x65' in data:
                        last_idr = pts
                finally:
                    os.close(fd)
                    hwc.sendall(b'\1')
                # 网络阻塞不能让合成器一直等下一次确认。
                signal.alarm(5)
                write_frame(out, data, pts, video_width, video_height, logical_width, logical_height, first)
                signal.alarm(0)
        finally:
            stop.set()
            hwc.close()
            if encoder:
                encoder.close()
            if padding:
                padding.close()


if __name__ == '__main__':
    try:
        if len(sys.argv) != 5:
            raise ValueError('缺少实例、MPP 库、码率或投屏锁参数')
        stream(*sys.argv[1:])
    except BrokenPipeError:
        pass
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        if os.environ.get('REDROID_WEB_REFRESH') == '1':
            reason = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else '硬件接口或安卓显示查询失败，请检查板端服务后重试'
            message = reason[:200].encode()
            try:
                os.write(1, struct.pack('>III', 0xffffffff, 0, len(message)) + message)
            except OSError:
                pass
        sys.exit(f'硬编投屏失败：{exc}。请核对实例和设备后重试。')
