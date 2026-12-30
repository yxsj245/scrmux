import asyncio
import fcntl
import json
import os
import socket
import threading
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from local_android import (
    AUTO_FILE,
    LocalAndroid,
    auto_shutdown,
    idle_seconds,
    read_auto,
    registry,
    stream_lock,
    write_auto,
)


class LocalAndroidTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.original = self.base / 'original.list'
        self.original.write_text('5601 First-Android12 # 原登记\n')
        self.runtime = self.base / 'merged.list'
        self.service = LocalAndroid(self.base, self.original, self.runtime, None)
        data = self.base / 'data'
        (self.base / 'storage.env').write_text(f'DATA_ROOT={data}\nGUARDED_RUNTIME=protected\n')
        self.name = 'Second-Android16'
        directory = self.base / self.name
        directory.mkdir()
        target = data / self.name
        target.mkdir(parents=True)
        (target / '.initialized').touch()
        data_dir = target / 'data'
        (directory / '.env').write_text(f'ANDROID_VERSION=16\nCOMPOSE_PROJECT_NAME={self.name.lower()}\n'
                                        f'ADB_PORT=5602\nDATA_DIR={data_dir}\n')
        self.info = f'/{self.name}|{self.name.lower()}|android|created|127.0.0.1:5602 |protected|{data_dir}|ro'
        self.add = dict(action='add', name=self.name, port=5602)

    def request(self, message, info):
        with patch('local_android.subprocess.check_output', side_effect=['unrelated\n' + self.name, info]) as call:
            result = self.service.request(message)
            self.assertEqual([args.args[0][1] for args in call.call_args_list], ['ps', 'inspect'])
            return result

    def internal(self, state='running', cid='cid-second', pid=4242):
        return self.info.replace('|created|', f'|{state}|') + f'|{cid}|{pid}'

    def register(self):
        return self.request(self.add, self.info)

    def test_add_stopped(self):
        rows = self.request({'action': 'list'}, self.info)['devices']
        self.assertEqual(rows, [dict(name=self.name, port=5602, state='created', registered=False,
                                     auto_shutdown=False)])
        self.assertFalse(self.service.extra.exists())
        for state in ('created', 'exited', 'running'):
            item = self.request(self.add, self.info.replace('created', state))['device']
            self.assertTrue(item['registered'])
        LocalAndroid(self.base, self.original, self.runtime, None)
        self.assertEqual(registry(self.runtime), {5601: 'First-Android12', 5602: self.name})
        self.assertEqual(registry(self.original), {5601: 'First-Android12'})

    def test_revalidate_selection(self):
        for wrong in ('127.0.0.1:5603', '0.0.0.0:5602', '127.0.0.1:5602 192.168.0.1:5602'):
            with self.assertRaisesRegex(ValueError, 'ADB'):
                self.request(self.add, self.info.replace('127.0.0.1:5602', wrong))
        for info in ('', self.info.replace('protected', 'other'), self.info.replace('|ro', '|'),
                     self.info.replace('created', 'paused'), self.info.replace('second-android16', 'wrong')):
            with self.assertRaises(ValueError):
                self.request(self.add, info)
        with self.assertRaises(ValueError):
            self.request(dict(self.add, port=5601), self.info)
        self.assertFalse(self.service.extra.exists())
        self.assertEqual(registry(self.runtime), registry(self.original))

    def test_conflict(self):
        self.service.extra.write_text(f'5601 {self.name}\n')
        with self.assertRaisesRegex(ValueError, '冲突'):
            self.service.read()

    def test_idle_seconds_default_and_validation(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('IDLE_SECONDS', None)
            self.assertEqual(idle_seconds(), 1800)
            os.environ['IDLE_SECONDS'] = '60'
            self.assertEqual(idle_seconds(), 60)
            for bad in ('0', '-5', 'abc'):
                os.environ['IDLE_SECONDS'] = bad
                with self.assertRaisesRegex(ValueError, 'IDLE_SECONDS'):
                    idle_seconds()

    def test_auto_shutdown_setting_persists(self):
        self.register()
        self.assertEqual(read_auto(self.base), {})
        result = self.request({'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': True}, self.info)
        self.assertEqual(result, {'ok': True, 'auto_shutdown': True})
        self.assertEqual(read_auto(self.base), {self.name: True})
        rows = self.request({'action': 'list'}, self.info)['devices']
        self.assertEqual(rows[0]['auto_shutdown'], True)
        LocalAndroid(self.base, self.original, self.runtime, None)
        rows = self.request({'action': 'list'}, self.info)['devices']
        self.assertEqual(rows[0]['auto_shutdown'], True)
        result = self.request({'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': False}, self.info)
        self.assertEqual(result, {'ok': True, 'auto_shutdown': False})
        self.assertEqual(read_auto(self.base), {})
        if os.name != 'nt':
            self.assertEqual((self.base / AUTO_FILE).stat().st_mode & 0o777, 0o600)
        for values in ('bad', '[]', '{"bad name": true}', '{"' + self.name + '": 1}'):
            (self.base / AUTO_FILE).write_text(values)
            with self.assertRaisesRegex(ValueError, '自动关机配置'):
                read_auto(self.base)
            with self.assertRaisesRegex(ValueError, '自动关机配置'):
                self.request({'action': 'list'}, self.info)
        (self.base / AUTO_FILE).write_text('{}')

    def test_auto_shutdown_rejects_invalid_selection(self):
        with self.assertRaisesRegex(ValueError, '未登记'):
            self.request({'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': True}, self.info)
        self.register()
        for message in ({'action': 'auto_shutdown', 'port': 5602},
                        {'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': 'yes'},
                        {'action': 'auto_shutdown', 'port': 5601, 'auto_shutdown': True}):
            with self.assertRaisesRegex(ValueError, '未登记|请求无效'):
                self.request(message, self.info)
        invalid = self.info.replace('127.0.0.1:5602', '0.0.0.0:5602')
        with self.assertRaisesRegex(ValueError, 'ADB'):
            self.request({'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': True}, invalid)
        result = self.request({'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': False}, invalid)
        self.assertFalse(result['auto_shutdown'])
        self.assertEqual(read_auto(self.base), {})

    def test_power_rejects_unregistered_and_busy_stream(self):
        with patch('local_android.subprocess.check_output', side_effect=['\n' + self.name, self.internal()]), \
                patch('local_android.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError, '未登记'):
                self.service.request({'action': 'power', 'port': 5602, 'power': 'stop'})
            run.assert_not_called()
        self.register()
        lock_path = self.base / self.name / '.stream.lock'
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch('local_android.subprocess.check_output', side_effect=['\n' + self.name, self.internal()]), \
                    patch('local_android.subprocess.run') as run:
                with self.assertRaisesRegex(ValueError, '正在串流'):
                    self.service.request({'action': 'power', 'port': 5602, 'power': 'stop'})
                run.assert_not_called()
        os.close(stream_lock(lock_path))

    def test_power_rejects_wrong_state_and_identity(self):
        self.register()
        with patch('local_android.subprocess.check_output', side_effect=['\n' + self.name, self.internal('exited')]), \
                patch('local_android.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError, '未运行'):
                self.service.request({'action': 'power', 'port': 5602, 'power': 'stop'})
            run.assert_not_called()
        with patch('local_android.subprocess.check_output',
                   side_effect=['\n' + self.name, self.internal('running', 'cid-stop'), 'other-id|running']), \
                patch('local_android.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError, '身份或状态'):
                self.service.request({'action': 'power', 'port': 5602, 'power': 'stop'})
            run.assert_not_called()
        with patch('local_android.subprocess.check_output',
                   side_effect=['\n' + self.name, self.internal('running', 'cid-stop'), 'cid-stop|running']), \
                patch('local_android.subprocess.run') as run:
            run.return_value.returncode = 1
            run.return_value.stderr = 'mock failure'
            with self.assertRaisesRegex(ValueError, '停止实例失败'):
                self.service.request({'action': 'power', 'port': 5602, 'power': 'stop'})
            command = run.call_args.args[0]
            self.assertEqual(command, ['docker', 'stop', '--time', '60', 'cid-stop'])
            self.assertEqual(run.call_args.kwargs['timeout'], 90)
        os.close(stream_lock(self.base / self.name / '.stream.lock'))

    def test_power_stop_uses_immutable_container_id(self):
        self.register()
        with patch('local_android.subprocess.check_output',
                   side_effect=['\n' + self.name, self.internal('running', 'cid-stop'), 'cid-stop|running']), \
                patch('local_android.subprocess.run') as run:
            run.return_value.returncode = 0
            result = self.service.request({'action': 'power', 'port': 5602, 'power': 'stop'})
        self.assertEqual(result, {'ok': True})
        self.assertEqual(run.call_args.args[0], ['docker', 'stop', '--time', '60', 'cid-stop'])
        self.assertEqual(run.call_args.kwargs['timeout'], 90)
        os.close(stream_lock(self.base / self.name / '.stream.lock'))

    def test_power_start_uses_protected_prepare_without_holding_locks(self):
        self.register()
        lock_path = self.base / self.name / '.stream.lock'
        with lock_path.open('a') as lock:
            os.utime(lock_path, (1000000, 1000000))
        socket_path = self.base / 'video.sock'
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(socket_path))
        server.listen(1)
        self.addCleanup(server.close)
        state = {}

        def serve():
            conn, _ = server.accept()
            with conn:
                with (self.base / '.manage.lock').open('a') as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        state['unlocked'] = True
                    except BlockingIOError:
                        state['unlocked'] = False
                line = conn.recv(64)
                state['line'] = line
                conn.sendall(b'ready\n' if state['unlocked'] else b'error\n')

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        with patch.dict(os.environ, {'ARK_VIDEO': str(socket_path)}), \
                patch('local_android.subprocess.check_output',
                      side_effect=['\n' + self.name, self.internal('exited', 'cid-start'), 'cid-start|running']) as call, \
                patch('local_android.subprocess.run') as run:
            result = self.service.request({'action': 'power', 'port': 5602, 'power': 'start'})
        thread.join(2)
        self.assertEqual(result, {'ok': True})
        self.assertEqual(state, {'unlocked': True, 'line': b'prepare 5602\n'})
        run.assert_not_called()
        self.assertEqual([args.args[0][1] for args in call.call_args_list], ['ps', 'inspect', 'inspect'])
        self.assertGreater(lock_path.stat().st_mtime, 1000000)
        os.close(stream_lock(lock_path))

    def test_power_start_reports_prepare_failure(self):
        self.register()
        socket_path = self.base / 'video.sock'
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(socket_path))
        server.listen(1)
        self.addCleanup(server.close)

        def serve():
            conn, _ = server.accept()
            with conn:
                conn.recv(64)
                conn.sendall(b'error\n')

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        with patch.dict(os.environ, {'ARK_VIDEO': str(socket_path)}), \
                patch('local_android.subprocess.check_output',
                      side_effect=['\n' + self.name, self.internal('exited', 'cid-start')]), \
                patch('local_android.subprocess.run'):
            with self.assertRaisesRegex(ValueError, '按需开机'):
                self.service.request({'action': 'power', 'port': 5602, 'power': 'start'})
        thread.join(2)

    def test_power_start_rejected_while_auto_shutdown_enabled(self):
        self.register()
        write_auto(self.base, {self.name: True})
        with patch('local_android.subprocess.check_output',
                   side_effect=['\n' + self.name, self.internal('exited', 'cid-start')]) as call, \
                patch('local_android.subprocess.run') as run:
            with self.assertRaisesRegex(ValueError, '已开启自动关机'):
                self.service.request({'action': 'power', 'port': 5602, 'power': 'start'})
            run.assert_not_called()
        self.assertEqual([args.args[0][1] for args in call.call_args_list], ['ps', 'inspect'])
        self.assertFalse((self.base / self.name / '.stream.lock').exists())

    def test_auto_shutdown_switch_available_while_streaming(self):
        self.register()
        lock_path = self.base / self.name / '.stream.lock'
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.request({'action': 'auto_shutdown', 'port': 5602, 'auto_shutdown': True}, self.info)
        self.assertEqual(result, {'ok': True, 'auto_shutdown': True})
        self.assertEqual(read_auto(self.base), {self.name: True})

    def test_config_switch_not_blocked_by_busy_power_action(self):
        self.register()

        class Writer:
            data = b''

            def write(self, data):
                self.data += data

            async def drain(self):
                pass

            def close(self):
                pass

        async def scenario():
            await self.service.busy.acquire()
            try:
                reader = asyncio.StreamReader()
                reader.feed_data(b'{"action":"auto_shutdown","port":5602,"auto_shutdown":true}\n')
                reader.feed_eof()
                writer = Writer()
                with patch('local_android.subprocess.check_output',
                           side_effect=['\n' + self.name, self.info]):
                    await self.service.handle(reader, writer)
                busy_reader = asyncio.StreamReader()
                busy_reader.feed_data(b'{"action":"list"}\n')
                busy_reader.feed_eof()
                busy_writer = Writer()
                await self.service.handle(busy_reader, busy_writer)
                return json.loads(writer.data), json.loads(busy_writer.data)
            finally:
                self.service.busy.release()

        config_reply, busy_reply = asyncio.run(scenario())
        self.assertEqual(config_reply, {'ok': True, 'auto_shutdown': True})
        self.assertIn('error', busy_reply)
        self.assertEqual(read_auto(self.base), {self.name: True})

    def test_auto_shutdown_respects_timer_and_active_collection(self):
        self.register()
        write_auto(self.base, {self.name: True})
        lock_path = self.base / self.name / '.stream.lock'
        now = 2_000_000_000
        with patch.dict(os.environ, {'ARK_LOCAL_DEVICES': str(self.runtime)}), \
                patch('local_android.container_state', return_value='running'), \
                patch('local_android.stop_container') as stop:
            lock_path.touch()
            os.utime(lock_path, (now - 1801, now - 1801))
            self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], {self.name: now - 1801}, 1800, now=now),
                             [self.name])
            stop.assert_called_once_with('cid-second')
            stop.reset_mock()
            os.utime(lock_path, (now - 10, now - 10))
            self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], {self.name: now - 10}, 1800, now=now), [])
            stop.assert_not_called()
            # 首次观察到运行实例（例如刚按需开机）不会因旧锁时间立即关机。
            fresh = {}
            os.utime(lock_path, (now - 5000, now - 5000))
            self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], fresh, 1800, now=now), [])
            self.assertEqual(fresh[self.name], now)
            stop.assert_not_called()
            # 锁被占用说明仍在采集或维护：绝不关机，并记录最后活动时间。
            seen = {}
            with lock_path.open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.utime(lock_path, (now - 1801, now - 1801))
                self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], seen, 1800, now=now), [])
                stop.assert_not_called()
            self.assertEqual(seen[self.name], now)
            # 刚退出采集后重新计时，不会因锁文件旧时间立即关机。
            self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], seen, 1800, now=now + 10), [])
            stop.assert_not_called()
            self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], seen, 1800, now=now + 1800),
                             [self.name])
            stop.assert_called_once_with('cid-second')
            stop.reset_mock()
            # 身份/状态变化或已关闭自动关机时不执行。
            with patch('local_android.container_state', return_value='exited'):
                os.utime(lock_path, (now - 5000, now - 5000))
                self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], {self.name: now - 5000},
                                              1800, now=now), [])
            write_auto(self.base, {})
            self.assertEqual(auto_shutdown(self.base, [(self.name, 'cid-second')], {self.name: now - 5000},
                                          1800, now=now), [])
            stop.assert_not_called()
