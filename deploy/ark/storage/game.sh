#!/system/bin/sh
# 共享配置只提供数据，不从可移动盘执行脚本。只处理用户 0。
set -eu
pkg=com.hypergryph.arknights
root=/mnt/user/0/emulated/0/Android/data
rel=$pkg/files/Bundles
target=$root/$rel
visible=/storage/emulated/0/Android/data/$rel
cache=$root/$pkg/files/HGGameUpdate/HGDownload
prop=debug.mesa.extension.override
compat=-GL_KHR_texture_compression_astc_ldr
mounted() { awk -v path="$1" '$2==path && $3=="overlay" && $4~/lowerdir=\/game-base,/ {ok=1} END{exit !ok}' /proc/mounts; }
identity() { stat -c '%d:%i' "$1" 2>/dev/null || :; }
mount_download() {
    [ -d /game-download ] || return 0
    [ "$(stat -c %u /game-download)" = "$uid" ] || return 1
    for dir in "${cache%/*}" "$cache"; do
        if [ ! -e "$dir" ]; then
            mkdir -m 2770 "$dir" && chown "$uid:1078" "$dir" && chmod 2770 "$dir" || return 1
        fi
        [ -d "$dir" ] && [ "$(realpath "$dir")" = "$dir" ] && [ "$(stat -c %u "$dir")" = "$uid" ] || return 1
    done
    if [ "$(identity "$cache")" != "$(identity /game-download)" ]; then
        [ -z "$(ls -A "$cache")" ] || return 1
        mount --bind /game-download "$cache" || return 1
    fi
    [ "$(identity "${visible%/Bundles}/HGGameUpdate/HGDownload")" = "$(identity /game-download)" ] || return 1
}
sync_game() {
    uid=$(awk -v p="$pkg" '$1==p {print $2; exit}' /data/system/packages.list)
    if [ -z "$uid" ]; then
        if [ "$(getprop sys.redroid.game)" = ready ]; then
            if [ "$(getprop "$prop")" = "$compat" ]; then setprop "$prop" ''; fi
            if [ -d /game-download ] && [ "$(identity "$cache")" = "$(identity /game-download)" ]; then
                umount "$cache" || return 1
            fi
            if mounted "$target"; then umount "$target" || return 1; fi
        fi
        setprop sys.redroid.game absent
        return 0
    fi
    [ "$(stat -c %u /game-state/upper)" = "$uid" ] || return 1
    [ "$(cat /game-profile)" = "$compat" ] || return 1
    [ -d /game-base/audio ] && [ -s /game-base/hot_update_list.json ] || return 1
    [ "$(identity "$root")" = "$(identity /data/media/0/Android/data)" ] || return 1
    # 同一 UID 重新安装后，Android 可能已经清理空的外部数据目录。
    for dir in "$root/$pkg" "$root/$pkg/files" "$target"; do
        if [ ! -e "$dir" ]; then
            mkdir -m 2770 "$dir" && chown "$uid:1078" "$dir" && chmod 2770 "$dir" || return 1
        fi
        [ -d "$dir" ] && [ "$(realpath "$dir")" = "$dir" ] && [ "$(stat -c %u "$dir")" = "$uid" ] || return 1
    done
    if ! mounted "$target"; then
        [ -z "$(ls -A "$target")" ] || return 1
        mount -t overlay -o lowerdir=/game-base,upperdir=/game-state/upper,workdir=/game-state/work,nosuid,nodev overlay "$target" || return 1
    fi
    mounted "$visible" && [ -d "$visible/audio" ] || return 1
    mount_download || return 1
    /system/xbin/su "$uid,$uid,9997,1015" /system/bin/sh -c "test -r '$visible/hot_update_list.json' && test -w '$visible'" || return 1
    case $(getprop "$prop") in
        '') setprop "$prop" "$compat";;
        "$compat") :;;
        *) return 1;;
    esac
    setprop sys.redroid.game ready
}
if ! sync_game; then
    setprop sys.redroid.game error
    log -p e -t RedroidGame '挂载失败：检查存储就绪、游戏 UID、目录及共享配置；稍后自动重试。'
    exit 1
fi
# 安装、卸载和升级时由包管理器原子替换清单，不轮询游戏进程。
inotifyd - /data/system:mnw | while read -r event path file; do
    [ "$file" = packages.list ] || continue
    sync_game || exit 1
done
