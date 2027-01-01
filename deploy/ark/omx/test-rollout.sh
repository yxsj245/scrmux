#!/usr/bin/env bash
# 局部自测：把 rollout.patch 应用到现有 manage.sh，只验证新建实例自动接入硬编。
# 只在临时目录运行，不调用 docker，不写板端。用法：test-rollout.sh <当前 manage.sh 路径>
set -uo pipefail
HERE=$(dirname -- "$(realpath -- "$0")")
current=${1:-${ARK_MANAGE_SH:-}}
[[ -f $current ]] || { printf '用法：%s 现有 manage.sh 路径（需已应用 storage 与 omx/manager.patch）\n' "$0" >&2; exit 2; }
W=$(mktemp -d) || exit 1
trap 'rm -rf -- "$W"' EXIT
cp -- "$current" "$W/manage.sh" && cd "$W" || exit 1
patch --fuzz=0 -p0 -i "$HERE/rollout.patch" manage.sh >/dev/null || { printf 'rollout.patch 未能以 --fuzz=0 应用。\n' >&2; exit 1; }
bash -n manage.sh || { printf '打补丁后 manage.sh 语法检查失败。\n' >&2; exit 1; }
printf '通过：补丁干净应用且语法正确。\n'
awk '/^if \[\[ \$\{1:-\} == status/ {exit} {print}' manage.sh > defs.sh
M=$W/manager
mkdir -p -- "$M/data" "$M/template/android12" "$M/stream/omx" && cp -- defs.sh "$M/defs.sh" || exit 1
printf 'DATA_ROOT=%s/data\nDATA_UUID=x\nGUARDED_RUNTIME=x\nSSH_HOST=192.0.2.1\nLUCKY_DEFAULT_BIND=172.28.0.1\nADB_FIRST_PORT=5555\nADB_LAST_PORT=5699\n' "$M" > "$M/storage.env" || exit 1
cat > "$M/checks.sh" <<'CHECKS'
#!/usr/bin/env bash
set -uo pipefail
source "$(dirname -- "$(realpath -- "$0")")/defs.sh"
fail=0
ok() { printf '  通过：%s\n' "$1"; }
bad() { printf '  未通过：%s\n' "$1" >&2; fail=1; }
same() { if [[ $2 == "$3" ]]; then ok "$1"; else bad "$1：实际 [$2]，应为 [$3]"; fi; }

# 外部边界打桩：磁盘、容器、镜像与交互输入；只考管理器写出的目录、环境变量和 COMPOSE_FILE。
ready_disk() { :; }
refresh_runtime() { :; }
ask_resources() { CPU_VAL=0; MEM_VAL=3g; }
ask_policy() { POLICY=local; BIND=''; KEY=''; }
next_port() { printf '5599\n'; }
validate_image() { :; }
start_instance() { printf '%s\n' "$1" > "$BASE/started"; }
docker() { [[ ${1:-} == container ]] && return 1; return 0; }
make_template() {
    mkdir -p -- "$1/compat" "$1/gpu" "$1/omx" || return 1
    printf 'REDROID_IMAGE=redroid.invalid/redroid:fixture\nCPU_LIMIT=0\nMEM_LIMIT=3g\n' > "$1/defaults.env"
    for f in compose.yaml compose.gpu.yaml compose.lucky.yaml; do printf 'services: {}\n' > "$1/$f"; done
    [[ $1 != "$T" ]] || printf 'services: {}\n' > "$1/compose.override.yaml"
    printf 'services:\n  android:\n    # %s\n' "$1" > "$1/omx/compose.omx.yaml"
    printf '<MediaCodecs/>\n' > "$1/omx/media_codecs_google_video.xml"
    printf 'fixture\n' > "$1/omx/libOmxCore.so"
}
make_template "$T" && make_template "$T/android12" || exit 1
if [[ ${OSTYPE:-} == msys* || ${OSTYPE:-} == cygwin* ]]; then
    modes=false; printf '  说明：Git Bash 的 umask 077 截断权限位，0644/0755 精确断言只在 Linux 板端生效。\n'
else
    modes=true
fi

for version in 16 12; do
    stem=probe$version
    out=$(printf '%s\n%s\n' "$stem" "$version" | create_instance 2>&1); rc=$?
    if [[ $rc != 0 ]]; then bad "Android $version 创建失败（退出码 $rc，输出 $out）"; continue; fi
    ok "Android $version 新实例创建成功并进入启动流程"
    n=$stem-Android$version
    same "Android $version 的 OMX_DIR 指向实例专属 omx" "$(setting "$n" OMX_DIR)" "$BASE/$n/omx"
    same "Android $version 的 OMX_SOCKET_DIR 指向 stream/omx" "$(setting "$n" OMX_SOCKET_DIR)" "$BASE/stream/omx"
    if [[ $version == 16 ]]; then d=$T; head=$T/compose.yaml:$T/compose.override.yaml:$T/compose.gpu.yaml
    else d=$T/android12; head=$T/android12/compose.yaml:$T/android12/compose.gpu.yaml; fi
    same "Android $version 的 COMPOSE_FILE 在 preload 前插入实例 omx 覆盖" "$(setting "$n" COMPOSE_FILE)" \
        "$head:$BASE/$n/omx/compose.omx.yaml:$T/compose.preload.yaml"
    check_ok=true; managed "$n" || check_ok=false
    $check_ok && ok "Android $version 仍为受管实例（COMPOSE_FILE 与 compose_file 一致）" || bad "Android $version 不再受管"
    for f in compose.omx.yaml media_codecs_google_video.xml libOmxCore.so; do
        cmp -s -- "$BASE/$n/omx/$f" "$d/omx/$f" && ok "Android $version 的 $f 是模板副本" || bad "Android $version 的 $f 与模板不一致"
    done
    if $modes; then
        same "Android $version 的实例 omx 目录权限" "$(stat -c %a -- "$BASE/$n/omx")" 755
        same "Android $version 的三件套权限" "$(stat -c %a -- "$BASE/$n/omx/libOmxCore.so")/$(stat -c %a -- "$BASE/$n/omx/media_codecs_google_video.xml")/$(stat -c %a -- "$BASE/$n/omx/compose.omx.yaml")" 644/644/644
    fi
done

mv -- "$T/omx/libOmxCore.so" "$BASE/hold.so"
out=$(printf 'blocked\n16\n' | create_instance 2>&1); rc=$?
mv -- "$BASE/hold.so" "$T/omx/libOmxCore.so"
[[ $rc != 0 && $out == *缺少硬编组件* && ! -e $BASE/blocked-Android16 ]] && ok '模板缺硬编组件时拒绝创建且不建目录' || bad "模板缺组件时行为不符（退出码 $rc，输出 $out）"
if ((fail)); then printf '存在未通过的断言。\n' >&2; exit 1; fi
printf '全部局部自测通过。\n'
CHECKS
bash "$M/checks.sh" "$HERE"
