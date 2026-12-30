#!/usr/bin/env bash
# 仅验收文件层；不启动应用，不改显示或内存参数。
set -euo pipefail
cd -- "${1:?请提供实例目录}"
name=${PWD##*/}
trap 'printf "%s 文件层验收失败（行 %s），请检查挂载、应用权限和开机状态后重试。\n" "$name" "$LINENO" >&2' ERR
source ../storage.env
get() { awk -F= -v k="$1" '$1==k {print $2; exit}' .env; }
guest() { docker exec "$name" "$@"; }
bind_is() {
    docker inspect -f '{{json .Mounts}}' "$name" | jq -e --arg dst "$1" --arg src "$2" --argjson rw "$3" \
        'map(select(.Destination==$dst and .Source==$src and .Type=="bind" and .RW==$rw))|length==1' >/dev/null
}
version=$(get ANDROID_VERSION)
data=$DATA_ROOT/$name/data
pre=$(get PRELOAD_DIR)/$version
[[ $name == "$(get INSTANCE_NAME)" && $data == "$(get DATA_DIR)" && $(realpath -e "$data") == "$data" ]]
[[ $(findmnt -t ext4 -T "$data" -nro UUID) == "$DATA_UUID" && $(stat -c %d "$pre") == "$(stat -c %d /)" ]]
bind_is /data "$data" true
bind_is /redroid-preload "$pre" false
[[ $(guest getprop sys.boot_completed) == 1 && $(guest getprop ro.build.version.release) == "$version" ]]
[[ $(guest getprop sys.redroid.preload) == ready ]]
[[ $(guest stat -c '%d:%i' /system/app/Redroid-Termux/Termux.apk) == "$(stat -c '%d:%i' "$pre/Termux/Termux.apk")" ]]
printf '%s：预装池只读，个人目录在 USB，Termux：%s\n' "$name" "$(guest pm path com.termux)"
base=$(get GAME_BASE)
[[ -n $base ]] || exit 0
state=$(get GAME_STATE)
pkg=com.hypergryph.arknights
[[ $state == "$DATA_ROOT/$name/game-changes/$pkg/"* && $(realpath -e "$state") == "$state" ]]
[[ $base == "$DATA_ROOT/game-resources/$pkg/releases/"*/Bundles && $(realpath -e "$base") == "$base" ]]
bind_is /game-base "$base" false
bind_is /game-state "$state" true
bind_is /game-profile "$DATA_ROOT/game-resources/$pkg/profile" false
for i in {1..45}; do
    if [[ $(guest getprop sys.redroid.game) == ready ]]; then break; fi
    sleep 1
done
[[ $(guest getprop sys.redroid.game) == ready && $(guest getprop debug.mesa.extension.override) == -GL_KHR_texture_compression_astc_ldr ]]
uid=$(stat -c %u "$data/data/$pkg")
[[ $uid =~ ^1[0-9]{4}$ && $uid == "$(stat -c %u "$state/upper")" && $(guest pm path "$pkg") == package:/data/app/* ]]
dir=/storage/emulated/0/Android/data/$pkg/files/Bundles
guest mount | awk -v d="$dir" '$3==d && $5=="overlay" && /lowerdir=\/game-base,upperdir=\/game-state\/upper,workdir=\/game-state\/work/ {ok=1} END{exit !ok}'
guest /system/xbin/su "$uid,$uid,9997,1015" /system/bin/sh -c "cd '$dir' && dd if=hot_update_list.json of=/dev/null bs=16 count=1 && test -w ."
printf '游戏 UID %s 可读取资源，个人写层：%s，资源版本：%s\n' "$uid" "$state" "${base%/Bundles}"
cache=$(get GAME_DOWNLOAD)
if [[ -n $cache ]]; then
    [[ $name == "xiaozhu-Android$version" && $cache == "$PWD/HGDownload" && $(realpath -e "$cache") == "$cache" ]]
    [[ $(stat -c %d "$cache") == "$(stat -c %d /)" && $(stat -c %u "$cache") == "$uid" ]]
    bind_is /game-download "$cache" true
    target=${dir%/Bundles}/HGGameUpdate/HGDownload
    [[ $(guest stat -c '%d:%i' "$target") == "$(stat -c '%d:%i' "$cache")" ]]
    guest /system/xbin/su "$uid,$uid,9997,1015" /system/bin/sh -c "test -w '$target'"
    printf '更新机临时下载目录在 eMMC，游戏用户可写。\n'
else
    [[ -z $(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/game-download"}}{{.Source}}{{end}}{{end}}' "$name") ]]
fi
if [[ -f $DATA_ROOT/game-resources/$pkg/packages/$version/base.apk ]]; then
    "$PWD/../stream/venv/bin/python" -B "$PWD/../template/game_pool.py" check "${PWD%/*}" "$DATA_ROOT" "$name"
fi
