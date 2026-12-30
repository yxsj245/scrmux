import type { Device, LocalAndroidPowerAction, StreamingStatus } from '../types/device';
import { authedFetch, extractErrorMessage, readResponseBody } from './http';

export interface LocalAndroid {
  name: string;
  port: number;
  state: string;
  registered: boolean;
  reason?: string;
}

export interface LocalAndroidAdbSettings {
  enabled: boolean;
  ips: string[];
  port: number;
}

const localAndroidPath = '/api/device/local-android';

export async function listLocalAndroid(): Promise<LocalAndroid[]> {
  const res = await authedFetch(localAndroidPath, { cache: 'no-store' });
  const body = await readResponseBody(res);
  if (!res.ok || !Array.isArray(body.json?.devices)) {
    throw new Error(extractErrorMessage(body, `无法读取本机容器（HTTP ${res.status}），请检查服务后重试。`));
  }
  return body.json.devices;
}

export async function addLocalAndroid({ name, port }: LocalAndroid): Promise<string> {
  const res = await authedFetch(localAndroidPath, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name, port }),
  });
  const body = await readResponseBody(res);
  if (!res.ok || typeof body.json?.device_id !== 'string') {
    throw new Error(extractErrorMessage(body, `添加本机安卓失败（HTTP ${res.status}），请刷新后重试。`));
  }
  return body.json.device_id;
}

async function postLocalAndroidAction(
  uuid: string,
  action: 'power' | 'auto-shutdown',
  payload: Record<string, unknown>,
  fallback: string
): Promise<void> {
  const res = await authedFetch(`${localAndroidPath}/${encodeURIComponent(uuid)}/${action}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `${fallback}（HTTP ${res.status}），请重试。`));
  }
}

export async function setLocalAndroidPowerApi(
  uuid: string,
  action: LocalAndroidPowerAction
): Promise<void> {
  await postLocalAndroidAction(uuid, 'power', { action }, '切换设备电源失败');
}

export async function setLocalAndroidAutoShutdownApi(uuid: string, enabled: boolean): Promise<void> {
  await postLocalAndroidAction(uuid, 'auto-shutdown', { enabled }, '更新自动关机设置失败');
}

function parseLocalAndroidAdbSettings(
  json: Record<string, unknown> | null,
  status: number,
  failure: string
): LocalAndroidAdbSettings {
  if (
    !json ||
    typeof json.enabled !== 'boolean' ||
    !Array.isArray(json.ips) ||
    typeof json.port !== 'number'
  ) {
    throw new Error(`${failure}（HTTP ${status}）：响应格式不正确，请重试。`);
  }
  return {
    enabled: json.enabled,
    ips: json.ips.map(String),
    port: json.port,
  };
}

export async function fetchLocalAndroidAdbApi(uuid: string): Promise<LocalAndroidAdbSettings> {
  const res = await authedFetch(`${localAndroidPath}/${encodeURIComponent(uuid)}/adb`, {
    cache: 'no-store',
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `读取 ADB 设置失败（HTTP ${res.status}），请重试。`));
  }
  return parseLocalAndroidAdbSettings(body.json, res.status, '读取 ADB 设置失败');
}

export async function updateLocalAndroidAdbApi(
  uuid: string,
  settings: { enabled: boolean; ips: string[] }
): Promise<LocalAndroidAdbSettings> {
  const res = await authedFetch(`${localAndroidPath}/${encodeURIComponent(uuid)}/adb`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `保存 ADB 设置失败（HTTP ${res.status}），请重试。`));
  }
  return parseLocalAndroidAdbSettings(body.json, res.status, '保存 ADB 设置失败');
}

export async function fetchDeviceList(): Promise<Device[]> {
  const res = await authedFetch('/api/device/list');
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const data = await res.json();
  return Array.isArray(data.devices) ? data.devices : [];
}

export async function fetchStreamingStatus(uuid: string): Promise<StreamingStatus> {
  if (!uuid) return { streaming: false, config: {} };
  try {
    const res = await authedFetch(`/api/device/streaming/status?device_uuid=${encodeURIComponent(uuid)}`);
    if (!res.ok) return { streaming: false, config: {} };
    const data = await res.json();
    return {
      streaming: Boolean(data.device_streaming),
      config:
        data.device_stream_config && typeof data.device_stream_config === 'object'
          ? data.device_stream_config
          : {},
    };
  } catch {
    return { streaming: false, config: {} };
  }
}

export async function removeDeviceApi(uuid: string): Promise<void> {
  const res = await authedFetch('/api/device/remove', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ device_uuid: uuid }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.error || `HTTP ${res.status}`);
  }
}

export async function renameDeviceApi(uuid: string, displayName: string): Promise<void> {
  // 注：字段名请与 webservice/apiDevices.go 中 handleUpdateDeviceDisplayName 核对
  const res = await authedFetch('/api/device/updateDisplayName', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ device_uuid: uuid, device_display_name: displayName }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.error || `HTTP ${res.status}`);
  }
}

export function buildStreamUrl(
  device: Device,
  status?: StreamingStatus,
  mergedConfig: Record<string, unknown> = {}
): string {
  const isJoining = Boolean(status?.streaming);
  const remoteConfig = status?.config || {};

  const payload: Record<string, unknown> = {
    device_uuid: device.device_uuid || '',
    device_type: device.device_type || '',
    device_id: device.device_id || '',
    device_ip:
      device.device_type === 'gamestream'
        ? device.device_connection_ip || device.device_ip || device.device_ipv6 || ''
        : device.device_ip || '',
    device_port:
      device.device_port !== undefined && device.device_port !== null
        ? String(device.device_port)
        : '',
    ...(device.ark_adaptive ? {
      protocol_transport: mergedConfig.protocol_transport === 'webrtc' ? 'webrtc' : 'websocket',
      video_codec: 'h264', audio_codec: 'opus',
      video: true, audio: true, control: true,
      video_bit_rate: mergedConfig.video_bit_rate ?? 8,
    } : mergedConfig),
  };

  if (isJoining) {
    payload.join = 'true';
    if (remoteConfig.video_codec) payload.video_codec = remoteConfig.video_codec;
    if (remoteConfig.audio_codec) payload.audio_codec = remoteConfig.audio_codec;
  }

  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(payload)) {
    if (v !== undefined && v !== null && v !== '') {
      params.set(k, String(v));
    }
  }

  return `/screen/${encodeURIComponent(device.device_uuid)}?${params.toString()}`;
}
