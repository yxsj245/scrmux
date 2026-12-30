<script lang="ts">
  import Modal from '../../lib/components/Modal.svelte';
  import {
    createUserApi,
    deletePasskeyApi,
    deleteUserApi,
    fetchAccountApi,
    fetchUsersApi,
    setPasswordEnabledApi,
    updatePasswordApi,
    updateUserDevicesApi,
    type AccountInfo,
    type ManagedUser,
    type PasskeyItem,
  } from '../../lib/api/account';
  import { fetchDeviceList } from '../../lib/api/devices';
  import type { Device } from '../../lib/types/device';
  import { checkPasskeySupport, registerPasskey } from '../../lib/auth/passkeys';
  import { app } from '../../lib/stores/app.svelte';
  import { toast } from '../../lib/stores/toast.svelte';

  import { i18n } from '../../lib/stores/i18n.svelte';

  const encoder = new TextEncoder();
  const passkeySupport = checkPasskeySupport();
  const currentHost = window.location.hostname.toLowerCase();

  let loading = $state(true);
  let loadError = $state('');
  let account = $state<AccountInfo | null>(null);

  // 修改密码表单
  let currentPassword = $state('');
  let newPassword = $state('');
  let confirmPassword = $state('');
  let passwordSaving = $state(false);

  // 密码登录开关
  let toggleBusy = $state(false);

  // 注册 Passkey 弹窗
  let addKeyOpen = $state(false);
  let newKeyName = $state('');
  let registeringKey = $state(false);
  let keyNameInput = $state<HTMLInputElement>();

  // 删除 Passkey 确认弹窗
  let deleteTarget = $state<PasskeyItem | null>(null);
  let deletingKey = $state(false);

  // 普通用户管理
  let users = $state<ManagedUser[]>([]);
  let usersLoading = $state(false);
  let usersError = $state('');
  let createUsername = $state('');
  let createPassword = $state('');
  let creatingUser = $state(false);
  let createError = $state('');
  let devices = $state<Device[]>([]);
  let devicesLoading = $state(false);
  let devicesError = $state('');
  let assignTarget = $state<ManagedUser | null>(null);
  let assignSelected = $state<string[]>([]);
  let assignSaving = $state(false);
  let assignError = $state('');
  let deleteUserTarget = $state<ManagedUser | null>(null);
  let deletingUser = $state(false);
  let deleteUserError = $state('');

  const hasPasskeyForCurrentHost = $derived(
    Boolean(account?.passkeys.some((k) => k.rp_id.toLowerCase() === currentHost))
  );

  const canDisablePassword = $derived(passkeySupport.supported && hasPasskeyForCurrentHost);

  function message(err: unknown): string {
    return err instanceof Error ? err.message : i18n.t('common.network_error');
  }

  async function loadAccount() {
    if (!app.canManageAccount) {
      loading = false;
      return;
    }
    loading = true;
    loadError = '';
    try {
      account = await fetchAccountApi();
    } catch (err) {
      loadError = err instanceof Error ? err.message : i18n.t('account.load_failed');
    } finally {
      loading = false;
    }
  }

  $effect(() => {
    loadAccount();
    if (app.canManageUsers) {
      void loadUsers();
      void loadDevices();
    }
  });

  $effect(() => {
    if (addKeyOpen && keyNameInput) {
      keyNameInput.focus();
    }
  });

  async function handleChangePassword(e: SubmitEvent) {
    e.preventDefault();
    const byteLen = encoder.encode(newPassword).length;
    if (!currentPassword) {
      toast.show(i18n.t('account.password_current_required'), 'error');
      return;
    }
    if (byteLen < 8 || byteLen > 72) {
      toast.show(i18n.t('account.password_new_length_error'), 'error');
      return;
    }
    if (newPassword !== confirmPassword) {
      toast.show(i18n.t('auth.password_mismatch'), 'error');
      return;
    }

    passwordSaving = true;
    try {
      await updatePasswordApi(currentPassword, newPassword);
      currentPassword = '';
      newPassword = '';
      confirmPassword = '';
      toast.show(i18n.t('account.password_updated'), 'success');
    } catch (err) {
      toast.show(err instanceof Error ? err.message : '修改密码失败', 'error');
    } finally {
      passwordSaving = false;
    }
  }

  async function handleTogglePasswordLogin(nextEnabled: boolean) {
    if (!account || toggleBusy) return;
    if (!nextEnabled && !canDisablePassword) {
      toast.show(i18n.t('account.passkey_register_first'), 'error');
      return;
    }

    toggleBusy = true;
    try {
      await setPasswordEnabledApi(nextEnabled);
      account = { ...account, password_enabled: nextEnabled };
      toast.show(nextEnabled ? i18n.t('account.password_login_enabled') : i18n.t('account.password_login_disabled'), 'success');
    } catch (err) {
      toast.show(err instanceof Error ? err.message : 'Failed', 'error');
    } finally {
      toggleBusy = false;
    }
  }

  async function handleRegisterPasskey(e: SubmitEvent) {
    e.preventDefault();
    const trimmed = newKeyName.trim();
    const byteLen = encoder.encode(trimmed).length;
    if (!trimmed || byteLen > 100) {
      toast.show(i18n.t('account.passkey_name_required'), 'error');
      return;
    }

    registeringKey = true;
    try {
      await registerPasskey(trimmed);
      addKeyOpen = false;
      newKeyName = '';
      toast.show(i18n.t('account.passkey_registered'), 'success');
      await loadAccount();
    } catch (err) {
      toast.show(err instanceof Error ? err.message : i18n.t('account.passkey_register_failed'), 'error');
    } finally {
      registeringKey = false;
    }
  }

  async function confirmDeletePasskey() {
    if (!deleteTarget || deletingKey) return;
    deletingKey = true;
    try {
      await deletePasskeyApi(deleteTarget.id);
      deleteTarget = null;
      toast.show(i18n.t('account.passkey_deleted'), 'success');
      await loadAccount();
    } catch (err) {
      toast.show(err instanceof Error ? err.message : i18n.t('common.delete_failed'), 'error');
    } finally {
      deletingKey = false;
    }
  }

  async function loadUsers() {
    if (!app.canManageUsers) return;
    usersLoading = true;
    usersError = '';
    try {
      users = await fetchUsersApi();
    } catch (err) {
      usersError = `${i18n.t('account.users_load_failed')}：${message(err)}`;
    } finally {
      usersLoading = false;
    }
  }

  async function loadDevices() {
    if (!app.canManageUsers) return;
    devicesLoading = true;
    devicesError = '';
    try {
      devices = await fetchDeviceList();
      if (assignTarget) {
        const available = new Set(devices.map((device) => device.device_uuid));
        assignSelected = assignSelected.filter((uuid) => available.has(uuid));
      }
    } catch (err) {
      devicesError = `${i18n.t('account.users_devices_load_failed')}：${message(err)}`;
    } finally {
      devicesLoading = false;
    }
  }

  function deviceLabel(device: Device): string {
    return device.device_display_name || device.device_id || device.device_uuid;
  }

  async function handleCreateUser(e: SubmitEvent) {
    e.preventDefault();
    if (creatingUser) return;
    createError = '';
    const username = createUsername.trim();
    if (!username) {
      createError = i18n.t('auth.username_required');
      return;
    }
    const byteLen = encoder.encode(createPassword).length;
    if (byteLen < 8 || byteLen > 72) {
      createError = i18n.t('account.users_password_length_error');
      return;
    }

    creatingUser = true;
    try {
      const created = await createUserApi(username, createPassword);
      users = [...users, created];
      createUsername = '';
      createPassword = '';
      toast.show(i18n.t('account.users_created'), 'success');
    } catch (err) {
      createError = `${i18n.t('account.users_create_failed')}：${message(err)}`;
    } finally {
      creatingUser = false;
    }
  }

  function openAssign(user: ManagedUser) {
    assignTarget = user;
    assignSelected = [...user.device_uuids];
    assignError = '';
    void loadDevices();
  }

  function closeAssign() {
    if (assignSaving) return;
    assignTarget = null;
    assignError = '';
  }

  function toggleAssign(uuid: string) {
    if (assignSaving || devicesLoading) return;
    assignSelected = assignSelected.includes(uuid)
      ? assignSelected.filter((item) => item !== uuid)
      : [...assignSelected, uuid];
  }

  async function submitAssign() {
    if (!assignTarget || assignSaving || devicesLoading) return;
    const target = assignTarget;
    assignSaving = true;
    assignError = '';
    try {
      await updateUserDevicesApi(target.id, assignSelected);
      users = users.map((user) =>
        user.id === target.id ? { ...user, device_uuids: [...assignSelected] } : user
      );
      assignTarget = null;
      toast.show(i18n.t('account.users_devices_saved'), 'success');
    } catch (err) {
      assignError = `${i18n.t('account.users_devices_save_failed')}：${message(err)}`;
      void loadDevices();
    } finally {
      assignSaving = false;
    }
  }

  function openDeleteUser(user: ManagedUser) {
    deleteUserTarget = user;
    deleteUserError = '';
  }

  function closeDeleteUser() {
    if (deletingUser) return;
    deleteUserTarget = null;
    deleteUserError = '';
  }

  async function confirmDeleteUser() {
    if (!deleteUserTarget || deletingUser) return;
    const target = deleteUserTarget;
    deletingUser = true;
    deleteUserError = '';
    try {
      await deleteUserApi(target.id);
      users = users.filter((user) => user.id !== target.id);
      deleteUserTarget = null;
      toast.show(i18n.t('account.users_deleted'), 'success');
    } catch (err) {
      deleteUserError = `${i18n.t('account.users_delete_failed')}：${message(err)}`;
    } finally {
      deletingUser = false;
    }
  }

  function formatDate(iso: string): string {
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
  }
