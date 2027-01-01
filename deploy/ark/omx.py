"""板端：把安卓 MediaCodec 的 DMA-BUF 直接交给 MPP 硬编（OMX 宿主子进程）。"""
import fcntl
import importlib
import os
from pathlib import Path
import re
import select
import socket
import struct
import sys
import termios

import render


CONFIG = struct.Struct('<4I')
REPLY = struct.Struct('<3I')
MAX_FRAME = 4 * 1024 * 1024
HALF_TIMEOUT = 3  # 秒；只约束半包和发送阻塞，等待下一帧不受此限。
FORMATS = (1, 2)  # Android RGBA_8888、RGBX_8888
IDR_REQUEST = 0x320009


def fdinfo(fd):
    return Path(f'/proc/self/fdinfo/{fd}').read_text()


def check_dmabuf(fd, size):
    """内核只为 DMA-BUF 的 fdinfo 输出 exp_name 与 size，普通文件、管道等会被拒绝。"""
    try:
        info = fdinfo(fd)
    except OSError as exc:
        raise RuntimeError(f'读取 DMA-BUF 信息失败：{exc.strerror}，请重新连接后重试') from exc
    fields = {}
    for line in info.splitlines():
        key, sep, value = line.partition(':')
        if sep:
            fields[key.strip()] = value.strip()
    try:
        exported = int(fields['size'])
    except (KeyError, ValueError):
        raise RuntimeError('收到的文件描述符不是有效的 DMA-BUF（缺少 size），请重新连接后重试') from None
    if not fields.get('exp_name') or 'count' not in fields:
        raise RuntimeError('收到的文件描述符不是有效的 DMA-BUF（缺少导出者信息），请重新连接后重试')
    if exported != size:
        raise RuntimeError(f'DMA-BUF 大小不一致：fdinfo {exported}，文件状态 {size}，请重新连接后重试')


def parse_config(raw):
    width, height, fps, bitrate = CONFIG.unpack(raw)
    try:
        width, height = render.mpp.checked_size(width, height)
    except ValueError as exc:
        raise ValueError(f'安卓请求的编码尺寸无效：{exc}') from None
    if not 1 <= fps <= 240:
        raise ValueError('安卓请求的编码帧率须在 1 至 240 Hz 之间，请重新连接后重试')
    if not 100000 <= bitrate <= 100000000:
        raise ValueError('安卓请求的编码码率须在 100000 至 100000000 bps 之间，请重新连接后重试')
    return width, height, fps, bitrate


def frame_layout(fields, size):
    if fields[8] not in FORMATS:
        raise RuntimeError('DMA-BUF 不是线性 RGBA 或 RGBX 画面，请重新连接后重试')
    # RGBX 的 X 字节与 RGBA 的 alpha 一样不参与 MPP 编码，复用同一套 HWC 布局校验。
    return render.mpp.frame_layout(fields[:8] + (1,) + fields[9:], size)


def split_first(data):
    end = re.search(b'\x00\x00\x00?\x01[\x06\x65]', data)
    if (not data.startswith(b'\0\0\0\1\x67') or not end
            or b'\0\0\1\x68' not in data[:end.start()]):
        raise RuntimeError('硬编首帧缺少 H.264 参数集，请检查 MPP 后重试')
    return data[:end.start()], data[end.start():]


def read_exact(sock, size):
    raw = bytearray()
    while len(raw) < size:
        part = sock.recv(size - len(raw))
        if not part:
            raise RuntimeError('连接在收到完整数据前中断，请重新连接后重试')
        raw.extend(part)
    return bytes(raw)


def wait_packet(sock):
    """等到对端开始发送下一段数据，对端关闭时返回 False；静止画面不计时。"""
    select.select([sock], [], [], None)
    pending = struct.unpack('i', fcntl.ioctl(sock.fileno(), termios.FIONREAD, b'\0\0\0\0'))[0]
    return pending > 0


def serve(client, cid, library):
    mpp = render.mpp
    client.settimeout(HALF_TIMEOUT)
    width, height, fps, bitrate = parse_config(read_exact(client, CONFIG.size))
    encoder = padding = None
    stride = None
    first = True
    try:
        while True:
            # 只有成功收到首帧后才允许静止；空连接不能一直占用硬编和显示锁。
            if not first and not wait_packet(client):
                return
            fields, fd = mpp.receive_frame(client)
            try:
                if fields[16] not in (0, 1):
                    raise RuntimeError('帧头关键帧请求标志无效（须为 0 或 1），请重新连接后重试')
                size = os.fstat(fd).st_size
                frame_width, frame_height, frame_stride = frame_layout(fields, size)
                if (frame_width, frame_height) != (width, height):
                    raise RuntimeError(f'编码画面尺寸与请求不一致：请求 {width}×{height}，'
                                       f'收到 {frame_width}×{frame_height}，请重新连接后重试')
                if stride is None:
                    stride = frame_stride
                elif frame_stride != stride:
                    raise RuntimeError(f'编码画面 stride 在连接中改变：原为 {stride}，'
                                       f'收到 {frame_stride}，请重新连接后重试')
                check_dmabuf(fd, size)
                if first:
                    from virtual_display import launch_empty
                    launch_empty(cid)
                padded = stride * mpp.aligned_rows(height) > size
                if padded and padding is None:
                    from rga import Canvas
                    padding = Canvas(stride // 4, height)
                if encoder is None:
                    encoder = mpp.Encoder(library, width, height, stride, fps, bitrate, 0, web=True)
                if fields[16]:
                    mpp.check(encoder.control(encoder.ctx, IDR_REQUEST, None), '请求 MPP 关键帧')
                if padded:
                    padding.blit(fd, width, height, stride, 0, 0, 0, width, height)
                    data = encoder.encode(padding.fd, padding.size)
                else:
                    data = encoder.encode(fd, size)
            finally:
                os.close(fd)
            if not data:
                raise RuntimeError('硬编码器返回空帧，请检查 MPP 后重试')
            if len(data) > MAX_FRAME:
                raise RuntimeError('单帧硬编码数据超过 4 MiB 上限，请降低码率或分辨率后重试')
            if first:
                config, video = split_first(data)
                if b'\0\0\1\x65' not in video:
                    raise RuntimeError('硬编首帧不是 IDR，请检查 MPP 后重试')
            else:
                config, video = b'', data
            client.sendall(REPLY.pack(len(config), len(video), int(b'\0\0\1\x65' in video)) + config)
            client.sendall(video)
            first = False
    finally:
        if encoder is not None:
            encoder.close()
        if padding is not None:
            padding.close()


def main():
    if len(sys.argv) != 2:
        raise ValueError('缺少采集进程标识，无法启动硬编采集')
    try:
        peer = int(sys.argv[1])
    except ValueError:
        raise ValueError('采集进程标识无效，无法启动硬编采集') from None
    base = Path(os.environ['ARK_MANAGER']).parent
    stream = base / 'stream'
    sys.path.insert(0, str(stream))
    render.mpp = importlib.import_module('redroid-mpp')
    library = (stream / 'mpp-library').read_text().strip()
    with render.encoder_display(base, peer) as cid, socket.socket(fileno=0) as client:
        serve(client, cid, library)


if __name__ == '__main__':
    try:
        main()
    except (BrokenPipeError, ConnectionResetError):
        pass
    except TimeoutError:
        print('OMX 硬编采集失败：等待安卓发送完整数据超时，连接已断开，请重新连接后重试', file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        print(f'OMX 硬编采集失败：{exc}', file=sys.stderr)
        sys.exit(1)
