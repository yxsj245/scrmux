import array
import importlib.util
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

import omx
import render


spec = importlib.util.spec_from_file_location('mpp_omx', Path(__file__).with_name('redroid-mpp.py'))
mpp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mpp)

WIDTH, HEIGHT, FPS, BITRATE = 320, 224, 30, 4_000_000
STRIDE = WIDTH * 4
SIZE = STRIDE * HEIGHT  # HEIGHT 是 16 的倍数，可直通 MPP。
SPS = b'\x00\x00\x00\x01\x67\x64\x00\x1f'
PPS = b'\x00\x00\x00\x01\x68\xee\x3c\x80'
IDR = b'\x00\x00\x00\x01\x65\x88\x84\x00'
IDR3 = b'\x00\x00\x01\x65\x88\x84\x00'
PFRAME = b'\x00\x00\x00\x01\x61\x9a\x00'


def header(fmt=1, width=WIDTH, height=HEIGHT, stride=STRIDE):
    return (12, 1, 12, 0, 0, 0, width, height, fmt, 0, stride, 0, 0, 0, 0, 0)


def parsed(fmt=1, width=WIDTH, height=HEIGHT, stride=STRIDE, idr=0):
    return header(fmt, width, height, stride) + (idr,)


def recv_exact(sock, size):
    raw = bytearray()
    while len(raw) < size:
        part = sock.recv(size - len(raw))
        if not part:
            raise EOFError('连接已关闭')
        raw.extend(part)
    return bytes(raw)


class ValidationTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(render, 'mpp', mpp, create=True))

    def test_config_bounds(self):
        raw = struct.pack('<4I', WIDTH, HEIGHT, FPS, BITRATE)
        self.assertEqual(omx.parse_config(raw), (WIDTH, HEIGHT, FPS, BITRATE))
        good = [(200, 200, 1, 100000), (2160, 3840, 240, 100000000)]
        for width, height, fps, bitrate in good:
            raw = struct.pack('<4I', width, height, fps, bitrate)
            self.assertEqual(omx.parse_config(raw), (width, height, fps, bitrate))
        for width, height, fps, bitrate in [(WIDTH - 1, HEIGHT, FPS, BITRATE),
                                            (WIDTH, 198, FPS, BITRATE),
                                            (2162, 2162, FPS, BITRATE),
                                            (3842, 320, FPS, BITRATE),
                                            (WIDTH, HEIGHT, 0, BITRATE),
                                            (WIDTH, HEIGHT, 241, BITRATE),
                                            (WIDTH, HEIGHT, FPS, 99999),
                                            (WIDTH, HEIGHT, FPS, 100000001)]:
            with self.subTest(width=width, height=height, fps=fps, bitrate=bitrate), \
                    self.assertRaises(ValueError):
                omx.parse_config(struct.pack('<4I', width, height, fps, bitrate))

    def test_layout_accepts_rgba_and_rgbx(self):
        for fmt in (1, 2):
            with self.subTest(fmt=fmt):
                self.assertEqual(omx.frame_layout(parsed(fmt=fmt), SIZE), (WIDTH, HEIGHT, STRIDE))
        for fields, size in [(parsed(fmt=0), SIZE),
                             (parsed(fmt=3), SIZE),
                             (parsed(width=WIDTH - 1), SIZE),
                             (parsed(stride=STRIDE + 2), SIZE),
                             (parsed(stride=STRIDE - 4), SIZE),
                             (parsed(stride=STRIDE + 4), SIZE),
                             (parsed(), SIZE - 1)]:
            with self.subTest(fields=fields, size=size), self.assertRaises(RuntimeError):
                omx.frame_layout(fields, size)

    def test_dmabuf_requires_real_fdinfo(self):
        info = f'size:\t{SIZE}\ncount:\t1\nexp_name:\tsystem\nname:\tsystem\n'
        with patch.object(omx, 'fdinfo', return_value=info):
            omx.check_dmabuf(7, SIZE)
        bad = [('', SIZE), (f'size:\t{SIZE}\n', SIZE),
               (f'size:\t{SIZE}\ncount:\t1\n', SIZE),
               (f'size:\t{SIZE}\ncount:\t1\nexp_name:\t\n', SIZE),
               (f'size:\tabc\ncount:\t1\nexp_name:\tsystem\n', SIZE),
               (info, SIZE + 4)]
        for text, size in bad:
            with self.subTest(text=text, size=size), patch.object(omx, 'fdinfo', return_value=text), \
                    self.assertRaises(RuntimeError):
                omx.check_dmabuf(7, size)
        with patch.object(omx, 'fdinfo', side_effect=FileNotFoundError(2, 'No such file')), \
                self.assertRaisesRegex(RuntimeError, 'DMA-BUF'):
            omx.check_dmabuf(7, SIZE)

    def test_first_frame_splits_config(self):
        self.assertEqual(omx.split_first(SPS + PPS + IDR), (SPS + PPS, IDR))
        for data in [b'', PPS + IDR, SPS + IDR, SPS + PPS + PFRAME]:
            with self.subTest(data=data), self.assertRaises(RuntimeError):
                omx.split_first(data)


class ServeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(omx, 'HALF_TIMEOUT', 0.3))

    def fake(self, outputs):
        created, inputs = [], []

        class Encoder:
            def __init__(self, *args, **kwargs):
                self.args, self.kwargs = args, kwargs
                self.ctx = object()
                self.controls = []
                self.closed = False
                created.append(self)

            def control(self, ctx, command, arg):
                self.controls.append((ctx, command, arg))
                return 0

            def encode(self, fd, size):
                inputs.append((size, os.fstat(fd).st_ino))
                return outputs.pop(0)

            def close(self):
                self.closed = True

        fake = types.SimpleNamespace(
            checked_size=mpp.checked_size, aligned_rows=mpp.aligned_rows,
            frame_layout=mpp.frame_layout, receive_frame=mpp.receive_frame,
            check=mpp.check, Encoder=Encoder)
        return fake, created, inputs

    def start(self, client_wait=3):
        server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        errors = []

        def run():
            try:
                omx.serve(server, 'container-1', '/mpp/library')
            except BaseException as exc:
                errors.append(exc)
            finally:
                server.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, client_wait)
        self.addCleanup(client.close)
        return thread, client, errors

    def send_frame(self, sock, source, *, fmt=1, width=WIDTH, height=HEIGHT, stride=STRIDE, idr=0):
        raw = struct.pack('<16I', *header(fmt, width, height, stride)) + bytes([idr])
        sock.sendmsg([raw], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array('i', [source.fileno()]))])

    def reply(self, sock):
        config, video, key = struct.unpack('<3I', recv_exact(sock, omx.REPLY.size))
        return recv_exact(sock, config), recv_exact(sock, video), key

    def virtual(self, launched):
        return types.SimpleNamespace(launch_empty=lambda cid: launched.append(cid))

    def test_protocol_frames_and_keyframe(self):
        fake, created, inputs = self.fake([SPS + PPS + IDR, IDR3, PFRAME])
        launched, checked = [], []
        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual(launched)}), \
                patch.object(omx, 'check_dmabuf', side_effect=lambda fd, size: checked.append(size)):
            thread, client, errors = self.start()
            client.settimeout(5)
            client.sendall(struct.pack('<4I', WIDTH, HEIGHT, FPS, BITRATE))
            with tempfile.TemporaryFile() as a, tempfile.TemporaryFile() as b, \
                    tempfile.TemporaryFile() as c:
                for source in (a, b, c):
                    source.truncate(SIZE)
                self.send_frame(client, a, fmt=2)
                self.assertEqual(self.reply(client), (SPS + PPS, IDR, 1))
                self.send_frame(client, b, idr=1)
                self.assertEqual(self.reply(client), (b'', IDR3, 1))
                self.send_frame(client, c)
                self.assertEqual(self.reply(client), (b'', PFRAME, 0))
                inodes = [os.fstat(source.fileno()).st_ino for source in (a, b, c)]
            client.shutdown(socket.SHUT_WR)
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
        self.assertEqual(launched, ['container-1'])
        self.assertEqual(len(created), 1)
        encoder = created[0]
        self.assertEqual(encoder.args, ('/mpp/library', WIDTH, HEIGHT, STRIDE, FPS, BITRATE, 0))
        self.assertEqual(encoder.kwargs, {'web': True})
        self.assertEqual(encoder.controls, [(encoder.ctx, 0x320009, None)])
        self.assertEqual(inputs, [(SIZE, inode) for inode in inodes])
        self.assertEqual(checked, [SIZE, SIZE, SIZE])
        self.assertTrue(encoder.closed)

    def test_static_screen_waits_without_timeout(self):
        fake, _, _ = self.fake([SPS + PPS + IDR, PFRAME])
        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual([])}), \
                patch.object(omx, 'check_dmabuf'):
            thread, client, errors = self.start()
            client.settimeout(5)
            client.sendall(struct.pack('<4I', WIDTH, HEIGHT, FPS, BITRATE))
            with tempfile.TemporaryFile() as a, tempfile.TemporaryFile() as b:
                for source in (a, b):
                    source.truncate(SIZE)
                self.send_frame(client, a)
                self.assertEqual(self.reply(client)[2], 1)
                time.sleep(0.6)  # 大于 HALF_TIMEOUT，静止画面仍应保持连接。
                self.assertTrue(thread.is_alive())
                self.assertEqual(errors, [])
                self.send_frame(client, b)
                self.assertEqual(self.reply(client)[2], 0)
            client.shutdown(socket.SHUT_WR)
            thread.join(3)
            self.assertEqual(errors, [])

    def test_partial_config_times_out(self):
        fake, _, _ = self.fake([])
        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual([])}):
            thread, client, errors = self.start()
            client.sendall(b'\0\0')
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], TimeoutError)

    def test_partial_frame_times_out(self):
        fake, _, _ = self.fake([])
        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual([])}):
            thread, client, errors = self.start()
            client.sendall(struct.pack('<4I', WIDTH, HEIGHT, FPS, BITRATE))
            client.sendall(b'\0' * 10)  # 帧头只到一半，也没有附带 DMA-BUF。
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], TimeoutError)

    def test_invalid_request_flag_disconnects(self):
        fake, created, _ = self.fake([SPS + PPS + IDR])
        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual([])}), \
                patch.object(omx, 'check_dmabuf'):
            thread, client, errors = self.start()
            client.settimeout(5)
            client.sendall(struct.pack('<4I', WIDTH, HEIGHT, FPS, BITRATE))
            with tempfile.TemporaryFile() as source:
                source.truncate(SIZE)
                self.send_frame(client, source, idr=2)
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIn('标志', str(errors[0]))
            self.assertEqual(created, [])
            self.assertEqual(client.recv(1), b'')

    def test_oversized_frame_disconnects(self):
        fake, created, _ = self.fake([SPS + b'\0' * omx.MAX_FRAME])
        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual([])}), \
                patch.object(omx, 'check_dmabuf'):
            thread, client, errors = self.start()
            client.settimeout(5)
            client.sendall(struct.pack('<4I', WIDTH, HEIGHT, FPS, BITRATE))
            with tempfile.TemporaryFile() as source:
                source.truncate(SIZE)
                self.send_frame(client, source)
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIn('4 MiB', str(errors[0]))
            self.assertTrue(created[0].closed)
            self.assertEqual(client.recv(1), b'')

    def test_short_rows_use_canvas(self):
        height = 200  # 向上对齐到 208 行，源缓冲只有 200 行。
        size = STRIDE * height
        fake, _, inputs = self.fake([SPS + PPS + IDR])
        canvases = []

        class Canvas:
            def __init__(self, width, rows):
                self.width, self.height = width, rows
                self.stride = width * 4
                self.size = self.stride * mpp.aligned_rows(rows)
                self.file = tempfile.TemporaryFile()
                self.file.truncate(self.size)
                self.fd = self.file.fileno()
                self.inode = os.fstat(self.fd).st_ino
                self.blits = []
                self.closed = False
                canvases.append(self)

            def blit(self, fd, width, height, stride, rotation, x, y, w, h):
                self.blits.append((os.fstat(fd).st_size, width, height, stride, rotation, x, y, w, h))

            def close(self):
                self.closed = True
                self.file.close()

        with patch.object(render, 'mpp', fake, create=True), \
                patch.dict(sys.modules, {'virtual_display': self.virtual([]),
                                         'rga': types.SimpleNamespace(Canvas=Canvas)}), \
                patch.object(omx, 'check_dmabuf'):
            thread, client, errors = self.start()
            client.settimeout(5)
            client.sendall(struct.pack('<4I', WIDTH, height, FPS, BITRATE))
            with tempfile.TemporaryFile() as source:
                source.truncate(size)
                self.send_frame(client, source, height=height)
                self.assertEqual(self.reply(client), (SPS + PPS, IDR, 1))
            client.shutdown(socket.SHUT_WR)
            thread.join(3)
            self.assertEqual(errors, [])
            self.assertEqual(len(canvases), 1)
            canvas = canvases[0]
            self.assertEqual((canvas.width, canvas.height, canvas.stride, canvas.size),
                             (WIDTH, height, STRIDE, STRIDE * mpp.aligned_rows(height)))
            self.assertEqual(canvas.blits, [(size, WIDTH, height, STRIDE, 0, 0, 0, WIDTH, height)])
            self.assertEqual(inputs, [(canvas.size, canvas.inode)])
            self.assertTrue(canvas.closed)


