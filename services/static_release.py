"""发布一份带内容版本的公共资源树，保留 ES 模块和 CSS 的相对路径。"""
import hashlib
from pathlib import Path
import shutil
import tempfile


def publish_assets(folder):
    root = Path(folder)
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
    version = digest.hexdigest()[:24]
    releases = root / 'releases'
    target = releases / version
    if not target.is_dir():
        releases.mkdir(exist_ok=True)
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
    return version, frozenset(files)
