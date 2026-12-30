import test from 'node:test';
import assert from 'node:assert/strict';
import { canStartLocalAndroid, applyAutoShutdown } from '../src/lib/utils/localAndroidPower.ts';
import type { Device } from '../src/lib/types/device.ts';

function device(overrides: Partial<Device> = {}): Device {
  return {
    device_uuid: 'device-1',
    device_type: 'android',
    ark_adaptive: true,
    ...overrides,
  };
}

test('开机按钮只在 created/exited 且 auto_shutdown 明确为 false 时显示', () => {
  for (const local_android_state of ['created', 'exited'] as const) {
    assert.equal(canStartLocalAndroid({ local_android_state, auto_shutdown: false }), true);
    assert.equal(canStartLocalAndroid({ local_android_state, auto_shutdown: true }), false);
    assert.equal(canStartLocalAndroid({ local_android_state }), false);
  }
  assert.equal(canStartLocalAndroid({ local_android_state: 'running', auto_shutdown: false }), false);
  assert.equal(canStartLocalAndroid({}), false);
});

test('自动关机开关保存后立即更新设备状态，开机按钮随之刷新', () => {
  const devices = [
    device({ device_uuid: 'a', local_android_state: 'exited', auto_shutdown: true }),
    device({ device_uuid: 'b', local_android_state: 'created', auto_shutdown: false }),
  ];

  assert.equal(canStartLocalAndroid(devices[0]), false);
  const afterDisabling = applyAutoShutdown(devices, 'a', false);
  assert.equal(canStartLocalAndroid(afterDisabling[0]), true);
  assert.equal(canStartLocalAndroid(afterDisabling[1]), true);
  assert.equal(devices[0].auto_shutdown, true, '未就地修改原设备数据');

  const afterEnabling = applyAutoShutdown(afterDisabling, 'b', true);
  assert.equal(canStartLocalAndroid(afterEnabling[0]), true);
  assert.equal(canStartLocalAndroid(afterEnabling[1]), false);
  assert.equal(canStartLocalAndroid(afterEnabling[0]), true);
});
