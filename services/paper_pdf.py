"""只在短生命周期的子进程里解析用户 PDF，不向解析器传递站点配置或数据库连接。"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import BoundedSemaphore

MAX_BYTES = 20 * 1024 * 1024
MAX_PAGES = 200
_slots = BoundedSemaphore(2)


class InvalidPaper(ValueError):
    pass


class PaperTooLarge(InvalidPaper):
    pass


def _worker_python():
    """uWSGI 嵌入 Python 时 sys.executable 可能是 uwsgi，改用当前环境内的解释器。"""
    if sys.executable and Path(sys.executable).name.lower().startswith(('python', 'pypy')):
        return sys.executable
    # 不解析解释器软链接，确保启动的子进程仍然加载当前虚拟环境中的 pikepdf。
    directory = Path(sys.prefix) / ('Scripts' if os.name == 'nt' else 'bin')
    for name in ('python.exe',) if os.name == 'nt' else ('python', 'python3'):
        binary = directory / name
        if binary.is_file() and os.access(binary, os.X_OK):
            return str(binary)
    raise RuntimeError('当前环境缺少可执行的 Python 解释器')


def prepare_pdf(stream):
    """先限制输入，再用独立进程校验、清理并重写，失败时绝不回退到原文件。"""
    if not _slots.acquire(timeout=2):
        raise RuntimeError('PDF 处理繁忙')
    try:
        return _prepare(stream)
    finally:
        _slots.release()


def _prepare(stream):
    raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise PaperTooLarge('试卷不能超过 20 MB。')
    if not raw.startswith(b'%PDF-') or b'%%EOF' not in raw[-1024:]:
        raise InvalidPaper('文件不是完整的 PDF，请重新导出后再上传。')
    # 不把服务器环境中的凭据传给子进程。Windows 需要 SystemRoot 才能加载系统库。
    env = {key: os.environ[key] for key in ('SystemRoot', 'TEMP', 'TMP') if key in os.environ}
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            [_worker_python(), '-I', str(Path(__file__).resolve())], env=env,
            input=raw, stdout=output, stderr=subprocess.DEVNULL, timeout=12,
        )
        if result.returncode == 2:
            raise InvalidPaper('请上传未加密、无脚本或嵌入附件的普通 PDF，可先打印为 PDF。')
        if result.returncode == 3:
            raise InvalidPaper(f'试卷应包含 1 至 {MAX_PAGES} 页。')
        if result.returncode == 4:
            raise InvalidPaper('文件损坏或格式不支持，请重新导出为 PDF。')
        if result.returncode:
            raise RuntimeError(f'PDF 处理进程退出，状态 {result.returncode}')
        if output.tell() > MAX_BYTES:
            raise PaperTooLarge('处理后的 PDF 超过 20 MB，请压缩后再上传。')
        output.seek(0)
        data = output.read(MAX_BYTES + 1)
    if not data.startswith(b'%PDF-') or not data.rstrip().endswith(b'%%EOF'):
        raise RuntimeError('PDF 处理结果不完整')
    return data


def _rewrite_pdf():
    if sys.platform == 'linux':
        import resource
        # 约束异常压缩文档的资源占用；父进程另有跨平台超时。
        for kind, limit in ((resource.RLIMIT_AS, 512 * 1024 * 1024),
                            (resource.RLIMIT_CPU, 8), (resource.RLIMIT_FSIZE, MAX_BYTES * 2)):
            _, hard = resource.getrlimit(kind)
            resource.setrlimit(kind, (limit if hard < 0 else min(limit, hard), hard))

    import io
    import pikepdf
    from pikepdf.sanitize import Sanitizer

    try:
        with pikepdf.open(io.BytesIO(sys.stdin.buffer.read(MAX_BYTES + 1)), attempt_recovery=False) as pdf:
            if pdf.is_encrypted or pdf.attachments or '/XFA' in pdf.Root.get('/AcroForm', {}):
                return 2
            if not 1 <= len(pdf.pages) <= MAX_PAGES:
                return 3
            # 检查解析后的字典（包括对象流和直接嵌套的动作），不对原始二进制做关键词匹配。
            for page in pdf.pages:
                # /T 在普通批注中表示作者，在表单控件中是字段名，不能一概移除。
                for annotation in page.obj.get('/Annots', []):
                    if annotation.get('/Subtype') != pikepdf.Name.Widget and '/T' in annotation:
                        del annotation['/T']
            for obj in pdf.objects:
                if _unsafe_object(obj, pikepdf):
                    return 2
            for key in ('/Info', '/ID'):
                if key in pdf.trailer:
                    del pdf.trailer[key]
            (Sanitizer().remove_javascript().remove_external_access().remove_attachments()
             .remove_multimedia().remove_collection().remove_thumbnails().remove_web_capture()
             .remove_private_app_data().apply(pdf))
            pdf.save(sys.stdout.buffer, deterministic_id=True, fix_metadata_version=False)
    except pikepdf.PasswordError:
        return 2
    except (pikepdf.PdfError, ValueError, TypeError, KeyError, AttributeError, RuntimeError, RecursionError):
        return 4
    return 0


def _unsafe_object(obj, pdf):
    if isinstance(obj, (pdf.Dictionary, pdf.Stream)):
        if any(key in obj for key in ('/JS', '/JavaScript', '/EmbeddedFiles', '/EF', '/RichMediaContent')):
            return True
        if obj.get('/S') in (pdf.Name.JavaScript, pdf.Name.Launch) or obj.get('/Type') == pdf.Name.EmbeddedFile:
            return True
        for key in ('/Metadata', '/PieceInfo'):
            if key in obj:
                del obj[key]
        children = (value for _, value in obj.items())
    elif isinstance(obj, pdf.Array):
        children = iter(obj)
    else:
        return False
    # 间接对象由 pdf.objects 遍历，避免父子引用循环。
    return any(not getattr(item, 'is_indirect', False) and _unsafe_object(item, pdf)
               for item in children)


if __name__ == '__main__':
    sys.exit(_rewrite_pdf())
