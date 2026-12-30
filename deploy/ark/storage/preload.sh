#!/system/bin/sh
# 包管理器扫描前只读挂载普通系统应用，不向 priv-app 写入，不覆盖镜像目录。
set -eu
for src in /redroid-preload/*; do
    [ -d "$src" ] && [ ! -L "$src" ] || continue
    name=${src##*/}
    case "$name" in *[!a-zA-Z0-9._-]*) exit 1;; esac
    dst=/system/app/Redroid-$name
    if [ ! -e "$dst" ]; then mkdir -m 0755 "$dst"; fi
    [ -d "$dst" ] && [ ! -L "$dst" ] && [ -z "$(ls -A "$dst")" ] || exit 1
    mount --bind "$src" "$dst"
done
setprop sys.redroid.preload ready
