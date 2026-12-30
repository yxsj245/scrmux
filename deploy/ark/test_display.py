import importlib.util
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location('mpp', Path(__file__).with_name('redroid-mpp.py'))
mpp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mpp)


class DisplayTest(unittest.TestCase):
    def test_idle_refresh(self):
        stop, frame = threading.Event(), Mock()
        with patch.object(mpp.subprocess, 'Popen') as start, patch.object(mpp.select, 'select') as select:
            proc = start.return_value.__enter__.return_value
            select.return_value = ([proc.stdout], [], [])
            proc.stdout.read.return_value = b'1'
            # 连续出帧不重绘；两次空闲各补一次，复用同一连接。
            def waits():
                yield from (True, True, False, True, False)
                stop.set()
                yield False
            frame.wait.side_effect = waits()
            mpp.refresh_idle('test', stop, frame)
            start.assert_called_once()
            self.assertEqual(frame.clear.call_count, 3)
            self.assertEqual(proc.stdin.write.call_count, 2)
            self.assertEqual(proc.stdout.read.call_count, 2)
            proc.stdin.close.assert_called_once()
            proc.wait.assert_called_once()

    def test_idle_refresh_timeout(self):
        frame = Mock()
        frame.wait.return_value = False
        with patch.object(mpp.subprocess, 'Popen') as start, patch.object(mpp.select, 'select', return_value=([], [], [])), \
                patch('builtins.print') as warning:
            proc = start.return_value.__enter__.return_value
            proc.wait.side_effect = mpp.subprocess.TimeoutExpired('docker', 1)
            mpp.refresh_idle('test', threading.Event(), frame)
            proc.stdin.write.assert_called_once()
            proc.kill.assert_called_once()
            self.assertIn('等待重绘确认超时', warning.call_args.args[0])

    def test_bounds(self):
        for size in [(2160, 3840), (3840, 2160), (1080, 2320), (200, 200)]:
            self.assertEqual(mpp.checked_size(*size), size)
        for size in [(2160, 3842), (2162, 2162), (199, 400), (201, 400)]:
            with self.assertRaises(ValueError):
                mpp.checked_size(*size)
        self.assertEqual(mpp.physical((2320, 1080), 3), (1080, 2320))

    def test_gpu(self):
        mpp.verify_gpu(b'GLES: Mesa, Mali-G610 MC4 (Panfrost)')
        for name in [b'GLES: SwiftShader', b'GLES: llvmpipe', b'']:
            with self.assertRaises(RuntimeError):
                mpp.verify_gpu(name)

    def test_board_layouts(self):
        self.assertEqual(mpp.aligned_rows(2160), 2160)
        self.assertLessEqual(mpp.aligned_rows(1080) * 9600, 10452992)
        self.assertGreater(mpp.aligned_rows(1250) * 10240, 12906496)
        self.assertGreater(mpp.aligned_rows(900) * 5760, 5230592)

    def test_mode_socket(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as server:
            path = tmp + '/mode'
            server.bind(path)
            server.listen()
            packets = []

            def reply():
                for result in (b'1', b'0'):
                    with server.accept()[0] as client:
                        packets.append(client.recv(8, socket.MSG_WAITALL))
                        client.sendall(result)

            thread = threading.Thread(target=reply, daemon=True)
            thread.start()
            mpp.set_mode(path, (1080, 2320))
            with self.assertRaises(RuntimeError):
                mpp.set_mode(path, (1080, 2400))
            thread.join(2)
            self.assertEqual(packets, [struct.pack('<II', 1080, h) for h in (2320, 2400)])

    def test_wait_for_display(self):
        dump = (b'GLES: Mesa, Mali-G610 MC4\nactiveMode={id=0, width=1080, height=2320}\n'
                b'framebufferSpace=ProjectionSpace(bounds = Rect(0, 0, 1080, 2320),')
        ready = (1, 2320, 1080, 2320, 1080, (1080, 2320))
        with patch.object(mpp.subprocess, 'check_output', return_value=dump), \
                patch.object(mpp, 'display_geometry', side_effect=[(1, 2400, 1080, 2400, 1080, (1080, 2400)), ready]):
            self.assertEqual(mpp.wait_mode('test', (1080, 2320)), ready)

    def test_android16_display(self):
        dump = (b'GLES: Mesa, Mali-G610 MC4 (Panfrost)\nactiveMode={id=1, resolution=1080x2320, vsyncRate=60.00 Hz}\n'
                b'framebufferSpace=ProjectionSpace{bounds=Rect(0, 0, 1080, 2320), content=Rect(0, 0, 1080, 2320)}')
        ready = (0, 1080, 2320, 1080, 2320, (1080, 2320))
        with patch.object(mpp.subprocess, 'check_output', return_value=dump), patch.object(mpp, 'display_geometry', return_value=ready):
            self.assertEqual(mpp.wait_mode('test', (1080, 2320)), ready)

    def test_game_rotation_and_safe_transpose(self):
        native = (1600, 2560)
        start = (0, *native, *native, native)
        size = (1154, 2510)
        game = (1, *size[::-1], *size[::-1], size)
        with patch.object(mpp, 'set_mode') as change, patch.object(mpp.signal, 'signal'), \
                patch.object(mpp, 'wait_mode', side_effect=[game, start]):
            seen = []
            mpp.run_modes('test', '/mode', native, start, size, seen.append)
            self.assertEqual(seen, [game])
            self.assertEqual([c.args[1] for c in change.call_args_list], [size, native])
        with patch.object(mpp, 'set_mode') as change, patch.object(mpp.signal, 'signal'), \
                patch.object(mpp, 'wait_mode', side_effect=[(0, *size[::-1], *size[::-1], size[::-1]), game, start]):
            def capture(geo):
                if geo[5] != size:
                    raise mpp.InsufficientRows('模拟行数不足')
            mpp.run_modes('test', '/mode', native, start, size[::-1], capture)
            self.assertEqual([c.args[1] for c in change.call_args_list], [size[::-1], size, native])

    def test_resize_and_restore(self):
        native = (1600, 2560)

        def geometry(_, size):
            return (1, *size[::-1], *size[::-1], size)

        for fail in (False, True):
            with patch.object(mpp, 'set_mode') as change, patch.object(mpp, 'wait_mode', geometry), \
                    patch.object(mpp, 'display_geometry', return_value=geometry(None, (1080, 2400))), \
                    patch.object(mpp.signal, 'signal'):
                def capture(geo):
                    if geo[1:3] == (2400, 1080):
                        return 2320, 1080
                    self.assertEqual(geo[1:3], (2320, 1080))
                    if fail:
                        raise RuntimeError('模拟硬编失败')

                args = ('test', '/mode', native, geometry(None, native), (2400, 1080), capture)
                if fail:
                    with self.assertRaisesRegex(RuntimeError, '模拟硬编失败'):
                        mpp.run_modes(*args)
                else:
                    mpp.run_modes(*args)
                self.assertEqual([c.args[1] for c in change.call_args_list], [(1080, 2400), (1080, 2320), native])
