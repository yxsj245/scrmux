import asyncio
import socket
import unittest
from unittest.mock import Mock, patch

import supervisor


class VideoAdmissionTest(unittest.IsolatedAsyncioTestCase):
    async def connect(self, mosaic):
        # 每个监听器只交付一次连接，第二次 accept 即结束测试循环。
        listener = Mock()
        with socket.socket() as client:
            listener.accept.side_effect = [(client, None), StopAsyncIteration]
            with self.assertRaises(StopAsyncIteration):
                await supervisor.accept_loop(listener, mosaic)
            self.assertEqual(client.fileno(), -1)

    async def asyncSetUp(self):
        async def accept(listener):
            return listener.accept()

        self.enterContext(patch.object(asyncio.get_running_loop(), 'sock_accept', accept))
        self.enterContext(patch.object(supervisor, 'video_procs', {object()}))
        self.enterContext(patch.object(supervisor, 'video_start', asyncio.Lock()))

    async def test_video_and_mosaic_share_last_slot(self):
        exited = asyncio.Event()

        async def launch(*args, **kwargs):
            await asyncio.sleep(0)  # 模拟创建进程期间另一个入口获得执行机会。
            return Mock(wait=exited.wait)

        with patch.object(asyncio, 'create_subprocess_exec', side_effect=launch) as start:
            with self.assertLogs('scrmux-ark', level='WARNING'):
                await asyncio.gather(self.connect(False), self.connect(True))
            self.assertEqual(start.await_count, 1)
            self.assertEqual(len(supervisor.video_procs), 2)
            exited.set()
            await asyncio.sleep(0)
            self.assertEqual(len(supervisor.video_procs), 1)

    async def test_launch_failure_releases_lock(self):
        with patch.object(asyncio, 'create_subprocess_exec', side_effect=OSError('模拟启动失败')):
            with self.assertRaisesRegex(OSError, '模拟启动失败'):
                await self.connect(True)
        self.assertFalse(supervisor.video_start.locked())
        self.assertEqual(len(supervisor.video_procs), 1)
