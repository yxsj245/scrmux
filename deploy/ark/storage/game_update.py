"""在管理锁、实例锁和私有挂载命名空间中发布停机更新机的资源。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from game_pool import PKG, TAG, checked, require, same
import publish_app as app
import snapshot


def clean_downloads(data, uid):
    cache = data / 'media/0/Android/data' / PKG / 'files/HGGameUpdate/HGDownload'
    if os.environ.get('download'):
        instance = data.parent.name
        require(instance in ('xiaozhu-Android12', 'xiaozhu-Android16'), '普通手机不能清理更新机临时区')
        cache = Path(os.environ['BASE']) / instance / 'HGDownload'
        require(str(cache) == os.environ['download'] and checked(cache).stat().st_dev == Path('/').stat().st_dev,
                '更新机下载目录不在指定的 eMMC 临时区')
    if not os.path.lexists(cache):
        return
    checked(cache)
    require(cache.stat().st_uid == uid, '下载缓存归属异常，未清理')
    app._check_unmounted(cache)
    index = cache / 'index.json'
    if (not os.path.lexists(index) or checked(index, False).stat().st_size > 4096
            or index.read_bytes().strip() not in (b'[]', b'{}')):
        print('未确认下载任务已结束，保留下载缓存；完成游戏更新后再发布。')
        return
    for child in cache.iterdir():
        if child == index:
            continue
        if child.is_symlink() or child.is_file():
            child.unlink()
        elif child.is_dir():
            shutil.rmtree(child)


def clean_matches(upper, base, names=None, active=False):
    # 仅清理共享白名单内、逐文件证实相同的副本。不能直接删除整个 upper。
    if names is None:
        names = [str(p.relative_to(upper)) for p in upper.rglob('*')
                 if not p.is_symlink() and p.is_file() and
                 (p.name in (snapshot.HOT_NAME, snapshot.PERSISTENT_NAME) or p.name.endswith(snapshot.ALLOWED))]
    removed = 0
    for name in names:
        snapshot._safe_parts(name)
        src, dst = upper / name, base / name
        if not dst.is_file() or not os.path.lexists(src):
            continue
        if active:
            # 不透明目录下移除 upper 会隐藏同名 lower，不能按普通重复副本处理。
            if any('trusted.overlay.opaque' in os.listxattr(parent)
                   for parent in src.parents if parent == upper or upper in parent.parents):
                continue
        if same(checked(src, False), checked(dst, False)):
            src.unlink()
            removed += 1
    print(f'已清理写层中 {removed} 个已进入共享池的文件。')


def finalize(dest, data, uid):
    plan = json.loads(checked(dest / '.pending', False).read_text())
    require(TAG.fullmatch(plan['from']), '待清理的旧写层版本无效')
    upper = checked(data.parent / 'game-changes' / PKG / plan['from'] / 'upper')
    base = checked(dest / 'Bundles')
    require(upper.stat().st_uid == uid, '旧写层 UID 发生变化，未执行清理')
    clean_matches(upper, base, plan['cleanup'])
    # 只处理新目录和已脱离私人写层的文件，绝不能递归改动旧版本共享 inode。
    paths = [Path(root) for root, _, _ in os.walk(base)]
    for name in plan['linked']:
        snapshot._safe_parts(name)
        path = checked(base / name, False)
        require(path.stat().st_nlink == 1, f'资源仍存在外部硬链接：{name}')
        if 'trusted.overlay.origin' in os.listxattr(path):
            os.removexattr(path, 'trusted.overlay.origin')
        os.chown(path, 0, 0)
        path.chmod(0o644)
        paths.append(path)
    for start in range(0, len(paths), 128):
        subprocess.run(['setfacl', '-b', '-m', f'u:{uid}:rwX', '--', *paths[start:start+128]], check=True)
    app._fsync_dir(base)
    os.replace(dest / '.pending', dest / 'complete')
    app._fsync_dir(dest)
    print(f'已切换到 {dest.name}：复用 {plan["reused"]} 字节，就地纳入 {plan["promoted"]} 字节，未复制资源正文。')
    clean_downloads(data, uid)


def confirm_shrink(view, lower):
    # 可选资源被游戏本机回收时，热清单不变，但持久清单可能只剩旧版的子集。
    if not same(checked(view / snapshot.HOT_NAME, False), checked(lower / snapshot.HOT_NAME, False)):
        return True
    def entries(root):
        fd = snapshot._open_root(root)
        try:
            return snapshot._read_manifest(root, fd, snapshot.PERSISTENT_NAME)[1]
        finally:
            if fd is not None:
                os.close(fd)
    old, new = entries(lower), entries(view)
    if new.keys() < old.keys():
        print(f'热清单未变，但本机少了 {len(old) - len(new)} 项，可能只是清理了可选资源。')
        try:
            return input('仍要发布缩减版本？[y/N] ').strip().lower() == 'y'
        except EOFError:
            return False
    return True


def publish(lower, upper, dest, data, uid):
    require(not dest.exists(), '同名目标已存在')
    dest.mkdir(mode=0o700)
    switched = False
    try:
        with tempfile.TemporaryDirectory() as view:
            opts = f'ro,nodev,nosuid,noexec,lowerdir={upper}:{lower}'
            subprocess.run(['mount', '-t', 'overlay', '-o', opts, 'overlay', view], check=True)
            try:
                if not confirm_shrink(Path(view), lower):
                    print('已取消资源发布，未切换或清理写层。')
                    return
                plan = snapshot.incremental(view, lower, upper, dest / 'Bundles', uid)
            finally:
                subprocess.run(['umount', view], check=True)
        if plan['unchanged']:
            clean_matches(upper, lower, plan['cleanup'], active=True)
            clean_downloads(data, uid)
            print('资源和清单没有变化，未生成新版本。')
            return
        checked(dest / 'Bundles/audio')
        plan['from'] = lower.parent.name
        with (dest / '.pending').open('x') as file:
            json.dump(plan, file)
            file.flush()
            os.fsync(file.fileno())
        app._fsync_dir(dest)
        # 先停机重建并切换到空写层。切换失败时只撤销新链接，旧写层不变。
        subprocess.run(['bash', '-euo', 'pipefail', '-c', 'select_layer "$1"', '_', dest.name], check=True)
        switched = True
        finalize(dest, data, uid)
    finally:
        if not switched:
            # 避免在子进程已提交配置、父进程收到中断时误删被引用的目录。
            env = Path(os.environ['BASE']) / os.environ['n'] / '.env'
            if f'GAME_BASE={dest}/Bundles' not in env.read_text().splitlines():
                shutil.rmtree(dest)


def main():
    if sys.argv[1] == 'clean':
        base = checked(Path(sys.argv[2]))
        for path in sys.argv[3:]:
            if path:
                clean_matches(checked(Path(path)), base, active=(path == sys.argv[3]))
        return
    require(TAG.fullmatch(sys.argv[1]) and sys.argv[1] != 'seed', '发布目标名无效')
    lower, upper, data = (checked(Path(os.environ[key])) for key in ('current', 'state', 'data'))
    upper = checked(upper / 'upper')
    uid = int(os.environ['uid'])
    require(upper.stat().st_uid == uid, '写层不属于当前游戏用户')
    if (lower.parent / '.pending').exists():
        finalize(lower.parent, data, uid)
    else:
        require((lower.parent / 'complete').is_file(), '公共版本未完整发布')
        if not any(upper.iterdir()):
            clean_downloads(data, uid)
            print('写层为空，无需发布或重写公共资源。')
            return
        publish(lower, upper, lower.parent.parent / sys.argv[1], data, uid)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, app.PublishError, snapshot.SnapshotError, subprocess.SubprocessError) as exc:
        sys.exit(f'资源发布未完成：{exc}。请保持更新机停机，核对后重试发布。')
