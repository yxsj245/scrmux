import { authedFetch, extractErrorMessage, readResponseBody } from './http';

export interface PasskeyItem {
  id: string;
  name: string;
  rp_id: string;
  created_at: string;
}

export interface AccountInfo {
  username: string;
  password_enabled: boolean;
  passkeys: PasskeyItem[];
}

export interface ManagedUser {
  id: number;
  username: string;
  device_uuids: string[];
}

function parseManagedUser(value: unknown): ManagedUser | null {
  if (!value || typeof value !== 'object') return null;
  const user = value as Record<string, unknown>;
  if (typeof user.id !== 'number' || typeof user.username !== 'string') return null;
  return {
    id: user.id,
    username: user.username,
    device_uuids: Array.isArray(user.device_uuids) ? user.device_uuids.map(String) : [],
  };
}

export async function fetchAccountApi(): Promise<AccountInfo> {
  const res = await authedFetch('/api/account');
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `Fetch account failed (HTTP ${res.status})`));
  }
  const json = body.json || {};
  return {
    username: String(json.username || ''),
    password_enabled: Boolean(json.password_enabled),
    passkeys: Array.isArray(json.passkeys) ? (json.passkeys as PasskeyItem[]) : [],
  };
}

export async function updatePasswordApi(currentPassword: string, newPassword: string): Promise<void> {
  const res = await authedFetch('/api/account/password', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      current_password: currentPassword,
      password: newPassword,
    }),
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `Update password failed (HTTP ${res.status})`));
  }
}

export async function setPasswordEnabledApi(enabled: boolean): Promise<void> {
  const res = await authedFetch('/api/account/password-enabled', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `Update password login status failed (HTTP ${res.status})`));
  }
}

export async function deletePasskeyApi(id: string): Promise<void> {
  const res = await authedFetch('/api/account/passkey/delete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `Delete Passkey failed (HTTP ${res.status})`));
  }
}

export async function fetchUsersApi(): Promise<ManagedUser[]> {
  const res = await authedFetch('/api/users', { cache: 'no-store' });
  const body = await readResponseBody(res);
  if (!res.ok || !Array.isArray(body.json?.users)) {
    throw new Error(extractErrorMessage(body, `读取用户列表失败（HTTP ${res.status}），请重试。`));
  }
  const users: ManagedUser[] = [];
  for (const item of body.json.users) {
    const user = parseManagedUser(item);
    if (!user) {
      throw new Error(`读取用户列表失败（HTTP ${res.status}）：响应格式不正确，请重试。`);
    }
    users.push(user);
  }
  return users;
}

export async function createUserApi(username: string, password: string): Promise<ManagedUser> {
  const res = await authedFetch('/api/users', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  });
  const body = await readResponseBody(res);
  const user = res.ok ? parseManagedUser(body.json) : null;
  if (!user) {
    throw new Error(extractErrorMessage(body, `创建用户失败（HTTP ${res.status}），请重试。`));
  }
  return user;
}

export async function updateUserDevicesApi(id: number, deviceUuids: string[]): Promise<void> {
  const res = await authedFetch(`/api/users/${encodeURIComponent(id)}/devices`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ device_uuids: deviceUuids }),
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `保存设备分配失败（HTTP ${res.status}），请重试。`));
  }
}

export async function deleteUserApi(id: number): Promise<void> {
  const res = await authedFetch(`/api/users/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
  const body = await readResponseBody(res);
  if (!res.ok) {
    throw new Error(extractErrorMessage(body, `删除用户失败（HTTP ${res.status}），请重试。`));
  }
}
