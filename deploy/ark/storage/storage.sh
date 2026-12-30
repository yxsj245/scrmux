#!/usr/bin/env bash
# 由管理菜单加载。所有写操作复用管理锁和外置盘校验。
pkg=com.hypergryph.arknights
pool=$DATA_ROOT/game-resources/$pkg
python=$BASE/stream/venv/bin/python

storage_menu() {
    local op version n
    printf '\n文件共享和发布\n1. 查看接入状态\n2. 选包发布预装（更新机运行中）\n3. 接入或切换方舟资源（目标已停机）\n4. 发布方舟资源（更新机已停机）\n5. 解除方舟共享（保留写层）\n6. 验收运行中的实例\n0. 返回\n'
    read -rp '请选择：' op || return
    case $op in
        0) return;;
        1) while read -r n; do
               printf '%s | %s | %s\n' "$n" "$(setting "$n" PRELOAD_DIR)/$(setting "$n" ANDROID_VERSION)" "$(setting "$n" GAME_BASE)"
           done < <(list_names); return;;
        2|4) read -rp '安卓版本（12 或 16）：' version || return
             [[ $version == 12 || $version == 16 ]] || { error '安卓版本不正确，请重试。'; return; }
             n=xiaozhu-Android$version;;
        3|5|6) choose_instance || return; n=$NAME;;
        *) error '选项无效，请重试。'; return;;
    esac
    run_locked storage_action "$op" "$n"
}

storage_action() (
    set -euo pipefail
    local op=$1 n=$2 version data current changes state uid
    trap 'printf "文件操作未完成（第 %s 行），请按上面的提示核对存储和容器后重试。\n" "$LINENO" >&2' ERR
    managed "$n" && ours "$n" && validate_host "$n" || { error '未找到受管实例或外置盘校验失败。'; exit 1; }
    version=$(setting "$n" ANDROID_VERSION)
    data=$DATA_ROOT/$n/data
    current=$(setting "$n" GAME_BASE)
    state=$(setting "$n" GAME_STATE)
    changes=$DATA_ROOT/$n/game-changes/$pkg
    exec 8>>"$BASE/$n/.stream.lock"
    flock -n 8 || { error '实例正在投屏，请断开后重试。'; exit 1; }
    if [[ $op == 6 ]]; then exec bash "$T/check-storage.sh" "$BASE/$n"; fi
    if [[ $op == 2 || $op == 4 ]]; then
        [[ $n == "xiaozhu-Android$version" ]] || { error '仅对应版本更新机可以发布。'; exit 1; }
    fi
    if [[ $op == 2 ]]; then exec "$python" -B "$T/publish_app.py" "$BASE" "$DATA_ROOT" "$version"; fi
    [[ $(docker inspect -f '{{.State.Status}}' "$n") =~ ^(created|exited)$ ]] || { error '请先停机再操作游戏资源。'; exit 1; }
    [[ $(realpath -e "$pool/releases") == "$pool/releases" && $(realpath -m "$changes") == "$changes" ]]
    [[ $(stat -c %d "$pool") == "$(stat -c %d "$data")" && $(realpath -e "$pool/profile") == "$pool/profile" ]]
    if [[ -n $current ]]; then
        valid_layer "$current" "$state" || { error '原资源和个人写层不匹配，拒绝操作。'; exit 1; }
    fi
    if [[ $op == 5 ]]; then
        [[ -n $current ]] || { error '此实例未挂载方舟资源。'; exit 1; }
        change_layer '' ''
        exit
    fi
    [[ $(realpath -e "$data/data/$pkg") == "$data/data/$pkg" ]] || { error '请先正常安装方舟，暂不要启动游戏。'; exit 1; }
    uid=$(stat -c %u "$data/data/$pkg")
    [[ $uid =~ ^1[0-9]{4}$ && $(awk -v p="$pkg" '$1==p{print $2}' "$data/system/packages.list") == "$uid" ]]
    case $op in
        3) select_layer;;
        4) [[ -n $current && $(stat -c %u "$state/upper") == "$uid" ]] || { error '请先给更新机接入方舟共享并完成游戏内更新。'; exit 1; }
           publish_game;;
    esac
)

