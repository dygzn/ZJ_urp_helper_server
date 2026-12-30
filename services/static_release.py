"""发布一份带内容版本的公共资源树，保留 ES 模块和 CSS 的相对路径。"""
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import time


def _snapshot(root):
    files = {}
    for name in ('css', 'js', 'icons', 'images'):
        base = root / name
        if base.is_symlink():
            continue
        for path in base.rglob('*'):
            if (path.suffix in {'.css', '.js', '.svg', '.png', '.jpg', '.webp'}
                    and not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(base.resolve())):
                files[path.relative_to(root).as_posix()] = path.read_bytes()

    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode() + b'\0' + hashlib.sha256(files[name]).digest())
    return digest.hexdigest()[:24], files


def publish_assets(folder):
    root = Path(folder)
    version, files = _snapshot(root)
    releases = root / 'releases'
    target = releases / version
    if not files:
        raise OSError('待发布的静态资源为空')
    if releases.is_symlink() or target.is_symlink():
        raise OSError('静态版本目录不能是符号链接')
    if not target.is_dir():
        try:
            releases.mkdir()
        except FileExistsError:
            if releases.is_symlink() or not releases.is_dir():
                raise
        else:
            # 预建的目录可能依赖组写权限及 setgid，不能在发布时覆盖。
            releases.chmod(0o755)
        stage = Path(tempfile.mkdtemp(dir=releases))
        try:
            for name, content in files.items():
                path = stage / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                path.chmod(0o644)
            for child in stage.rglob('*'):
                if child.is_dir():
                    child.chmod(0o755)
            stage.chmod(0o755)
            try:
                stage.rename(target)
            except OSError:
                # 同一版本由另一个启动中的进程抢先原子发布。
                if not target.is_dir():
                    raise
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    # 旧目录和抢先发布的目录也必须与文件清单匹配。不可变地址不能原地修补，
    # 验证失败时由应用统一回退到未版本化的资源。
    if releases.is_symlink() or not _intact_release(target):
        raise OSError(f'静态版本 {version} 不完整')
    return version, frozenset(files)


def _intact_release(path):
    """验证内容哈希、额外文件和链接，供发布及清理共用。"""
    if path.is_symlink() or not path.is_dir():
        return False
    version, files = _snapshot(path)
    if not files or version != path.name:
        return False
    for entry in path.rglob('*'):
        if entry.is_symlink() or (not entry.is_dir() and entry.relative_to(path).as_posix() not in files):
            return False
    return True


def _verified_versions(root, backup, active_version, previous_version):
    """仅当新旧版本都有完整快照时确认交接。"""
    releases = root / 'releases'
    if not previous_version or backup.is_symlink() or not backup.is_dir():
        return None
    current = releases / _snapshot(root)[0]
    if active_version is not None and current.name != active_version:
        return None
    previous = releases / _snapshot(backup)[0]
    # 半份备份有可能恰好等于另一个历史版本，必须和停服前实际提供的版本核对。
    if previous.name != previous_version:
        return None
    if not _intact_release(current) or (previous != current and not _intact_release(previous)):
        return None
    return current, previous


def _pause_cleanup(marker, now):
    # 上一版本可能发布于几个月前，下一次健康发布也不能提前淘汰它。
    # 使用版本目录内的独立时间戳，回滚源码、切换进程后仍然有效。
    fd, path = tempfile.mkstemp(dir=marker.parent)
    try:
        os.close(fd)
        os.utime(path, (now, now))
        os.replace(path, marker)
    finally:
        Path(path).unlink(missing_ok=True)


def _record_handover(root, backup, *, active_version, previous_version):
    releases = root / 'releases'
    if root.is_symlink() or releases.is_symlink() or not releases.is_dir():
        return None
    now = time.time()
    marker = releases / '.unconfirmed-handover'
    try:
        versions = _verified_versions(root, backup, active_version, previous_version)
        if versions:
            # 即使全局暂停清理，新下线的版本仍需单独重新计时。
            _, previous = versions
            os.utime(previous, (now, now), follow_symlinks=False)
    except OSError:
        _pause_cleanup(marker, now)
        raise
    if not versions:
        _pause_cleanup(marker, now)
    return versions


def prepare_handover(folder, previous_folder, *, previous_version):
    """持有部署锁，覆盖源码前仅登记保护时间。即使部署中断或回滚也不删除版本。"""
    return bool(_record_handover(Path(folder), Path(previous_folder),
                                 active_version=previous_version, previous_version=previous_version))


def prune_assets(folder, previous_folder, *, active_version=None, previous_version=None):
    """仅在持有部署锁且新版健康检查通过后运行。旧站点备份只读。"""
    versions = _record_handover(Path(folder), Path(previous_folder),
                                active_version=active_version, previous_version=previous_version)
    if not versions:
        return []

    current, previous = versions
    releases = current.parent
    marker = releases / '.unconfirmed-handover'
    cutoff = time.time() - 7 * 86400
    if marker.is_symlink() or (marker.exists() and (not marker.is_file() or marker.stat().st_mtime >= cutoff)):
        return []
    older = sorted(
        ((path.stat().st_mtime, path) for path in releases.iterdir()
         if path not in (current, previous) and re.fullmatch('[0-9a-f]{24}', path.name)
         and not path.is_symlink() and path.is_dir()),
        reverse=True,
    )
    removed = []
    retained = 0
    for timestamp, path in older:
        # 已找到三个完整备选版本，仍在保留期内的其余目录无需逐一重读。
        if retained >= 3 and timestamp >= cutoff:
            continue
        if not _intact_release(path):
            continue
        if retained < 3:
            retained += 1
        elif timestamp < cutoff:
            shutil.rmtree(path)
            removed.append(path.name)
    return removed


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=prune_assets.__doc__)
    parser.add_argument('folder')
    parser.add_argument('previous_folder')
    parser.add_argument('active_version', nargs='?', default='')
    parser.add_argument('--previous-version')
    parser.add_argument('--prepare', action='store_true')
    args = parser.parse_args()
    if args.prepare:
        confirmed = prepare_handover(args.folder, args.previous_folder, previous_version=args.previous_version)
        print('已登记下线版本保护时间' if confirmed else '无法确认下线版本，暂停历史版本清理七天')
    else:
        removed = prune_assets(args.folder, args.previous_folder, active_version=args.active_version,
                               previous_version=args.previous_version)
        print(f'已清理 {len(removed)} 个过期静态版本')
