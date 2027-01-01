import importlib.util
from contextlib import contextmanager
import os
from pathlib import Path
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, call, patch

import render


spec = importlib.util.spec_from_file_location('mpp', Path(__file__).with_name('redroid-mpp.py'))
mpp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mpp)


class DisplayTest(unittest.TestCase):
    def test_preview_selection(self):
        self.assertEqual(render.ports_from(b'{"ports":[5557,5556]}'), [5557, 5556])
        for raw in [b'{}', b'[]', b'{"ports":[1]}', b'{"ports":[1,true]}', b'{"ports":[1,1]}',
                    b'{"ports":[1,65536]}', b'{"ports":[1,2],"path":"/tmp"}']:
            with self.assertRaises(ValueError):
                render.ports_from(raw)
        self.assertEqual(render.tile(3, 2, 648, 1152), (297, 480, 270, 480))
        self.assertEqual(render.tile(0, 2, 1152, 648), (0, 159, 288, 162))

    def test_modes_and_buffers(self):
        props = b'[ro.boot.redroid_width]: [1080]\n[ro.boot.redroid_height]: [1920]\n[ro.boot.redroid_fps]: [60]\n'
        with patch.object(mpp.subprocess, 'check_output', return_value=props):
            boot = mpp.boot_mode('test')
        self.assertEqual(mpp.low_mode(boot), ((540, 960), 5))
        self.assertEqual(mpp.low_mode(boot, True), ((648, 1152), 10))
        self.assertEqual(mpp.low_mode(((640, 360), 3)), ((640, 360), 3))
        fields = (12, 1, 12, 0, 0, 0, 648, 1152, 1, 0, 2688, 0, 0, 0, 0, 0, 0)
        self.assertEqual(mpp.frame_layout(fields, 2688 * 1152), (648, 1152, 2688))
        with self.assertRaises(RuntimeError):
            mpp.frame_layout(fields, 2688 * 1152 - 1)
        with tempfile.TemporaryDirectory() as tmp:
            lock = mpp.stream_lock(Path(tmp) / 'lock')
            try:
                with self.assertRaises(BlockingIOError):
                    mpp.stream_lock(Path(tmp) / 'lock')
            finally:
                os.close(lock)

    def test_rate_protocol(self):
        with patch.object(mpp.socket, 'socket') as create:
            client = create.return_value.__enter__.return_value
            client.recv.return_value = b'2'
            mpp.set_mode('test', (540, 960), 5)
            client.sendall.assert_called_once_with(struct.pack('<III', 0x80000000 | 540, 960, 5))
            mpp.set_mode('test', (540, 960), 5, retry=True)
            client.sendall.assert_called_with(struct.pack('<III', 0xc0000000 | 540, 960, 5))
            client.recv.return_value = b'1'
            with self.assertRaises(RuntimeError):
                mpp.set_mode('test', (540, 960), 5)
            with self.assertRaises(ValueError):
                mpp.set_mode('test', (540, 960), 0)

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
        with patch.object(mpp.subprocess, 'check_output', side_effect=[dump + b'\nmIdealPeriod=200.00',
                                                                      dump + b'\nmIdealPeriod=16.67']) as query:
            with patch.object(mpp.time, 'monotonic', side_effect=[0, 0, 1.2, 1.3]), patch.object(mpp, 'set_mode') as retry:
                mpp.wait_mode('test', (1080, 2320), 60, idle=True, mode_socket='mode')
                retry.assert_called_once_with('mode', (1080, 2320), 60, retry=True)
            self.assertEqual(query.call_count, 2)
        with patch.object(mpp.subprocess, 'check_output', return_value=dump), patch.object(mpp, 'display_geometry', return_value=ready):
            self.assertEqual(mpp.wait_mode('test', (1080, 2320), 60), ready)

    def test_game_rotation_and_safe_transpose(self):
        native = (1600, 2560)
        start = (0, *native, *native, native)
        size = (1154, 2510)
        game = (1, *size[::-1], *size[::-1], size)
        with patch.object(mpp, 'set_mode') as change, patch.object(mpp.signal, 'signal'), \
                patch.object(mpp, 'wait_mode', side_effect=[game, start]):
            seen = []
            mpp.run_modes('test', '/mode', native, start, size, seen.append, 60)
            self.assertEqual(seen, [game])
            self.assertEqual([c.args[1:] for c in change.call_args_list], [(size, 60), ((600, 960), 5)])
        with patch.object(mpp, 'set_mode') as change, patch.object(mpp.signal, 'signal'), \
                patch.object(mpp, 'wait_mode', side_effect=[(0, *size[::-1], *size[::-1], size[::-1]), game, start]):
            def capture(geo):
                if geo[5] != size:
                    raise mpp.InsufficientRows('模拟行数不足')
            mpp.run_modes('test', '/mode', native, start, size[::-1], capture, 60)
            self.assertEqual([c.args[1] for c in change.call_args_list], [size[::-1], size, (600, 960)])

    def test_resize_and_restore(self):
        native = (1600, 2560)

        def geometry(_, size, fps=60, mode_socket=None):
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

                args = ('test', '/mode', native, geometry(None, native), (2400, 1080), capture, 60)
                if fail:
                    with self.assertRaisesRegex(RuntimeError, '模拟硬编失败'):
                        mpp.run_modes(*args)
                else:
                    mpp.run_modes(*args)
                self.assertEqual([c.args[1:] for c in change.call_args_list],
                                 [((1080, 2400), 60), ((1080, 2320), 60), ((600, 960), 5)])