valid_layer() {
    local base=$1 private=$2 tag=${1%/Bundles}
    tag=${tag##*/}
    [[ ( $tag == seed || $tag =~ ^$version-[0-9]{8}T[0-9]{6}$ ) && $base == "$pool/releases/$tag/Bundles" &&
       $private == "$changes/$tag" && $(realpath -e "$base") == "$base" && -d $base/audio &&
       -s $base/hot_update_list.json && -s $base/persistent_res_list.json &&
       $(realpath -e "$private/upper") == "$private/upper" && $(realpath -e "$private/work") == "$private/work" ]]
}

select_layer() {
    local path tag base private root=$data/media/0/Android/data
    printf '可用资源版本（回退时选旧版本，恢复该版本原写层）：\n'
    for path in "$pool/releases/seed" "$pool/releases/$version-"*; do
        if [[ -f $path/complete ]]; then printf '  %s\n' "${path##*/}"; fi
    done
    read -rp '请输入版本名：' tag
    [[ $tag == seed || $tag =~ ^$version-[0-9]{8}T[0-9]{6}$ ]] || { error '版本名无效，不能跨版本切换。'; return 1; }
    base=$pool/releases/$tag/Bundles; private=$changes/$tag
    [[ -f ${base%/Bundles}/complete && $current != "$base" ]] || { error '版本未发布或已经挂载。'; return 1; }
    [[ $(realpath -e "$root") == "$root" && $(realpath -m "$root/$pkg/files/Bundles") == "$root/$pkg/files/Bundles" ]]
    for path in "$root/$pkg" "$root/$pkg/files" "$root/$pkg/files/Bundles"; do
        if [[ ! -e $path ]]; then
            mkdir -m2770 "$path"; chown "$uid:1078" "$path"; chmod 2770 "$path"
            setfacl -m "g:1023:rwx,d:g:$uid:rwx" "$path"
        fi
        [[ -d $path && $(stat -c %u "$path") == "$uid" ]]
    done
    [[ -z $(ls -A "$root/$pkg/files/Bundles") ]] || { error '个人资源目录非空，拒绝遮盖，请先离线备份和整理。'; return 1; }
    if [[ ! -e $private ]]; then
        mkdir -p -m700 "$private"; mkdir -m700 "$private/work" "$private/upper"
        chown "$uid:1078" "$private/upper"; chmod 2770 "$private/upper"
        setfacl -m "g:$uid:rwx,d:g:$uid:rwx" "$private/upper"
    fi
    valid_layer "$base" "$private" && [[ $(stat -c %u "$private/upper") == "$uid" ]] || { error '版本或写层归属异常，不复用旧用户的写层。'; return 1; }
    change_layer "$base" "$private"
}

change_layer() {
    local base=$1 private=$2 file=$BASE/$n/.env tmp files image
    image=$(setting "$n" REDROID_IMAGE)
    [[ $(docker image inspect -f '{{.Id}}' "$image") == "$(docker inspect -f '{{.Image}}' "$n")" ]] || { error '本地镜像已变化，请先核对镜像。'; return 1; }
    tmp=$(mktemp "$BASE/$n/.storage.XXXXXXXX")
    files=$(setting "$n" COMPOSE_FILE); files=${files%:$T/compose.game.yaml}
    awk '!/^(COMPOSE_FILE|GAME_BASE|GAME_STATE|GAME_PROFILE)=/' "$file" > "$tmp"
    if [[ -n $base ]]; then
        files+=":$T/compose.game.yaml"
        printf 'GAME_BASE=%s\nGAME_STATE=%s\nGAME_PROFILE=%s/profile\n' "$base" "$private" "$pool" >> "$tmp"
    fi
    printf 'COMPOSE_FILE=%s\n' "$files" >> "$tmp"
    docker compose --env-file "$tmp" -p "${n,,}" config -q
    if docker compose --env-file "$tmp" -p "${n,,}" up --no-start --pull never --no-build android && mv -T "$tmp" "$file"; then
        printf '已切换 %s，保持停机，旧资源与写层已保留。启动后请使用文件验收。\n' "$n"
    else
        compose "$n" up --no-start --pull never --no-build android || error '容器恢复失败，原配置仍在，请检查后手动重建。'
        return 1
    fi
}

publish_game() {
    local tag dest
    tag=$version-$(date -u +%Y%m%dT%H%M%S); dest=$pool/releases/$tag
    mkdir -m700 "$dest"
    # 只读重现停机时的合并视图；私有命名空间退出即卸载，不改动原 upper/work。
    unshare -m --propagation private bash -euc '
        view=$(mktemp -d)
        trap '\''umount "$view" 2>/dev/null || :; rmdir "$view"'\'' EXIT
        mount -t overlay -o "ro,nodev,nosuid,noexec,lowerdir=$1/upper:$2" overlay "$view"
        "$3" -B "$4/snapshot.py" "$view" "$5/Bundles"
    ' _ "$state" "$current" "$python" "$T" "$dest"
    [[ -d $dest/Bundles/audio ]]
    # lower 只读。OverlayFS 复制旧资源到 upper 前也要校验应用的写权限。
    setfacl -R -P -m "u:$uid:rwX" "$dest/Bundles"
    touch "$dest/complete"
    printf '已从 %s 发布 %s。请先切换测试机并验证，再逐台停机切换。\n' "$n" "$tag"
}