class MainTest(unittest.TestCase):
    def test_display_and_socket_close_with_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            stream = Path(tmp) / 'stream'
            stream.mkdir()
            (stream / 'mpp-library').write_text('/mpp/library')
            for failure in (None, RuntimeError('模拟断开')):
                events = []

                class Display:
                    def __enter__(self):
                        events.append('display-enter')
                        return 'container-1'

                    def __exit__(self, *_):
                        events.append('display-exit')
                        return False

                class Client:
                    def __enter__(self):
                        return self

                    def __exit__(self, *_):
                        events.append('socket-close')
                        return False

                with self.subTest(failure=failure), \
                        patch.dict(os.environ, {'ARK_MANAGER': str(Path(tmp) / 'manager')}), \
                        patch.object(sys, 'argv', ['omx.py', '1234']), \
                        patch.object(sys, 'path', list(sys.path)), \
                        patch.object(render, 'encoder_display', return_value=Display()), \
                        patch.object(omx.importlib, 'import_module', return_value=types.SimpleNamespace()), \
                        patch.object(omx.socket, 'socket', return_value=Client()), \
                        patch.object(omx, 'serve', side_effect=failure):
                    if failure:
                        with self.assertRaisesRegex(RuntimeError, '模拟断开'):
                            omx.main()
                    else:
                        omx.main()
                self.assertEqual(events, ['display-enter', 'socket-close', 'display-exit'])


if __name__ == '__main__':
    unittest.main()
