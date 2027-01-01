"""板端：用 rockchip-rga 的 V4L2 M2M 把线性 RGBA DMA-BUF 缩放、旋转后拼到同一张画布。

画布是清零的线性 AR24 DMA-BUF，优先使用本板低地址 CMA，可直接交 MPP 硬编。
本机驱动只接受 MPLANE，bytesperline 固定为 width*4，宽高 34 至 8192，旋转为顺时针
四分之一圈；不做 alpha 混合，blit 原样覆盖目标矩形，返回时硬件已写完画布。
"""

import ctypes
import fcntl
import os
from pathlib import Path
import select
import struct

HEAPS = ('/dev/dma_heap/default_cma_region', '/dev/dma_heap/system')
_CAPTURE, _OUTPUT, _DMABUF = 9, 10, 4
_CROP, _COMPOSE = 0, 0x100
_ROTATE = 0x00980922
_S_FMT = 0xC0D05605
_S_SELECTION = 0xC040565F
_S_CTRL = 0xC008561C
_REQBUFS = 0xC0145608
_QBUF = 0xC058560F
_DQBUF = 0xC0585611
_STREAMON = 0x40045612
_STREAMOFF = 0x40045613
_ALLOC = 0xC0184800
_FOURCC = struct.unpack('<I', b'AR24')[0]
_MIN, _MAX = 34, 8192
_TIMEOUT = 0.45  # 早于 HWC 的 900 ms 缓冲确认截止时间。


class _Alloc(ctypes.Structure):
    _fields_ = [('len', ctypes.c_uint64), ('fd', ctypes.c_uint32),
                ('fd_flags', ctypes.c_uint32), ('heap_flags', ctypes.c_uint64)]


class _Plane(ctypes.Structure):
    _fields_ = [('bytesused', ctypes.c_uint32), ('length', ctypes.c_uint32),
                ('fd', ctypes.c_int32), ('pad', ctypes.c_uint32),
                ('data_offset', ctypes.c_uint32), ('reserved', ctypes.c_uint32 * 11)]


def device():
    """按名称找到 rockchip-rga 的 /dev/videoN，不依赖固定的节点编号。"""
    for path in Path('/sys/class/video4linux').glob('video*/name'):
        try:
            if path.read_text().strip() == 'rockchip-rga':
                return '/dev/' + path.parent.name
        except OSError:
            continue
    raise RuntimeError('未找到 rockchip-rga 视频设备，请检查内核驱动后重试')


def _ioctl(fd, request, buf, step):
    try:
        fcntl.ioctl(fd, request, buf)
    except OSError as exc:
        raise RuntimeError(f'{step}失败：{exc.strerror}（errno {exc.errno}），请检查 RGA 设备与缓冲后重试') from exc


def _fmt(type_, width, height):
    # 本机内核 7.0.14 的 v4l2_pix_format_mplane 把 width、height 放在 pixelformat 之前，已实测。
    buf = bytearray(208)
    struct.pack_into('<I', buf, 0, type_)
    struct.pack_into('<IIIII', buf, 8, width, height, _FOURCC, 1, 0)
    buf[188] = 1
    return buf


def _parse(buf):
    return struct.unpack_from('<IIIIIII', buf, 8)


def _stream(fd, request, type_, step):
    _ioctl(fd, request, bytearray(struct.pack('<I', type_)), step)


def _alloc(size):
    # 本板 RGA 无法映射部分高地址大段；默认 CMA 在 4 GiB 以下，但空间有限。
    errors = []
    for path in HEAPS:
        try:
            with open(path, 'r+b', buffering=0) as heap:
                alloc = _Alloc(len=size, fd_flags=os.O_RDWR | os.O_CLOEXEC)
                fcntl.ioctl(heap, _ALLOC, alloc)
                return alloc.fd, alloc.len
        except OSError as exc:
            errors.append(f'{path}：{exc.strerror}（errno {exc.errno}）')
    raise RuntimeError(f'分配 {size} 字节 DMA-BUF 失败，{"；".join(errors)}，请检查设备权限和可用内存后重试')