class EncoderDisplayTest(unittest.TestCase):
    """ADB 硬编采集：只恢复启动刷新率，并复用实例采集锁挡住受管采集和自动关机。"""

    first = 'First-Android12'
    second = 'Second-Android16'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.ipc = {self.first: self.base / 'proc' / '2301' / 'root' / 'ipc',
                    self.second: self.base / 'proc' / '2302' / 'root' / 'ipc'}
        for ipc in self.ipc.values():
            ipc.mkdir(parents=True)
            (ipc / 'hwc-mode.sock').touch()
        self.lock = {name: self.base / name / '.stream.lock' for name in self.ipc}
        for path in self.lock.values():
            path.parent.mkdir(parents=True)
            path.touch()
        devices = {5601: (self.first, 'cid-first', self.ipc[self.first]),
                   5602: (self.second, 'cid-second', self.ipc[self.second])}

        @contextmanager
        def instances(base):
            self.assertEqual(base, self.base)  # 必须复用监督进程的受管清单核对。
            yield devices

        self.namespaces = {'/proc/4242/ns/pid': (0, 7), '/proc/6000/ns/pid': (0, 9)}
        for name, ipc in self.ipc.items():
            self.namespaces[str(ipc.parents[1] / 'ns' / 'pid')] = (0, 7 if name == self.first else 9)

        def namespace(path):
            # 实际实现读 /proc/<pid>/ns/pid，由内核决定进程属于哪个容器。
            if str(path) not in self.namespaces:
                raise FileNotFoundError(str(path))
            return self.namespaces[str(path)]

        self.enterContext(patch.object(render, 'instances', instances))
        self.enterContext(patch.object(render, 'mpp', mpp, create=True))
        self.enterContext(patch.object(render, 'pid_namespace', namespace))
        self.enterContext(patch.object(render, 'check_display', return_value=((1080, 1920), 60)))
        self.geometry = self.enterContext(patch.object(
            mpp, 'display_geometry', return_value=(1, 960, 540, 960, 540, (1080, 1920))))
        self.set_mode = self.enterContext(patch.object(mpp, 'set_mode'))
        self.wait_mode = self.enterContext(patch.object(mpp, 'wait_mode'))

    def mode_socket(self, name):
        return str(self.ipc[name] / 'hwc-mode.sock')

    def test_restores_startup_rate_at_current_size(self):
        with patch('builtins.print') as log:
            with render.encoder_display(self.base, 4242) as cid:
                self.assertEqual(cid, 'cid-first')
                # 采集期间独占实例采集锁：受管串流、拼屏、自动关机和电源操作都不能并行。
                with self.assertRaises(BlockingIOError):
                    mpp.stream_lock(self.lock[self.first])
                os.utime(self.lock[self.first], (1_000_000, 1_000_000))
            # 退出只更新锁时间并释放锁，降档交给空闲巡检。
            self.assertGreater(self.lock[self.first].stat().st_mtime, 1_000_000)
        self.assertEqual(log.call_args_list, [
            call(f'{self.first} ADB 硬编采集：保持当前物理尺寸 1080×1920，恢复启动刷新率 60 Hz', file=sys.stderr),
            call(f'{self.first} ADB 硬编采集结束，由空闲巡检降档', file=sys.stderr),
        ])
        self.assertEqual(self.geometry.call_args_list, [call('cid-first', wake=True)])
        self.assertEqual(self.set_mode.call_args_list, [call(self.mode_socket(self.first), (1080, 1920), 60)])
        self.assertEqual(self.wait_mode.call_args_list, [
            call('cid-first', (1080, 1920), 60, mode_socket=self.mode_socket(self.first))])
        os.close(mpp.stream_lock(self.lock[self.first]))

    def test_rejects_unverified_peer(self):
        before = self.lock[self.first].stat().st_mtime_ns
        for pid, message in ((0, '标识无效'), (-3, '标识无效'), (True, '标识无效'), ('4242', '标识无效'),
                             (9999, '已退出或不可见')):
            with self.assertRaisesRegex(ValueError, message):
                with render.encoder_display(self.base, pid):
                    self.fail('未核对的采集进程不能进入')
        self.namespaces['/proc/6000/ns/pid'] = (0, 5)  # 宿主进程或其它容器的进程。
        with self.assertRaisesRegex(ValueError, '不属于唯一受管安卓实例'):
            with render.encoder_display(self.base, 6000):
                self.fail('其它名称空间的进程不能驱动受管实例')
        self.namespaces[str(self.ipc[self.second].parents[1] / 'ns' / 'pid')] = (0, 7)
        with self.assertRaisesRegex(ValueError, '不属于唯一受管安卓实例'):
            with render.encoder_display(self.base, 4242):
                self.fail('归属不唯一时不能进入')
        self.set_mode.assert_not_called()
        self.wait_mode.assert_not_called()
        # 同一凭据只能驱动它所属的实例。
        self.namespaces[str(self.ipc[self.second].parents[1] / 'ns' / 'pid')] = (0, 9)
        self.namespaces['/proc/6000/ns/pid'] = (0, 9)
        with patch('builtins.print'):
            with render.encoder_display(self.base, 6000) as cid:
                self.assertEqual(cid, 'cid-second')
        self.assertEqual(self.set_mode.call_args_list, [call(self.mode_socket(self.second), (1080, 1920), 60)])
        self.assertEqual(self.lock[self.first].stat().st_mtime_ns, before)
        os.close(mpp.stream_lock(self.lock[self.second]))

    def test_reports_busy_capture(self):
        with patch.object(mpp, 'stream_lock', side_effect=BlockingIOError):
            with self.assertRaisesRegex(RuntimeError, '正在串流或切换显示'):
                with render.encoder_display(self.base, 4242):
                    self.fail('已有采集时不能进入')
        self.geometry.assert_not_called()
        self.set_mode.assert_not_called()
        self.wait_mode.assert_not_called()

    def test_releases_lock_when_display_not_ready(self):
        self.wait_mode.side_effect = RuntimeError('物理屏、刷新率、合成缓冲与触控视口未同步，请检查显示覆盖后重试')
        with patch('builtins.print'), self.assertRaisesRegex(RuntimeError, '未同步'):
            with render.encoder_display(self.base, 4242):
                self.fail('刷新率未确认时不能进入编码')
        self.assertEqual(self.set_mode.call_args_list, [call(self.mode_socket(self.first), (1080, 1920), 60)])
        os.close(mpp.stream_lock(self.lock[self.first]))

    def test_releases_lock_when_body_fails(self):
        class Broken(Exception):
            pass

        with patch('builtins.print'), self.assertRaises(Broken):
            with render.encoder_display(self.base, 4242):
                os.utime(self.lock[self.first], (1_000_000, 1_000_000))
                raise Broken()
        self.assertGreater(self.lock[self.first].stat().st_mtime, 1_000_000)
        os.close(mpp.stream_lock(self.lock[self.first]))

    def test_capture_lock_blocks_idle_shutdown(self):
        from local_android import AUTO_FILE, auto_shutdown

        (self.base / AUTO_FILE).write_text('{"First-Android12": true}')
        devices = self.base / 'devices.list'
        devices.write_text(f'5601 {self.first}\n5602 {self.second}\n')
        now = 2_000_000_000
        os.utime(self.lock[self.first], (now - 5000, now - 5000))
        seen = {}
        with patch.dict(os.environ, {'ARK_LOCAL_DEVICES': str(devices)}), \
                patch('local_android.container_state', return_value='running'), \
                patch('local_android.stop_container') as stop, patch('builtins.print'):
            with render.encoder_display(self.base, 4242):
                self.assertEqual(auto_shutdown(self.base, [(self.first, 'cid-first')], seen, 1800, now=now), [])
                stop.assert_not_called()
            self.assertEqual(seen[self.first], now)
        os.close(mpp.stream_lock(self.lock[self.first]))

    def test_idle_degrades_after_capture(self):
        devices = self.base / 'devices.list'
        devices.write_text(f'5601 {self.first}\n5602 {self.second}\n')
        for path in self.lock.values():
            os.utime(path, (1_000_000, 1_000_000))
        captured = []

        def sleep(_):
            if captured:
                raise StopIteration
            captured.append(True)
            with patch('builtins.print'):
                with render.encoder_display(self.base, 4242):
                    pass

        with patch.dict(os.environ, {'ARK_LOCAL_DEVICES': str(devices)}), \
                patch('builtins.print'), patch.object(time, 'sleep', sleep):
            with self.assertRaises(StopIteration):
                render.idle(self.base)
        first = self.mode_socket(self.first)
        self.assertEqual(self.set_mode.call_args_list, [
            call(first, (540, 960), 5), call(self.mode_socket(self.second), (540, 960), 5),
            call(first, (1080, 1920), 60), call(first, (540, 960), 5)])
        self.assertEqual(self.wait_mode.call_args_list, [
            call('cid-first', (540, 960), 5, idle=True, mode_socket=first),
            call('cid-second', (540, 960), 5, idle=True, mode_socket=self.mode_socket(self.second)),
            call('cid-first', (1080, 1920), 60, mode_socket=first),
            call('cid-first', (540, 960), 5, idle=True, mode_socket=first)])
        self.assertGreater(self.lock[self.first].stat().st_mtime, 1_000_000)
