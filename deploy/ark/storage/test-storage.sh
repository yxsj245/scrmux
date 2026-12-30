#!/usr/bin/env bash
# 在板端虚拟环境下运行；临时挂载在独立命名空间，不访问正式实例目录。
set -euo pipefail
T=$(dirname -- "$(realpath -- "$0")")
BASE=$(mktemp -d)
[[ $BASE == /tmp/tmp.* && $(realpath -e "$BASE") == "$BASE" ]]
trap 'rm -rf --one-file-system -- "$BASE"' EXIT
DATA_ROOT=$BASE/data
source "$T/storage.sh"
python=${1:?请提供板端虚拟环境解释器}
version=12; n=xiaozhu-Android12; uid=10071
changes=$DATA_ROOT/$n/game-changes/$pkg
state=$changes/seed; current=$pool/releases/seed/Bundles
mkdir -p "$state/upper/audio" "$state/work" "$current/audio"
"$python" -B - "$current" "$state/upper" <<'PY'
import hashlib,json,sys
from pathlib import Path
base,upper=map(Path,sys.argv[1:])
entries=[]
for name,data in [('audio/file.ab',b'new'),('main.idx',b'index')]:
    (base/name).write_bytes(b'old' if name.endswith('.ab') else data)
    entries.append(dict(name=name,md5=hashlib.md5(data).hexdigest(),hash='test',abSize=len(data)))
(upper/'audio/file.ab').write_bytes(b'new')
(upper/'account.txt').write_bytes(b'private')
for f in ['hot_update_list.json','persistent_res_list.json']:
    (upper/f).write_text(json.dumps(dict(manifestName='main.idx',manifestVersion=1,versionId='test',packInfos=[],abInfos=entries)))
PY
valid_layer "$current" "$state" && exit 1
publish_game
published=("$pool"/releases/12-*/Bundles)
[[ -e ${published[0]%/Bundles}/complete && ! -e ${published[0]}/account.txt ]]
cmp "$state/upper/audio/file.ab" "${published[0]}/audio/file.ab"
cmp "$current/main.idx" "${published[0]}/main.idx"
tag=${published[0]%/Bundles}; tag=${tag##*/}
mkdir -p "$changes/$tag/upper" "$changes/$tag/work"
valid_layer "${published[0]}" "$changes/$tag"
if valid_layer "${published[0]}" "$state"; then exit 1; fi
version=16
if valid_layer "${published[0]}" "$changes/$tag"; then exit 1; fi
printf '停机合并发布、排除个人文件及版本隔离通过。\n'