class Canvas:
    """一块清零的线性 RGBA DMA-BUF；同一实例的 blit 共用一个 V4L2 M2M 上下文。"""

    def __init__(self, width, height):
        if any(type(v) is not int for v in (width, height)) or not (_MIN <= width <= _MAX and _MIN <= height <= _MAX):
            raise ValueError(f'画布宽高须为 {_MIN} 至 {_MAX} 的整数（RGA 限制）')
        self.width, self.height = width, height
        self.stride = width * 4
        # MPP 的 ver_stride 向上对齐到 16 行，画布按对齐后的行数设置采集格式并分配。
        self._rows = (height + 15) & ~15
        self.size = self.stride * self._rows
        self._video = -1
        self.fd = -1
        self._streaming = False
        self._out = None
        try:
            self.fd, self.size = _alloc(self.size)
            self._open_video()
        except BaseException:
            self.close()
            raise

    def _open_video(self):
        self._video = os.open(device(), os.O_RDWR | os.O_CLOEXEC)
        self._streaming = False
        self._out = None
        try:
            fmt = _fmt(_CAPTURE, self.width, self._rows)
            _ioctl(self._video, _S_FMT, fmt, '设置画布格式')
            w, h, fourcc, _, _, sizeimage, bpl = _parse(fmt)
            if (w, h, fourcc, sizeimage, bpl) != (self.width, self._rows, _FOURCC, self.size, self.stride):
                raise RuntimeError(f'RGA 画布格式与预期不符：{w}x{h} fourcc={fourcc:#x} stride={bpl} size={sizeimage}')
            self._reqbufs(_CAPTURE, 1)
        except BaseException:
            fd, self._video = self._video, -1
            os.close(fd)
            raise

    def _reqbufs(self, type_, count):
        buf = bytearray(20)
        struct.pack_into('<IIII', buf, 0, count, type_, _DMABUF, 0)
        _ioctl(self._video, _REQBUFS, buf, f'申请 {type_} 队列缓冲区')

    def _buffer(self, type_, fd, length, bytesused):
        plane = _Plane(bytesused=bytesused, length=length, fd=fd)
        buf = bytearray(88)
        struct.pack_into('<II', buf, 0, 0, type_)
        struct.pack_into('<I', buf, 60, _DMABUF)
        struct.pack_into('<Q', buf, 64, ctypes.addressof(plane))
        struct.pack_into('<I', buf, 72, 1)
        return buf, plane

    def _qbuf(self, type_, fd, length):
        buf, plane = self._buffer(type_, fd, length, length)  # plane 必须活到 ioctl 之后
        _ioctl(self._video, _QBUF, buf, f'提交 {type_} 缓冲区')

    def _dqbuf(self, type_, timeout=None):
        buf, plane = self._buffer(type_, -1, 0, 0)  # buf 里存的是 plane 的地址，不能被回收
        if timeout is not None:
            if not select.select([self._video], [], [], timeout)[0]:
                raise RuntimeError(f'等待 RGA 输出超时（{timeout:g} 秒），请检查设备状态后重试')
        _ioctl(self._video, _DQBUF, buf, f'取回 {type_} 缓冲区')
        if struct.unpack_from('<I', buf, 12)[0] & 0x40:
            raise RuntimeError('RGA 处理缓冲区时报错，请检查源缓冲区和参数后重试')

    def _selection(self, type_, target, rect):
        buf = bytearray(64)
        struct.pack_into('<III', buf, 0, type_, target, 0)
        struct.pack_into('<iiii', buf, 12, *rect)
        _ioctl(self._video, _S_SELECTION, buf, '设置 RGA 裁剪/合成区域')
        return struct.unpack_from('<iiii', buf, 12)

    def _stop(self):
        if self._streaming:
            _stream(self._video, _STREAMOFF, _CAPTURE, '停止 RGA 采集队列')
            _stream(self._video, _STREAMOFF, _OUTPUT, '停止 RGA 输出队列')
            self._streaming = False

    def _set_output(self, width, height, stride, rows):
        if self._streaming:
            self._stop()
        if self._out is not None:
            self._reqbufs(_OUTPUT, 0)
        fmt = _fmt(_OUTPUT, stride // 4, rows)
        _ioctl(self._video, _S_FMT, fmt, '设置输入格式')
        w, h, fourcc, _, _, _, bpl = _parse(fmt)
        if (w, h, fourcc, bpl) != (stride // 4, rows, _FOURCC, stride):
            raise RuntimeError(f'RGA 不支持该输入布局（{width}x{height}，stride {stride}）：实际 {w}x{h} stride {bpl}')
        # 驱动把 bytesperline 固定为 width*4，多出的行尾用裁剪去掉。
        rect = self._selection(_OUTPUT, _CROP, (0, 0, width, height))
        if rect != (0, 0, width, height):
            raise RuntimeError(f'RGA 调整输入裁剪区域失败：实际 {rect}')
        self._reqbufs(_OUTPUT, 1)
        self._out = (width, height, stride, rows)

    def blit(self, fd, width, height, stride, rotation, x, y, w, h):
        """把源 DMA-BUF 缩放、顺时针旋转 rotation 个四分之一圈后覆盖画布矩形 (x, y, w, h)。"""
        for value in (width, height, stride, rotation, x, y, w, h):
            if type(value) is not int:
                raise ValueError('源尺寸、stride、rotation 和目标矩形须为整数')
        if not (_MIN <= width <= _MAX and _MIN <= height <= _MAX):
            raise ValueError(f'源宽高须在 {_MIN} 至 {_MAX} 之间（RGA 限制）')
        if stride < width * 4 or stride % 4 or stride > _MAX * 4:
            raise ValueError('stride 须为 4 的倍数，介于 width*4 与 32768 之间')
        if not 0 <= rotation <= 3:
            raise ValueError('rotation 须为 0 至 3 的顺时针四分之一圈数')
        if w < _MIN or h < _MIN or x < 0 or y < 0 or x + w > self.width or y + h > self.height:
            raise ValueError(f'目标矩形须至少 {_MIN}x{_MIN} 且位于画布内')
        if type(fd) is not int or fd < 0:
            raise ValueError('源须为 DMA-BUF 文件描述符')
        if self.fd < 0:
            raise RuntimeError('画布已关闭，无法继续绘制')
        try:
            size = os.fstat(fd).st_size
        except OSError as exc:
            raise ValueError(f'源不是可用的 DMA-BUF 文件描述符：{exc.strerror}') from exc
        need = stride * height
        if size and size < need:
            raise ValueError(f'源 DMA-BUF 容量不足：需要 {need} 字节，实际 {size}')
        # 驱动按整块 DMA-BUF 建页表并要求 plane 长度不超真实容量，声明高度只取能容纳的完整行数再裁剪回画面。
        page = os.sysconf('SC_PAGE_SIZE')
        if size and -(-size // page) > -(-stride * (size // stride) // page) + 1:
            raise ValueError('源 DMA-BUF 尾部不足一行且多跨若干页，RGA 页表无法描述，请改由分配方多留一行容量')
        rows = max(height, size // stride) if size else height
        if rows > _MAX:
            raise ValueError(f'源 DMA-BUF 容量超出 RGA 单帧可描述范围（{rows} 行）')
        try:
            if self._out != (width, height, stride, rows):
                self._set_output(width, height, stride, rows)
            compose = self._selection(_CAPTURE, _COMPOSE, (x, y, w, h))
            if compose != (x, y, w, h):
                raise RuntimeError(f'RGA 调整合成区域失败：实际 {compose}')
            _ioctl(self._video, _S_CTRL, bytearray(struct.pack('<Ii', _ROTATE, rotation * 90)), '设置旋转')
            self._qbuf(_OUTPUT, fd, stride * rows)
            self._qbuf(_CAPTURE, self.fd, self.size)
            if not self._streaming:
                _stream(self._video, _STREAMON, _OUTPUT, '启动 RGA 输出队列')
                _stream(self._video, _STREAMON, _CAPTURE, '启动 RGA 采集队列')
                self._streaming = True
            self._dqbuf(_CAPTURE, _TIMEOUT)
            # 采集完成即任务结束，输出缓冲区可直接取回；poll 只上报采集完成。
            self._dqbuf(_OUTPUT)
        except BaseException:
            self._recover()
            raise

    def _recover(self):
        if self._video >= 0:
            try:
                os.close(self._video)
            except OSError:
                pass
            self._video = -1
        try:
            self._open_video()
        except (OSError, RuntimeError):
            pass

    def close(self):
        if self._video >= 0:
            try:
                self._stop()
            except (OSError, RuntimeError):
                pass
            os.close(self._video)
            self._video = -1
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
