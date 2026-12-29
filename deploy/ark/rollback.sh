#!/bin/bash
set -euo pipefail
# 放入本次迁移的 root 私有备份目录，回滚只恢复服务和旧桥，不覆盖运行数据。
backup=$(realpath -e -- "$(dirname -- "$0")")
root=${backup%/*}
units=/etc/systemd/system
[[ $EUID == 0 && $backup == /opt/scrmux/rollback.???????? && $(stat -c %u:%a "$backup") == 0:700 ]]
cd "$root"
test -f "$backup/units/scrmux-ark.service.d/stretch.conf"
test -f "$backup/units/scrmux-ark.service.d/lucky.conf"
files=("$backup"/units/scrmux-{ark,adb,internal,idle,connect,video@}.service "$backup"/units/scrmux-video.socket "$backup"/units/scrmux-connect.timer)
for f in "${files[@]}"; do
    test -f "$f"
done
helpers=("$backup"/bin/{adb,bridge.py,connect.sh,prepare.sh})
for f in "${helpers[@]}"; do
    test -f "$f"
done
if [[ ${1:-} == --check ]]; then
    echo '旧服务和桥接文件已备齐。'
    exit 0
fi
[[ ${1:-} == --restore ]] || { echo '请确认无人连接后使用 --restore 恢复原服务。' >&2; exit 2; }
systemctl stop scrmux-ark.service
cp -a "${files[@]}" "$backup/units/scrmux-ark.service.d" "$units/"
cp -a "${helpers[@]}" bin/
systemctl daemon-reload
systemctl enable --now scrmux-adb.service scrmux-video.socket scrmux-connect.timer scrmux-idle.service scrmux-ark.service
for unit in scrmux-ark.service scrmux-adb.service scrmux-idle.service scrmux-internal.service scrmux-video.socket scrmux-connect.timer; do
    systemctl is-active --quiet "$unit"
done
sha256sum -c "$backup/baseline.sha256"
echo '已恢复原服务，未覆盖账号、配置或安卓数据。'
