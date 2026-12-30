"""受管安卓停机期间的游戏程序去重、写层回收和公共池删除。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import publish_app as app


PKG = 'com.hypergryph.arknights'
TAG = re.compile(r'(?:seed|(?:12|16)-[0-9]{8}T[0-9]{6})')


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def checked(path, directory=True):
    require(path.resolve(strict=True) == path and (path.is_dir() if directory else path.is_file()),
            f'路径含链接或类型错误：{path}')
    return path


def same(left, right):
    # 机械盘分两次顺序读，避免在两个大文件之间反复寻道。
    if left.samefile(right):
        return True
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open('rb') as a, right.open('rb') as b:
        return hashlib.file_digest(a, 'sha256').digest() == hashlib.file_digest(b, 'sha256').digest()


def docker(*args):
    return subprocess.check_output(['docker', *args], text=True, timeout=300).strip()


def delete(manager, pool, tag):
    require(pool.name == PKG and pool.parent.name == 'game-resources', '非受管游戏目录')
    require(tag == 'all' or TAG.fullmatch(tag), '版本名不合法')
    target = checked(pool if tag == 'all' else pool / 'releases' / tag)
    if tag != 'all':
        checked(target / 'complete', False)
        remaining = [p for p in target.parent.iterdir() if p != target and TAG.fullmatch(p.name)
                     and (p / 'complete').is_file()]
        require(remaining, '这是最后一个版本，请改用删除整个游戏')
    for env in manager.glob('*/.env'):
        for line in checked(env, False).read_text().splitlines():
            if line.startswith(('GAME_BASE=', 'GAME_PROFILE=')):
                path = Path(line.split('=', 1)[1]).resolve()
                require(not app._overlap(target, path), f'{env.parent.name} 仍在引用目标，请先切换或解除共享')
    ids = docker('ps', '-aq').split()
    if ids:
        for row in docker('inspect', '-f', '{{json .Mounts}}', *ids).splitlines():
            for mount in json.loads(row) or []:
                if mount.get('Source'):
                    source = Path(mount['Source']).resolve()
                    require(not app._overlap(target, source), f'仍有容器配置挂载 {source}')
    app._check_unmounted(target)
    require(not any(str(target) in line for line in Path('/proc/self/mountinfo').read_text().splitlines()),
            '宿主机仍有挂载引用目标')
    print(f'正在删除已核对无引用的公共目录：{target}', flush=True)
    shutil.rmtree(target)


def installed(data):
    # 只接受 PM 标准随机安装目录；存在残留或并行安装时不猜测活动路径。
    root = checked(data / 'app')
    matches = list(root.glob(f'~~*/{PKG}-*'))
    require(len(matches) == 1, '没有唯一的游戏安装目录，请先在安卓中完成安装或升级')
    code = checked(matches[0])
    paths = ['/data/' + str(p.relative_to(data)) for p in code.glob('*.apk')]
    require(paths, '游戏安装包缺失')
    base, splits, libs, identities = app._collect_package(data, PKG, paths)
    app._verify_manifests(code, PKG, base, splits)
    result = {}
    for relative in [base, *splits, *libs]:
        item = checked(data.joinpath(*relative), False)
        info = item.stat()
        require(app._identity(info) == identities[relative] and info.st_uid in (0, 1000)
                and not info.st_mode & 0o022, f'安装文件归属或权限异常：{item}')
        result[item.relative_to(code)] = item
    return result


def relink(src, dst):
    if src.samefile(dst):
        return 0
    size = dst.stat().st_size
    # 临时链接不能放进安卓正在扫描的包目录；此时实例必须已停机。
    with tempfile.TemporaryDirectory(dir=dst.parent) as tmp:
        link = Path(tmp) / 'program'
        os.link(src, link)
        os.replace(link, dst)
    return size


def share_program(pool, data, version, publish):
    files = installed(data)
    packages = app._ensure_dir(pool, 'packages')
    target = packages / version
    other = packages / ('16' if version == '12' else '12')
    if publish:
        signers = app._package_signers(files[Path('base.apk')].parent, '本机游戏')
    for folder in (target, other):
        if os.path.lexists(folder):
            checked(folder)
            app._check_unmounted(folder)
            if publish:
                require(app._package_signers(folder, '共享游戏') == signers,
                        '游戏签名证书与共享池不一致')
    if target.exists() and {p.relative_to(target) for p in target.rglob('*') if not p.is_dir()} == set(files):
        if all(local.samefile(checked(target / name, False)) and not local.stat().st_mode & 0o222
               and local.stat().st_uid == 0 for name, local in files.items()):
            print('游戏程序已全部共享，无需重新写入。')
            return
    if not publish:
        checked(target)
        require({p.relative_to(target) for p in target.rglob('*') if not p.is_dir()} == set(files),
                '本机与池内的分包或库列表不同，请先同步 APK')
    elif target.exists():
        old = app._apk_manifest(checked(target / 'base.apk', False), 'base.apk')
        new = app._apk_manifest(files[Path('base.apk')], 'base.apk')
        require(new['version_code'] >= old['version_code'], '不允许向公共池发布低版本 APK')

    reused = imported = freed = 0
    with tempfile.TemporaryDirectory(prefix='.program-', dir=packages) as scratch:
        stage = Path(scratch) / 'new'
        stage.mkdir()
        for name, local in files.items():
            file = stage / name
            file.parent.mkdir(parents=True, exist_ok=True)
            for folder in ((target, other) if publish else (target,)):
                candidate = folder / name
                if os.path.lexists(candidate) and same(checked(candidate, False), local):
                    require(candidate.stat().st_uid == 0 and not candidate.stat().st_mode & 0o222,
                            f'共享程序不是只读文件：{candidate}')
                    os.link(candidate, file)
                    reused += file.stat().st_size
                    break
            else:
                require(publish, f'{name} 与公共程序不同，请先通过安卓包管理器更新')
                require(local.stat().st_nlink == 1, f'拒绝导入来源不明的多链接文件：{name}')
                os.link(local, file)
                imported += file.stat().st_size
        if publish:
            # Android 更新使用新的随机安装目录。只共用只读程序，不共用 oat、UID 或数据。
            for name in files:
                file = stage / name
                if file.stat().st_uid != 0 or file.stat().st_mode & 0o222:
                    os.chown(file, 0, 0)
                    os.chmod(file, 0o555 if file.suffix == '.so' else 0o444)
            if target.exists():
                app._rename_exchange(stage, target)
            else:
                app._rename_noreplace(stage, target)
            app._fsync_dir(packages)
        for name, local in files.items():
            freed += relink(target / name, local)
    print(f'程序共享完成：复用 {reused} 字节，就地纳入 {imported} 字节，替换本机副本 {freed} 字节。')


def install(pool, data, version, name):
    folder = checked(pool / 'packages' / version)
    apks = [checked(folder / 'base.apk', False)] + sorted(p for p in folder.glob('*.apk') if p.name != 'base.apk')
    if docker('exec', name, 'getprop', 'sys.boot_completed') != '1':
        raise ValueError('安卓尚未就绪')
    if f'package:{PKG}' in docker('exec', name, 'pm', 'list', 'packages', PKG).splitlines():
        local = installed(data)
        if ({p.relative_to(folder) for p in folder.rglob('*') if not p.is_dir()} == set(local)
                and all(same(checked(folder / k, False), v) for k, v in local.items())):
            print('本机游戏已与池内程序一致，跳过重复安装。')
            return
    tmp = checked(data / 'local' / 'tmp')
    with tempfile.TemporaryDirectory(prefix='redroid-install-', dir=tmp) as work:
        stage = Path(work)
        args = []
        for apk in apks:
            require(app.SAFE_PART.fullmatch(apk.name), '不合法的分包名')
            os.link(checked(apk, False), stage / apk.name)
            args.append('/data/local/tmp/' + stage.name + '/' + apk.name)
        stage.chmod(0o755)
        # 不手改包登记，不绕过 Android 的签名和版本校验。
        result = docker('exec', name, 'pm', 'install', '-r', '--user', '0', '--pkg', PKG, *args)
        require('Success' in result.splitlines(), f'安卓安装失败：{result}')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['delete', 'publish', 'link', 'install', 'check'])
    parser.add_argument('manager', type=Path)
    parser.add_argument('root', type=Path)
    parser.add_argument('value')
    args = parser.parse_args()
    pool = checked(args.root / 'game-resources' / PKG)
    if args.action == 'delete':
        delete(args.manager, pool, args.value)
        return
    name = args.value
    require(re.fullmatch(r'[a-zA-Z0-9-]+-Android(12|16)', name), '实例名无效')
    version = name.rsplit('Android', 1)[1]
    data = checked(args.root / name / 'data')
    app._instance_config(args.manager, name, version, data)
    state = docker('inspect', '-f', '{{.State.Status}}', name)
    if args.action == 'check':
        files = installed(data)
        target = checked(pool / 'packages' / version)
        paths = app._pm_paths(name, PKG)
        require(set(paths) == {'/data/' + str(p.relative_to(data)) for p in files.values() if p.suffix == '.apk'},
                '包管理器返回的程序与安装目录不一致')
        for relative, local in files.items():
            require(local.samefile(checked(target / relative, False)) and not local.stat().st_mode & 0o222,
                    f'{relative} 未共享或可写，请核对安装版本并停机合并')
        print(f'已核对 {len(files)} 个只读 APK 和原生库，主包 inode：{files[Path("base.apk")].stat().st_ino}')
        return
    if args.action == 'install':
        require(state == 'running', '请先开机后安装共享 APK')
        install(pool, data, version, name)
        return
    require(state in ('created', 'exited'), '请先停机再共享程序')
    if args.action == 'publish':
        require(name == f'xiaozhu-Android{version}', '只有指定更新机可发布游戏程序')
    listing = checked(data / 'system' / 'packages.list', False).read_text().splitlines()
    uid = checked(data / 'data' / PKG).stat().st_uid
    require(any(line.split()[:2] == [PKG, str(uid)] for line in listing) and 10000 <= uid < 20000,
            '游戏未登记或个人目录 UID 不匹配')
    share_program(pool, data, version, args.action == 'publish')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, app.PublishError, subprocess.SubprocessError) as exc:
        sys.exit(f'游戏池操作失败：{exc}。请核对实例、程序版本及磁盘后重试。')
