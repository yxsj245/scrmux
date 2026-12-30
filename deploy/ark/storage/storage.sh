#!/usr/bin/env bash
# 由管理菜单加载。所有写操作复用管理锁和外置盘校验。
pkg=com.hypergryph.arknights
pool=$DATA_ROOT/game-resources/$pkg
python=$BASE/stream/venv/bin/python

storage_menu() {
    local op version n choice action answer tag path
    local -a games=()
    printf '\n文件共享和发布\n1. 选包发布预装\n2. 游戏管理\n0. 返回\n'
    read -rp '请选择：' op || return
    case $op in
        0) return;;
        1) choose_version || return
           printf '目标：安卓 %s 预装池（%s）\n1. 增加\n2. 更新\n3. 删除\n0. 返回\n' "$version" "$n"
           read -rp '请选择：' choice || return
           case $choice in 1) action=add;; 2) action=update;; 3) action=delete;; 0) return;; *) error '操作无效。'; return;; esac
           run_locked storage_action preload "$n" "$action"; return;;
        2) ready_disk || return;;
        *) error '选项无效，请重试。'; return;;
    esac
    # 新游戏须先人工适配清单、挂载与清理规则，不能将任意目录当游戏处理。
    printf '\n共享池中的游戏\n'
    for path in "$DATA_ROOT"/game-resources/*; do
        [[ -f $path/profile && -d $path/releases && $(realpath -e "$path") == "$path" ]] || continue
        case ${path##*/} in
            com.hypergryph.arknights) games+=("$path"); printf '%s. 明日方舟（%s）\n' "${#games[@]}" "${path##*/}";;
        esac
    done
    ((${#games[@]})) || { error '共享池没有已适配的游戏，请先手工接入。'; return; }
    printf '0. 返回\n'
    read -rp '请选择游戏：' choice || return
    [[ $choice != 0 ]] || return 0
    [[ $choice =~ ^[1-9][0-9]{0,4}$ ]] && ((choice <= ${#games[@]})) || { error '游戏编号无效。'; return; }
    pool=${games[choice-1]}; pkg=${pool##*/}
    printf '\n明日方舟\n1. 更新共享池\n2. 删除游戏或旧资源版本\n3. 接入或切换资源（已停机）\n4. 安装或更新共享 APK（运行中，完成后停机去重）\n5. 解除资源共享（已停机）\n6. 验收运行中的实例\n7. 查看接入状态\n8. 合并已安装的相同 APK（已停机）\n0. 返回\n'
    read -rp '请选择：' op || return
    case $op in
        0) return;;
        1) choose_version || return
           printf '请确保 %s 已完成下载和游戏内校验并停机。\n1. 资源和 APK\n2. 仅资源\n3. 仅 APK\n0. 返回\n' "$n"
           read -rp '更新内容：' choice || return
           case $choice in 1) op=both;; 2) op=resources;; 3) op=program;; 0) return;; *) error '操作无效。'; return;; esac
           read -rp '发布后自动清理已合并副本；资源发布会切换更新机并清理已完成的下载。确认？[y/N] ' answer || return
           [[ $answer == [yY] ]] || return 0;;
        2) printf '版本列表：\n'
           for tag in "$pool"/releases/*; do if [[ -f $tag/complete ]]; then printf '  %s\n' "${tag##*/}"; fi; done
           read -rp '输入要删除的版本名，或 all 删除整个公共游戏（不卸载个人应用），0 返回：' tag || return
           [[ $tag != 0 ]] || return 0
           read -rp "不可恢复，请再次输入 $tag 确认：" answer || return
           [[ -n $tag && $answer == "$tag" ]] || { error '确认内容不符，未删除。'; return; }
           run_locked delete_game "$pkg" "$tag"; return;;
        3|4|5|6|8) choose_instance || return; n=$NAME;;
        7) while read -r n; do printf '%s | %s\n' "$n" "$(setting "$n" GAME_BASE)"; done < <(list_names); return;;
        *) error '操作无效，请重试。'; return;;
    esac
    run_locked storage_action "$op" "$n"
}

choose_version() {
    printf '操作目标：1. Android 12   2. Android 16   0. 返回\n'
    read -rp '请选择：' version || return 1
    case $version in 1|12) version=12;; 2|16) version=16;; 0) return 1;; *) error '安卓版本不正确，请重试。'; return 1;; esac
    n=xiaozhu-Android$version
}

delete_game() {
    ready_disk && "$python" -B "$T/game_pool.py" delete "$BASE" "$DATA_ROOT" "$2"
}

program() { "$python" -B "$T/game_pool.py" "$1" "$BASE" "$DATA_ROOT" "$n"; }

