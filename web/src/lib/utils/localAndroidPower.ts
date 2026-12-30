import type { Device } from '../types/device';

type PowerState = Pick<Device, 'local_android_state' | 'auto_shutdown'>;

export function canStartLocalAndroid(device: PowerState): boolean {
  return (
    (device.local_android_state === 'created' || device.local_android_state === 'exited') &&
    device.auto_shutdown === false
  );
}

export function applyAutoShutdown(devices: Device[], uuid: string, enabled: boolean): Device[] {
  return devices.map((device) =>
    device.device_uuid === uuid ? { ...device, auto_shutdown: enabled } : device
  );
}