</script>

<section class="page">
  <header class="page-header">
    <h1>{i18n.t('account.title')}</h1>
    <p class="subtitle">{i18n.t('account.subtitle')}</p>
  </header>

  {#if !app.canManageAccount}
    <div class="card">
      <p class="muted">{i18n.t('account.pin_not_allowed')}</p>
    </div>
  {:else if loading && !account}
    <div class="card"><p class="muted" role="status">{i18n.t('account.loading')}</p></div>
  {:else if loadError}
    <div class="card">
      <p class="err-text" role="alert">{loadError}</p>
      <div class="actions">
        <button type="button" class="btn-secondary" onclick={loadAccount}>{i18n.t('common.retry')}</button>
      </div>
    </div>
  {:else if account}
    <!-- 基本信息与密码登录开关 -->
    <div class="card">
      <div class="row">
        <div>
          <div class="row-title">
            {i18n.t(app.isAdmin ? 'account.admin_label' : 'account.user_label')}
          </div>
          <div class="row-desc mono">{account.username}</div>
        </div>
        <span class="badge">
          {i18n.t(app.isAdmin ? 'account.role_admin' : 'account.role_viewer')}
        </span>
      </div>

      {#if app.isAdmin}
        <div class="divider"></div>

        <div class="row">
          <div>
            <div class="row-title">{i18n.t('account.password_login_toggle')}</div>
            <div class="row-desc">
              {#if account.password_enabled}
                {i18n.t('account.password_login_enabled')}
              {:else}
                {i18n.t('account.password_login_disabled')}
              {/if}
            </div>
          </div>
          <input
            type="checkbox"
            class="switch"
            checked={account.password_enabled}
            disabled={toggleBusy || (account.password_enabled && !canDisablePassword)}
            title={account.password_enabled && !canDisablePassword
              ? 'Please bind at least one Passkey on the current HTTPS domain before disabling password login'
              : ''}
            onchange={(e) => handleTogglePasswordLogin((e.currentTarget as HTMLInputElement).checked)}
          />
        </div>
      {/if}
    </div>

    {#if app.canManageUsers}
      <div class="card">
        <div class="section-head">
          <div>
            <h2>{i18n.t('account.users_title')}</h2>
            <p class="row-desc">{i18n.t('account.users_desc')}</p>
          </div>
        </div>

        <form class="create-form" onsubmit={handleCreateUser}>
          <label class="field">
            <span>{i18n.t('account.users_username')}</span>
            <input
              type="text"
              bind:value={createUsername}
              autocomplete="off"
              placeholder={i18n.t('account.users_username_placeholder')}
              disabled={creatingUser}
            />
          </label>
          <label class="field">
            <span>{i18n.t('account.users_password')}</span>
            <input
              type="password"
              bind:value={createPassword}
              autocomplete="new-password"
              placeholder={i18n.t('account.users_password_placeholder')}
              disabled={creatingUser}
            />
          </label>
          <button type="submit" class="btn-primary create-btn" disabled={creatingUser}>
            {creatingUser ? i18n.t('common.creating') : i18n.t('account.users_create_btn')}
          </button>
        </form>
        {#if createError}
          <p class="notice error" role="alert">{createError}</p>
        {/if}

        <div class="divider"></div>

        {#if usersLoading && users.length === 0}
          <p class="muted" role="status">{i18n.t('account.users_loading')}</p>
        {:else if usersError}
          <div class="inline-error">
            <p class="err-text" role="alert">{usersError}</p>
            <button
              type="button"
              class="btn-secondary btn-small"
              disabled={usersLoading}
              onclick={loadUsers}
            >
              {i18n.t('common.retry')}
            </button>
          </div>
        {:else if users.length === 0}
          <p class="muted">{i18n.t('account.users_empty')}</p>
        {:else}
          <div class="user-list">
            {#each users as user (user.id)}
              <div class="user-item">
                <div class="user-info">
                  <span class="icon user-icon">person</span>
                  <div>
                    <div class="key-name">{user.username}</div>
                    <div class="key-meta">
                      {i18n.t('account.users_assigned_count')}：{user.device_uuids.length}
                    </div>
                  </div>
                </div>
                <div class="user-actions">
                  <button
                    type="button"
                    class="btn-secondary btn-small"
                    onclick={() => openAssign(user)}
                  >
                    <span class="icon">devices</span>
                    <span>{i18n.t('account.users_assign_btn')}</span>
                  </button>
                  <button
                    type="button"
                    class="btn-icon-danger"
                    title={i18n.t('account.users_delete_btn')}
                    aria-label={`${i18n.t('account.users_delete_btn')} ${user.username}`}
                    onclick={() => openDeleteUser(user)}
                  >
                    <span class="icon">delete</span>
                  </button>
                </div>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}

    {#if app.isAdmin}
      <!-- Passkey 列表与绑定 -->
      <div class="card">
        <div class="section-head">
          <div>
            <h2>{i18n.t('account.passkey_section_title')}</h2>
            <p class="row-desc">{i18n.t('account.passkey_section_desc')}</p>
          </div>
          <button
            type="button"
            class="btn-primary"
            disabled={!passkeySupport.supported}
            title={passkeySupport.reason || 'Add new Passkey'}
            onclick={() => (addKeyOpen = true)}
          >
            <span class="icon">add</span>
            <span>Add Passkey</span>
          </button>
        </div>

        {#if !passkeySupport.supported}
          <div class="notice">{passkeySupport.reason || 'Passkey not supported'}</div>
        {/if}

        {#if account.passkeys.length === 0}
          <p class="muted">{i18n.t('account.passkey_empty')}</p>
        {:else}
          <div class="key-list">
            {#each account.passkeys as key (key.id)}
              {const isLastRequired = $derived(!account.password_enabled && account.passkeys.length <= 1)}
              <div class="key-item">
                <div class="key-info">
                  <span class="icon key-icon">passkey</span>
                  <div>
                    <div class="key-name">{key.name}</div>
                    <div class="key-meta">
                      <span class="mono">{key.rp_id}</span>
                      <span>·</span>
                      <span>{i18n.t('created_at')} {formatDate(key.created_at)}</span>
                    </div>
                  </div>
                </div>
                <button
                  type="button"
                  class="btn-icon-danger"
                  disabled={isLastRequired}
                  title={isLastRequired ? 'Please enable password login before deleting the last Passkey' : 'Delete this Passkey'}
                  onclick={() => (deleteTarget = key)}
                >
                  <span class="icon">delete</span>
                </button>
              </div>
            {/each}
          </div>
        {/if}
      </div>
    {/if}

    <!-- 修改密码 -->
    <form class="card" onsubmit={handleChangePassword}>
      <h2>{i18n.t('account.password_change_title')}</h2>
      <div class="form-grid">
        <label class="field">
          <span>{i18n.t('account.password_current_label')}</span>
          <input
            type="password"
            bind:value={currentPassword}
            autocomplete="current-password"
            disabled={passwordSaving}
          />
        </label>
        <label class="field">
          <span>{i18n.t('account.password_new_label')}</span>
          <input
            type="password"
            bind:value={newPassword}
            autocomplete="new-password"
            disabled={passwordSaving}
          />
        </label>
        <label class="field">
          <span>{i18n.t('account.password_new_confirm')}</span>
          <input
            type="password"
            bind:value={confirmPassword}
            autocomplete="new-password"
            disabled={passwordSaving}
          />
        </label>
      </div>
      <div class="actions">
        <button type="submit" class="btn-primary" disabled={passwordSaving}>
          {passwordSaving ? i18n.t('common.updating') : i18n.t('account.password_update_btn')}
        </button>
      </div>
    </form>
  {/if}
</section>

<!-- 添加 Passkey 弹窗 -->
<Modal open={addKeyOpen} title="Add Passkey" onClose={() => (addKeyOpen = false)}>
  <form class="modal-form" onsubmit={handleRegisterPasskey}>
    <label class="field">
      <span>{i18n.t('account.passkey_name_label')}</span>
      <input
        bind:this={keyNameInput}
        type="text"
        bind:value={newKeyName}
        placeholder={i18n.t('account.passkey_name_placeholder')}
        disabled={registeringKey}
      />
    </label>
    <p class="row-desc">{i18n.t('account.passkey_register_hint')}</p>
  </form>

  {#snippet footer()}
    <button type="button" class="btn-secondary" onclick={() => (addKeyOpen = false)}>{i18n.t('common.cancel')}</button>
    <button
      type="button"
      class="btn-primary"
      disabled={registeringKey}
      onclick={(e) => handleRegisterPasskey(e as unknown as SubmitEvent)}
    >
      {registeringKey ? i18n.t('auth.passkey_waiting') : i18n.t('account.passkey_register_btn')}
    </button>
  {/snippet}
</Modal>

<!-- 删除 Passkey 确认弹窗 -->
<Modal open={Boolean(deleteTarget)} title={i18n.t('account.passkey_delete_title')} onClose={() => (deleteTarget = null)}>
  <p class="muted">
    {i18n.t('account.passkey_delete_confirm')}
  </p>

  {#snippet footer()}
    <button type="button" class="btn-secondary" onclick={() => (deleteTarget = null)}>{i18n.t('common.cancel')}</button>
    <button type="button" class="btn-danger" disabled={deletingKey} onclick={confirmDeletePasskey}>
      {deletingKey ? i18n.t('common.deleting') : i18n.t('account.passkey_delete_btn')}
    </button>
  {/snippet}
</Modal>

<!-- 分配设备弹窗 -->
<Modal
  open={Boolean(assignTarget)}
  title={`${i18n.t('account.users_assign_title')} · ${assignTarget?.username || ''}`}
  width="520px"
  onClose={closeAssign}
>
  <div class="assign-body">
    <p class="row-desc assign-hint">{i18n.t('account.users_assign_hint')}</p>
    {#if devicesLoading && devices.length === 0}
      <p class="muted" role="status">{i18n.t('account.users_devices_loading')}</p>
    {:else if devicesError}
      <div class="inline-error">
        <p class="err-text" role="alert">{devicesError}</p>
        <button
          type="button"
          class="btn-secondary btn-small"
          disabled={devicesLoading}
          onclick={loadDevices}
        >
          {i18n.t('common.retry')}
        </button>
      </div>
    {:else if devices.length === 0}
      <p class="muted">{i18n.t('account.users_no_devices')}</p>
    {:else}
      <div class="device-options" role="group" aria-label={i18n.t('account.users_assign_btn')}>
        {#each devices as device (device.device_uuid)}
          <label class="device-option">
            <input
              type="checkbox"
              checked={assignSelected.includes(device.device_uuid)}
              disabled={assignSaving || devicesLoading}
              onchange={() => toggleAssign(device.device_uuid)}
            />
            <span class="option-name">{deviceLabel(device)}</span>
            <span class="option-meta">{device.device_type || 'unknown'}</span>
          </label>
        {/each}
      </div>
    {/if}
    {#if devicesLoading && devices.length > 0}
      <p class="muted mini-status" role="status">{i18n.t('account.users_devices_loading')}</p>
    {/if}
    {#if assignError}
      <p class="err-text" role="alert">{assignError}</p>
    {/if}
  </div>

  {#snippet footer()}
    <button
      type="button"
      class="btn-secondary"
      disabled={assignSaving}
      onclick={closeAssign}
    >
      {i18n.t('common.cancel')}
    </button>
    <button
      type="button"
      class="btn-primary"
      disabled={assignSaving || devicesLoading || Boolean(devicesError)}
      onclick={submitAssign}
    >
      {assignSaving ? i18n.t('common.saving') : i18n.t('account.users_assign_save_btn')}
    </button>
  {/snippet}
</Modal>

<!-- 删除用户确认弹窗 -->
<Modal
  open={Boolean(deleteUserTarget)}
  title={i18n.t('account.users_delete_title')}
  onClose={closeDeleteUser}
>
  <p class="muted">
    {i18n.t('account.users_delete_confirm_prefix')}
    <span class="mono">{deleteUserTarget?.username}</span>{i18n.t('account.users_delete_confirm_suffix')}
  </p>
  {#if deleteUserError}
    <p class="err-text modal-error" role="alert">{deleteUserError}</p>
  {/if}

  {#snippet footer()}
    <button
      type="button"
      class="btn-secondary"
      disabled={deletingUser}
      onclick={closeDeleteUser}
    >
      {i18n.t('common.cancel')}
    </button>
    <button
      type="button"
      class="btn-danger"
      disabled={deletingUser}
      onclick={confirmDeleteUser}
    >
      {deletingUser ? i18n.t('common.deleting') : i18n.t('account.users_delete_confirm_btn')}
    </button>
  {/snippet}
</Modal>

<style>
  .page { display: flex; flex-direction: column; gap: 20px; max-width: 760px; }
  .page-header h1 { margin: 0; font-size: 22px; font-weight: 600; }
  .subtitle { margin: 4px 0 0; font-size: 13px; color: var(--text-secondary); }

  .card {
    background: var(--bg-surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
    display: flex;
    flex-direction: column;
    gap: 14px;

    h2 { margin: 0; font-size: 15px; font-weight: 600; }
  }

  .divider { height: 1px; background: var(--border); }
  .row, .section-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
    flex-wrap: wrap;
  }

  .row-title { font-size: 14px; font-weight: 500; }
  .row-desc { font-size: 12px; color: var(--text-secondary); margin: 3px 0 0; line-height: 1.45; }
  .mono { font-family: ui-monospace, SFMono-Regular, monospace; }
  .muted { margin: 0; font-size: 13px; color: var(--text-secondary); line-height: 1.5; }
  .err-text { margin: 0; font-size: 13px; color: var(--danger); overflow-wrap: anywhere; }

  .badge {
    font-size: 11px;
    font-weight: 500;
    padding: 3px 9px;
    border-radius: 999px;
    background: var(--accent-soft);
    color: var(--accent);
  }

  .notice {
    padding: 10px 12px;
    border-radius: 10px;
    background: var(--warning-soft);
    color: var(--warning);
    font-size: 12px;
  }
  .notice.error { background: var(--danger-soft); color: var(--danger); overflow-wrap: anywhere; }
  .inline-error {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }
  .mini-status { font-size: 12px; }

  .key-list { display: flex; flex-direction: column; gap: 8px; }
  .key-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    padding: 10px 12px;
    border-radius: 10px;
    background: var(--bg-canvas);
    border: 1px solid var(--border);
  }
  .key-info { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .key-icon { color: var(--accent); }
  .key-name { font-size: 13px; font-weight: 500; overflow-wrap: anywhere; }
  .key-meta { display: flex; flex-wrap: wrap; gap: 6px; font-size: 11px; color: var(--text-muted); margin-top: 2px; }

  .user-list { display: flex; flex-direction: column; gap: 8px; }
  .user-item {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    flex-wrap: wrap;
    padding: 10px 12px;
    border-radius: 10px;
    background: var(--bg-canvas);
    border: 1px solid var(--border);
  }
  .user-info { display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1; }
  .user-icon { color: var(--accent); }
  .user-actions { display: flex; align-items: center; gap: 6px; flex: none; }
  .user-actions .icon { font-size: 16px; }

  .btn-icon-danger {
    width: 32px;
    height: 32px;
    border-radius: 8px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    color: var(--text-secondary);
    &:hover:not(:disabled) { background: var(--danger-soft); color: var(--danger); }
    &:disabled { opacity: 0.35; cursor: not-allowed; }
  }

  .form-grid, .modal-form { display: flex; flex-direction: column; gap: 12px; }
  .create-form {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto;
    gap: 10px;
    align-items: end;
  }
  .create-btn { height: 38px; white-space: nowrap; }
  .field {
    display: flex;
    flex-direction: column;
    gap: 5px;
    font-size: 12px;
    color: var(--text-secondary);

    input {
      height: 38px;
      padding: 0 12px;
      border-radius: 9px;
      border: 1px solid var(--border-strong);
      background: var(--bg-canvas);
      color: var(--text-primary);
      font-size: 13px;
      outline: none;
      &:focus { border-color: var(--accent); }
      &:disabled { opacity: 0.6; }
    }
  }

  .actions { display: flex; justify-content: flex-end; }
  .assign-hint { margin: 0 0 12px; }
  .device-options { display: flex; flex-direction: column; gap: 6px; max-height: 320px; overflow-y: auto; }
  .device-option {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 9px 11px;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: var(--bg-canvas);
    cursor: pointer;
    font-size: 13px;
  }
  .device-option:hover { border-color: var(--border-strong); }
  .device-option input { width: 16px; height: 16px; flex: none; accent-color: var(--accent); }
  .option-name { min-width: 0; overflow-wrap: anywhere; }
  .option-meta { margin-left: auto; flex: none; font-size: 11px; color: var(--text-muted); }
  .modal-error { margin-top: 10px; }

  .btn-primary, .btn-secondary, .btn-danger {
    height: 36px;
    padding: 0 14px;
    border-radius: 9px;
    font-size: 13px;
    font-weight: 500;
    display: inline-flex;
    align-items: center;
    gap: 6px;
  }
  .btn-primary {
    background: var(--accent);
    color: var(--accent-fg);
    &:disabled { opacity: 0.45; cursor: not-allowed; }
  }
  .btn-secondary { background: var(--bg-canvas); border: 1px solid var(--border-strong); color: var(--text-primary); }
  .btn-danger { background: var(--danger); color: #fff; &:disabled { opacity: 0.5; } }
  .btn-small { height: 32px; padding: 0 10px; font-size: 12px; }

  .switch {
    appearance: none;
    width: 38px;
    height: 22px;
    border-radius: 999px;
    background: var(--border-strong);
    position: relative;
    cursor: pointer;
    transition: background-color 0.15s;

    &::after {
      content: '';
      position: absolute;
      top: 3px;
      left: 3px;
      width: 16px;
      height: 16px;
      border-radius: 50%;
      background: #fff;
      transition: transform 0.15s;
    }

    &:checked {
      background: var(--accent);
      &::after { transform: translateX(16px); }
    }
    &:disabled { opacity: 0.45; cursor: not-allowed; }
  }

  @media (max-width: 640px) {
    .create-form { grid-template-columns: 1fr; }
    .create-btn { width: 100%; }
  }
  @media (prefers-reduced-motion: reduce) {
    .switch, .switch::after { transition-duration: 0.01ms !important; }
  }
</style>
