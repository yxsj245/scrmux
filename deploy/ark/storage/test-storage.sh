#!/usr/bin/env bash
# 在板端虚拟环境下运行；临时挂载在独立命名空间，不访问正式实例目录。
set -euo pipefail
T=$(dirname -- "$(realpath -- "$0")")
BASE=$(mktemp -d)
[[ $BASE == "${TMPDIR:-/tmp}"/tmp.* && $(realpath -e "$BASE") == "$BASE" ]]
trap 'rm -rf --one-file-system -- "$BASE"' EXIT
DATA_ROOT=$BASE/data
source "$T/storage.sh"
python=${1:?请提供板端虚拟环境解释器}
version=12; n=xiaozhu-Android12; uid=10071
data=$DATA_ROOT/$n/data
changes=$DATA_ROOT/$n/game-changes/$pkg
state=$changes/seed; current=$pool/releases/seed/Bundles
cache=$data/media/0/Android/data/$pkg/files/HGGameUpdate/HGDownload
mkdir -p "$state/upper/audio" "$state/work" "$current/audio" "$cache" "$BASE/$n"
chown "$uid" "$state/upper" "$cache" "$cache/../.." "$cache/../../.."
touch "$cache/download.tmp" "${current%/Bundles}/complete" "$BASE/$n/.env"
printf '[]' > "$cache/index.json"
setting() { :; }; error() { echo "$1" >&2; return 1; }; compose() { :; }
change_layer() { printf 'GAME_BASE=%s\n' "$1" > "$BASE/$n/.env"; }
"$python" -B - "$current" "$state/upper" "${PROBE_SIZE:-0}" <<'PY'
import hashlib,json,sys,os
from pathlib import Path
base,upper=map(Path,sys.argv[1:3])
entries=[]
for name,data in [('audio/file.ab',b'new'),('main.idx',b'index')]:
    (base/name).write_bytes(b'old' if name.endswith('.ab') else data)
    entries.append(dict(name=name,md5=hashlib.md5(data).hexdigest(),hash='test',abSize=len(data)))
(upper/'audio/file.ab').write_bytes(b'new')
(base/'patch.ab').write_bytes(b'old')
entries.append(dict(name='patch.ab',md5=hashlib.md5(b'new').hexdigest(),hash='test',abSize=3))
size=int(sys.argv[3])
if size:
    # 预留真实磁盘区段，不为测试主动写满整份更新。
    with (upper/'audio/file.ab').open('w+b') as file:
        os.posix_fallocate(file.fileno(), 0, size)
        file.write(b'new')
        file.seek(0)
        entries[0].update(abSize=size,md5=hashlib.file_digest(file,'md5').hexdigest())
(upper/'account.txt').write_bytes(b'private')
for f in ['hot_update_list.json','persistent_res_list.json']:
    (upper/f).write_text(json.dumps(dict(manifestName='main.idx',manifestVersion=1,versionId='test',packInfos=[],abInfos=entries)))
    (base/f).write_text('{}')
PY
mkdir "$BASE/view"
unshare -m --propagation private bash -euc '
    mount -t overlay -o "lowerdir=$1,upperdir=$2/upper,workdir=$2/work" overlay "$3"
    printf new > "$3/patch.ab"
    umount "$3"
' _ "$current" "$state" "$BASE/view"
patched=$(stat -c '%d:%i' "$state/upper/patch.ab")
valid_layer "$current" "$state"
before=$(stat -c '%d:%i' "$state/upper/audio/file.ab")
old=$(stat -c '%d:%i:%a' "$current/main.idx")
if [[ -n ${PROBE_SIZE:-} ]]; then
    statfile=/sys/dev/block/$(findmnt -rn -T "$state" -o MAJ:MIN | tail -1)/stat
    sync -f "$state"; start=$(awk '{print $7}' "$statfile")
fi
publish_game
if [[ -n ${PROBE_SIZE:-} ]]; then
    sync -f "$state"; stop=$(awk '{print $7}' "$statfile")
    printf '发布期间整个分区新增写入 %s 字节，含文件系统元数据和其它进程写入。\n' "$(((stop-start)*512))"
fi
published=("$pool"/releases/12-*/Bundles)
[[ -e ${published[0]%/Bundles}/complete && ! -e ${published[0]}/account.txt ]]
[[ ! -e $state/upper/audio/file.ab && -f $state/upper/account.txt && ! -e $cache/download.tmp ]]
[[ $(stat -c '%d:%i' "${published[0]}/audio/file.ab") == "$before" ]]
[[ $(stat -c '%d:%i:%a' "${published[0]}/main.idx") == "$old" ]]
[[ $(stat -c '%h' "${published[0]}/audio/file.ab") == 1 ]]
[[ $(stat -c '%d:%i' "${published[0]}/patch.ab") == "$patched" && ! -e $state/upper/patch.ab ]]
"$python" -B -c 'import os,sys; assert "trusted.overlay.origin" not in os.listxattr(sys.argv[1])' "${published[0]}/patch.ab"
tag=${published[0]%/Bundles}; tag=${tag##*/}
valid_layer "${published[0]}" "$changes/$tag"
if valid_layer "${published[0]}" "$state"; then exit 1; fi
prior=$state; state=$changes/$tag; current=${published[0]}
cp "$current/main.idx" "$state/upper/main.idx"
chown "$uid" "$state/upper/main.idx"
unshare -m --propagation private "$python" -B "$T/game_update.py" 12-20000101T000000
[[ ! -e $state/upper/main.idx && ! -e $pool/releases/12-20000101T000000 ]]
state=$prior
version=16
if valid_layer "${published[0]}" "$changes/$tag"; then exit 1; fi
printf '停机合并发布、排除个人文件及版本隔离通过。\n'