storage_action() (
    set -Eeuo pipefail
    local op=$1 n=$2 version data current changes state uid other fd answer download
    trap 'printf "文件操作未完成（第 %s 行），请按上面的提示核对存储和容器后重试。\n" "$LINENO" >&2' ERR
    managed "$n" && ours "$n" && validate_host "$n" || { error '未找到受管实例或外置盘校验失败。'; exit 1; }
    version=$(setting "$n" ANDROID_VERSION)
    data=$DATA_ROOT/$n/data
    current=$(setting "$n" GAME_BASE)
    state=$(setting "$n" GAME_STATE)
    download=$(setting "$n" GAME_DOWNLOAD)
    if [[ -n $download ]]; then
        [[ $n == "xiaozhu-Android$version" && $download == "$BASE/$n/HGDownload" && $(realpath -e "$download") == "$download" ]] ||
            { error '临时区不属于指定更新机，请检查挂载。'; exit 1; }
    fi
    changes=$DATA_ROOT/$n/game-changes/$pkg
    exec 8>>"$BASE/$n/.stream.lock"
    flock -n 8 || { error '实例正在投屏，请断开后重试。'; exit 1; }
    if [[ $op == 6 ]]; then exec bash "$T/check-storage.sh" "$BASE/$n"; fi
    if [[ $op == preload || $op == both || $op == program || $op == resources ]]; then
        [[ $n == "xiaozhu-Android$version" ]] || { error '仅对应版本更新机可以发布。'; exit 1; }
    fi
    if [[ $op == preload ]]; then
        while read -r other; do
            [[ $other == *-Android"$version" ]] || continue
            validate_host "$other" && ours "$other" || { error "$other 不是受管安卓。"; exit 1; }
            [[ $(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/redroid-preload"}}{{.Source}} {{.RW}}{{end}}{{end}}' "$other") == "$T/preload/$version false" ]] ||
                { error "$other 的预装目录绑定不符，请先修复挂载。"; exit 1; }
            [[ $other != "$n" ]] || continue
            exec {fd}>>"$BASE/$other/.stream.lock"
            flock -n "$fd" || { error "$other 正在投屏，请断开后重试。"; exit 1; }
        done < <(list_names)
        exec "$python" -B "$T/publish_app.py" "$BASE" "$DATA_ROOT" "$version" --action "$3"
    fi
    if [[ $op == 4 ]]; then
        read -rp "确认在 $n 安装或更新游戏并停机合并程序？[y/N] " answer
        [[ $answer == [yY] ]] || exit 0
        program install
        stop_instance "$n"
        op=8
    fi
    [[ $(docker inspect -f '{{.State.Status}}' "$n") =~ ^(created|exited)$ ]] || { error '请先停机再操作游戏资源。'; exit 1; }
    [[ $(realpath -e "$pool/releases") == "$pool/releases" && $(realpath -m "$changes") == "$changes" ]]
    [[ $(stat -c %d "$pool") == "$(stat -c %d "$data")" && $(realpath -e "$pool/profile") == "$pool/profile" ]]
    if [[ -n $current ]]; then
        valid_layer "$current" "$state" || { error '原资源和个人写层不匹配，拒绝操作。'; exit 1; }
        if [[ -e ${current%/Bundles}/.pending && $op != resources && $op != both ]]; then
            error '上次资源清理未完成，请先保持停机并重试发布资源。'; exit 1
        fi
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
        8) program link;;
        program) program publish;;
        3) if [[ -f $pool/packages/$version/base.apk ]]; then program link; fi
           select_layer;;
        both|resources) [[ -n $current && $(stat -c %u "$state/upper") == "$uid" ]] || { error '请先给更新机接入方舟共享并完成游戏内更新。'; exit 1; }
           if [[ $op == both ]]; then program publish; fi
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
    local path tag=${1:-} base private root=$data/media/0/Android/data
    if [[ -z $tag ]]; then
        printf '可用资源版本（回退时选旧版本，恢复该版本原写层）：\n'
        for path in "$pool/releases/seed" "$pool/releases/$version-"*; do
            if [[ -f $path/complete ]]; then printf '  %s\n' "${path##*/}"; fi
        done
        read -rp '请输入版本名：' tag
    fi
    [[ $tag == seed || $tag =~ ^$version-[0-9]{8}T[0-9]{6}$ ]] || { error '版本名无效，不能跨版本切换。'; return 1; }
    base=$pool/releases/$tag/Bundles; private=$changes/$tag
    [[ -f ${base%/Bundles}/complete || ( $# == 1 && -f ${base%/Bundles}/.pending && ! -e $private ) ]] || { error '版本未发布或写层冲突。'; return 1; }
    [[ $current != "$base" || ( $n == "xiaozhu-Android$version" && -z ${download:-} ) ]] || { error '已经挂载此版本。'; return 1; }
    [[ $(realpath -m "$private") == "$private" ]]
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
    if [[ $# == 0 && $current != "$base" ]]; then
        local old_upper=''
        if [[ -n $state && $(stat -c %u "$state/upper") == "$uid" ]]; then old_upper=$state/upper; fi
        "$python" -B "$T/game_update.py" clean "$base" "$private/upper" "$old_upper"
    fi
}

prepare_download() {
    local cache=$BASE/$n/HGDownload old=$data/media/0/Android/data/$pkg/files/HGGameUpdate/HGDownload
    [[ $n == "xiaozhu-Android$version" && $(realpath -m "$cache") == "$cache" && $(realpath -m "$old") == "$old" ]]
    if [[ ! -e $cache ]]; then
        mkdir -m700 "$cache"; chown "$uid:1078" "$cache"; chmod 2770 "$cache"
        setfacl -m "g:1023:rwx,g:$uid:rwx,d:g:1023:rwx,d:g:$uid:rwx" "$cache"
    fi
    [[ -d $cache && $(stat -c %u "$cache") == "$uid" && $(stat -c %d "$cache") == "$(stat -c %d /)" && $(stat -c %d "$cache") != "$(stat -c %d "$data")" ]]
    if [[ -d $old && -n $(ls -A "$old") ]]; then
        # 只允许迁移空任务索引，不遮盖未完成的下载或用户文件。
        [[ $(ls -A "$old") == index.json && -f $old/index.json && ! -L $old/index.json && $(stat -c %u "$old/index.json") == "$uid" && $(stat -c %s "$old/index.json") -le 16 ]] &&
            jq -e '. == [] or . == {}' "$old/index.json" >/dev/null || { error '原 USB 下载目录非空，请确认下载已完成并整理后重试。'; return 1; }
        if [[ ! -e $cache/index.json && ! -L $cache/index.json ]]; then
            install -o "$uid" -g 1078 -m 0660 "$old/index.json" "$cache/index.json"
        fi
        [[ ! -L $cache/index.json && -f $cache/index.json ]] && cmp -s "$old/index.json" "$cache/index.json" || { error '临时区索引不一致，拒绝覆盖。'; return 1; }
        rm -- "$old/index.json"
    fi
}

change_layer() {
    local base=$1 private=$2 file=$BASE/$n/.env tmp files image
    image=$(setting "$n" REDROID_IMAGE)
    [[ $(docker image inspect -f '{{.Id}}' "$image") == "$(docker inspect -f '{{.Image}}' "$n")" ]] || { error '本地镜像已变化，请先核对镜像。'; return 1; }
    if [[ -n $base && $n == "xiaozhu-Android$version" ]]; then prepare_download; fi
    tmp=$(mktemp "$BASE/$n/.storage.XXXXXXXX")
    files=$(setting "$n" COMPOSE_FILE); files=${files%:$T/compose.download.yaml}; files=${files%:$T/compose.game.yaml}
    awk '!/^(COMPOSE_FILE|GAME_BASE|GAME_STATE|GAME_PROFILE|GAME_DOWNLOAD)=/' "$file" > "$tmp"
    if [[ -n $base ]]; then
        files+=":$T/compose.game.yaml"
        printf 'GAME_BASE=%s\nGAME_STATE=%s\nGAME_PROFILE=%s/profile\n' "$base" "$private" "$pool" >> "$tmp"
        if [[ $n == "xiaozhu-Android$version" ]]; then
            files+=":$T/compose.download.yaml"
            printf 'GAME_DOWNLOAD=%s/%s/HGDownload\n' "$BASE" "$n" >> "$tmp"
        fi
    fi
    printf 'COMPOSE_FILE=%s\n' "$files" >> "$tmp"
    if ! docker compose --env-file "$tmp" -p "${n,,}" config -q; then rm -f -- "$tmp"; return 1; fi
    if docker compose --env-file "$tmp" -p "${n,,}" up --no-start --pull never --no-build android && mv -T "$tmp" "$file"; then
        printf '已切换 %s，保持停机。启动后请使用文件验收。\n' "$n"
    else
        rm -f -- "$tmp"
        compose "$n" up --no-start --pull never --no-build android || error '容器恢复失败，原配置仍在，请检查后手动重建。'
        return 1
    fi
}

publish_game() {
    export BASE T n version uid pkg pool changes current state data download
    export -f select_layer valid_layer change_layer prepare_download setting error compose
    unshare -m --propagation private "$python" -B "$T/game_update.py" "$version-$(date -u +%Y%m%dT%H%M%S)"
}
