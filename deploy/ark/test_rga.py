import fcntl
import importlib.util
import mmap
import os
from pathlib import Path
import struct
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('rga', Path(__file__).with_name('rga.py'))
rga = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rga)

SYNC = 0x40086200
RED, GREEN, BLUE, WHITE = (255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255), (255, 255, 255, 255)


def has_board():
    if not any(os.path.exists(path) for path in rga.HEAPS):
        return False
    try:
        rga.device()
    except RuntimeError:
        return False
    return True


BOARD = has_board()


def sync(fd, flags):
    fcntl.ioctl(fd, SYNC, struct.pack('<Q', flags))


def source(fn, width, height, stride=None, rows=None):
    """测试用：CPU 填源 DMA-BUF 后同步；rows 可大于 height，模拟 HWC 按 16 行对齐的缓冲。"""
    stride = stride or width * 4
    rows = rows or height
    fd, size = rga._alloc(stride * rows)
    sync(fd, 2)
    m = mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
    try:
        m[:] = b'\xee' * len(m)  # 行尾和多余行填哨兵，混进画面就说明裁剪错了
        for y in range(height):
            row = bytearray(stride)
            for x in range(width):
                row[4 * x:4 * x + 4] = bytes(fn(x, y))
            m[y * stride:(y + 1) * stride] = row
    finally:
        m.close()
    sync(fd, 6)
    return fd


def pixels(canvas):
    sync(canvas.fd, 1)
    with mmap.mmap(canvas.fd, canvas.size, mmap.MAP_SHARED, mmap.PROT_READ) as m:
        data = m[:]
    sync(canvas.fd, 5)
    return data


def at(data, stride, x, y):
    i = y * stride + x * 4
    return tuple(data[i:i + 4])


def quads(width, height):
    return lambda x, y: [RED, GREEN, WHITE, BLUE][(y * 2 // height) * 2 + (x * 2 // width)]


class ValidationTest(unittest.TestCase):
    def test_heap_fallback(self):
        def allocate(heap, request, alloc):
            if opened.call_count == 1:
                raise OSError(12, '内存不足')
            alloc.fd = 42

        with patch('builtins.open') as opened, patch.object(fcntl, 'ioctl', allocate):
            self.assertEqual(rga._alloc(4096), (42, 4096))
        self.assertEqual([c.args[0] for c in opened.call_args_list],
                         ['/dev/dma_heap/default_cma_region', '/dev/dma_heap/system'])

    def canvas(self):
        canvas = rga.Canvas.__new__(rga.Canvas)
        canvas.width, canvas.height, canvas.stride, canvas.size, canvas.fd = 320, 240, 1280, 1280 * 240, -1
        return canvas

    def test_canvas_limits(self):
        for args in [(33, 100), (100, 33), (8193, 100), (100, 8193), (0, 100), (288.0, 480), (True, 480)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                rga.Canvas(*args)

    def test_validates_arguments_before_hardware(self):
        canvas = self.canvas()
        base = dict(fd=0, width=64, height=48, stride=256, rotation=0, x=0, y=0, w=64, h=48)
        for change in [dict(width=33), dict(height=33), dict(width=8193), dict(height=8193),
                       dict(stride=252), dict(stride=255), dict(stride=32772),
                       dict(rotation=4), dict(rotation=-1), dict(rotation=1.0),
                       dict(w=33), dict(h=33), dict(w=0), dict(x=-1), dict(y=-1),
                       dict(x=257), dict(y=193), dict(fd=-1), dict(fd='3'), dict(width=64.0)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                canvas.blit(**{**base, **change})

    def test_closed_canvas(self):
        with self.assertRaises(RuntimeError):
            self.canvas().blit(0, 64, 48, 256, 0, 0, 0, 64, 48)


@unittest.skipUnless(BOARD, '需要 rockchip-rga 设备与 DMA heap')
class BoardTest(unittest.TestCase):
    def test_canvas_zeroed_and_layout(self):
        with rga.Canvas(64, 40) as cv:
            # 50 行的画布按 16 行对齐到 64 行分配与设格式，留给 MPP 的 ver_stride。
            self.assertEqual((cv.width, cv.height, cv.stride, cv.size), (64, 40, 256, 256 * 48))
            self.assertEqual(pixels(cv), bytes(cv.size))
        with rga.Canvas(288, 480) as cv:
            self.assertEqual((cv.stride, cv.size), (288 * 4, 288 * 4 * 480))
            self.assertEqual(pixels(cv), bytes(cv.size))

    def test_copy_placement_and_alpha(self):
        src = source(lambda x, y: ((x * 3) % 256, (y * 5) % 256, 77, (x + y) % 256), 64, 48)
        try:
            with rga.Canvas(100, 80) as cv:
                cv.blit(src, 64, 48, 256, 0, 10, 5, 64, 48)
                data = pixels(cv)
                for x, y in [(10, 5), (73, 52), (10, 52), (73, 5), (42, 29)]:
                    self.assertEqual(at(data, cv.stride, x, y),
                                     ((x - 10) * 3 % 256, (y - 5) * 5 % 256, 77, (x - 10 + y - 5) % 256))
                for x, y in [(9, 5), (74, 5), (10, 4), (10, 53), (0, 0)]:
                    self.assertEqual(at(data, cv.stride, x, y), (0, 0, 0, 0))
        finally:
            os.close(src)

    def test_padded_stride_and_rows(self):
        # 行尾 64 字节填充，并多出 14 行（模拟 HWC 对齐缓冲），都必须裁掉。
        src = source(lambda x, y: (x, y, 77, 255), 64, 50, stride=320, rows=64)
        try:
            with rga.Canvas(120, 80) as cv:
                cv.blit(src, 64, 50, 320, 0, 10, 10, 64, 50)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 10, 10), (0, 0, 77, 255))
                self.assertEqual(at(data, cv.stride, 73, 59), (63, 49, 77, 255))
                self.assertEqual(at(data, cv.stride, 30, 40), (20, 30, 77, 255))
                for x, y in [(9, 10), (74, 10), (10, 9), (10, 60), (10, 70)]:
                    self.assertEqual(at(data, cv.stride, x, y), (0, 0, 0, 0))
        finally:
            os.close(src)

    def test_buffer_tail_not_whole_rows(self):
        # 真实 HWC 缓冲：648x1152、stride 2624、容量 3,051,520 字节，只有 1162 行余 2432 字节。
        fd, size = rga._alloc(3051520)
        try:
            self.assertEqual(size, 3051520)
            sync(fd, 2)
            with mmap.mmap(fd, os.fstat(fd).st_size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE) as m:
                m[:] = bytes((30, 60, 90, 255)) * (len(m) // 4)
            sync(fd, 6)
            with rga.Canvas(288, 480) as cv:
                cv.blit(fd, 648, 1152, 2624, 0, 0, 0, 270, 480)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 5, 5), (30, 60, 90, 255))
                self.assertEqual(at(data, cv.stride, 269, 479), (30, 60, 90, 255))
                self.assertEqual(at(data, cv.stride, 270, 5), (0, 0, 0, 0))
        finally:
            os.close(fd)

    def test_scale_compose_and_overwrite(self):
        red = source(lambda x, y: RED, 48, 48)
        green = source(lambda x, y: GREEN, 48, 48)
        blue = source(lambda x, y: BLUE, 48, 48)
        quads_src = source(quads(96, 64), 96, 64)
        try:
            with rga.Canvas(400, 300) as cv:
                cv.blit(red, 48, 48, 192, 0, 0, 30, 96, 96)
                cv.blit(green, 48, 48, 192, 0, 100, 10, 48, 48)
                cv.blit(quads_src, 96, 64, 384, 0, 200, 50, 160, 100)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 50, 60), RED)
                self.assertEqual(at(data, cv.stride, 95, 60), RED)
                self.assertEqual(at(data, cv.stride, 96, 60), (0, 0, 0, 0))
                self.assertEqual(at(data, cv.stride, 120, 20), GREEN)
                self.assertEqual(at(data, cv.stride, 98, 20), (0, 0, 0, 0))
                for point, color in [((240, 75), RED), ((320, 75), GREEN), ((240, 125), WHITE), ((320, 125), BLUE)]:
                    self.assertEqual(at(data, cv.stride, *point), color)
                self.assertEqual(at(data, cv.stride, 399, 299), (0, 0, 0, 0))
                cv.blit(blue, 48, 48, 192, 0, 0, 30, 96, 96)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 50, 60), BLUE)
                self.assertEqual(at(data, cv.stride, 95, 125), BLUE)
                self.assertEqual(at(data, cv.stride, 96, 60), (0, 0, 0, 0))
                self.assertEqual(at(data, cv.stride, 120, 20), GREEN)
        finally:
            for fd in (red, green, blue, quads_src):
                os.close(fd)

    def test_rotation_clockwise(self):
        src = source(quads(64, 48), 64, 48)
        expected = {
            0: (RED, GREEN, WHITE, BLUE),
            1: (WHITE, RED, BLUE, GREEN),
            2: (BLUE, WHITE, GREEN, RED),
            3: (GREEN, BLUE, RED, WHITE),
        }
        try:
            for rot, colors in expected.items():
                dw, dh = (48, 64) if rot % 2 else (64, 48)
                with rga.Canvas(100, 100) as cv:
                    cv.blit(src, 64, 48, 256, rot, 20, 10, dw, dh)
                    data = pixels(cv)
                    got = (at(data, cv.stride, 20 + dw // 4, 10 + dh // 4),
                           at(data, cv.stride, 20 + 3 * dw // 4, 10 + dh // 4),
                           at(data, cv.stride, 20 + dw // 4, 10 + 3 * dh // 4),
                           at(data, cv.stride, 20 + 3 * dw // 4, 10 + 3 * dh // 4))
                    self.assertEqual(got, colors, f'rotation={rot}')
                    self.assertEqual(at(data, cv.stride, 5, 5), (0, 0, 0, 0))
        finally:
            os.close(src)

    def test_rotation_with_padded_stride(self):
        src = source(quads(64, 48), 64, 48, stride=384, rows=64)
        try:
            with rga.Canvas(100, 100) as cv:
                cv.blit(src, 64, 48, 384, 1, 20, 10, 48, 64)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 32, 26), WHITE)
                self.assertEqual(at(data, cv.stride, 56, 26), RED)
                self.assertEqual(at(data, cv.stride, 32, 58), BLUE)
                self.assertEqual(at(data, cv.stride, 56, 58), GREEN)
        finally:
            os.close(src)

    def test_layout_change_inside_canvas(self):
        a = source(lambda x, y: (x, y, 1, 255), 64, 48, stride=320)
        b = source(lambda x, y: (200, 100, 50, 255), 128, 96)
        c = source(lambda x, y: (9, 8, 7, 255), 64, 48, stride=384, rows=64)
        try:
            with rga.Canvas(200, 150) as cv:
                cv.blit(a, 64, 48, 320, 0, 0, 0, 64, 48)
                cv.blit(b, 128, 96, 512, 0, 70, 0, 128, 96)
                cv.blit(a, 64, 48, 320, 0, 0, 0, 64, 48)
                cv.blit(c, 64, 48, 384, 0, 0, 0, 64, 48)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 0, 0), (9, 8, 7, 255))
                self.assertEqual(at(data, cv.stride, 63, 47), (9, 8, 7, 255))
                self.assertEqual(at(data, cv.stride, 70, 0), (200, 100, 50, 255))
                self.assertEqual(at(data, cv.stride, 197, 95), (200, 100, 50, 255))
                self.assertEqual(at(data, cv.stride, 69, 0), (0, 0, 0, 0))
        finally:
            for fd in (a, b, c):
                os.close(fd)

    def test_bad_source_recovers(self):
        src = source(lambda x, y: (1, 2, 3, 255), 64, 64)
        bad = os.open('/dev/zero', os.O_RDONLY)
        try:
            with rga.Canvas(300, 100) as cv:
                cv.blit(src, 64, 64, 256, 0, 0, 0, 64, 64)
                with self.assertRaises(RuntimeError):
                    cv.blit(bad, 64, 64, 256, 0, 0, 0, 64, 64)
                cv.blit(src, 64, 64, 256, 0, 70, 0, 64, 64)
                data = pixels(cv)
                self.assertEqual(at(data, cv.stride, 10, 10), (1, 2, 3, 255))
                self.assertEqual(at(data, cv.stride, 80, 10), (1, 2, 3, 255))
        finally:
            os.close(bad)
            os.close(src)

    def test_repeated_blits(self):
        colors = [source(lambda x, y, c=c: c, 64, 64) for c in (RED, GREEN, BLUE)]
        try:
            with rga.Canvas(300, 80) as cv:
                for i in range(30):
                    cv.blit(colors[i % 3], 64, 64, 256, 0, 80 * (i % 3), 0, 64, 64)
                data = pixels(cv)
                for i, color in enumerate((RED, GREEN, BLUE)):
                    self.assertEqual(at(data, cv.stride, 80 * i + 10, 10), color)
                self.assertEqual(at(data, cv.stride, 250, 10), (0, 0, 0, 0))
        finally:
            for fd in colors:
                os.close(fd)

    def test_mosaic_canvas_cells(self):
        with rga.Canvas(1152, 480) as cv:
            self.assertEqual((cv.stride, cv.size), (4608, 4608 * 480))
            # 长边 960 的主画面 960x540 等比缩到 288x162，垂直居中放进第一格。
            fd, size = rga._alloc(960 * 540 * 4)
            sync(fd, 2)
            with mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE) as m:
                m[:] = bytes((30, 60, 90, 255)) * (960 * 540)
            sync(fd, 6)
            try:
                cv.blit(fd, 960, 540, 3840, 0, 0, 159, 288, 162)
            finally:
                os.close(fd)
            data = pixels(cv)
            self.assertEqual(at(data, cv.stride, 5, 200), (30, 60, 90, 255))
            self.assertEqual(at(data, cv.stride, 287, 320), (30, 60, 90, 255))
            self.assertEqual(at(data, cv.stride, 5, 158), (0, 0, 0, 0))
            self.assertEqual(at(data, cv.stride, 5, 321), (0, 0, 0, 0))
            self.assertEqual(at(data, cv.stride, 288, 200), (0, 0, 0, 0))
            # 竖屏 540x960 顺时针转 90° 后放入第四格。
            fd, size = rga._alloc(540 * 960 * 4)
            sync(fd, 2)
            with mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE) as m:
                m[:] = bytes((200, 100, 50, 255)) * (540 * 960)
            sync(fd, 6)
            try:
                cv.blit(fd, 540, 960, 2160, 1, 864, 0, 288, 480)
            finally:
                os.close(fd)
            data = pixels(cv)
            self.assertEqual(at(data, cv.stride, 900, 200), (200, 100, 50, 255))
            self.assertEqual(at(data, cv.stride, 1151, 479), (200, 100, 50, 255))
            self.assertEqual(at(data, cv.stride, 863, 200), (0, 0, 0, 0))

    def test_close_releases_fds(self):
        cv = rga.Canvas(64, 64)
        fd = cv.fd
        cv.close()
        self.assertEqual(cv.fd, -1)
        with self.assertRaises(OSError):
            os.fstat(fd)
        cv.close()
        src = source(lambda x, y: RED, 48, 48)
        try:
            with self.assertRaises(RuntimeError):
                cv.blit(src, 48, 48, 192, 0, 0, 0, 48, 48)
        finally:
            os.close(src)


if __name__ == '__main__':
    unittest.main()
