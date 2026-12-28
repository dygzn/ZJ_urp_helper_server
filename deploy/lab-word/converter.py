"""One socket-activated, sandboxed LibreOffice conversion. No application imports."""
import io
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import zipfile

import olefile
from defusedxml import ElementTree

MAX_BYTES = 20 * 1024 * 1024
MAX_EXPANDED = 160 * 1024 * 1024
MAX_PARTS = 3000
FORMATS = {b'doc ': ('doc', 'MS Word 97'), b'docx': ('docx', 'Office Open XML Text')}
# Do not set DisableActiveContent: Writer imports even native Word equations as
# embedded Math objects. Macros and external links are controlled independently.
PROFILE = '''<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
  <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
  <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
</item>
</oor:items>'''


def valid_docx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as doc:
        parts = doc.infolist()
        if len(parts) > MAX_PARTS or sum(p.file_size for p in parts) > MAX_EXPANDED:
            return False
        names = set()
        is_word = False
        for part in parts:
            name = part.filename.casefold()
            if (part.flag_bits & 1 or name in names or name.startswith('/') or '\\' in name
                    or '..' in name.split('/') or 'vbaproject' in name or '/activex/' in name):
                return False
            names.add(name)
            if not (name.endswith('.rels') or name == '[content_types].xml'):
                continue
            if part.file_size > 2 * 1024 * 1024:
                return False
            root = ElementTree.fromstring(doc.read(part), forbid_dtd=True)
            for element in root:
                mime = element.get('ContentType', '').lower()
                if 'macroenabled' in mime or 'vbaproject' in mime:
                    return False
                if (element.get('PartName') == '/word/document.xml'
                        and mime == 'application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml'):
                    is_word = True
                if element.get('TargetMode', '').lower() == 'external':
                    if (not element.get('Type', '').endswith('/hyperlink')
                            or not element.get('Target', '').lower().startswith(('https://', 'http://', 'mailto:'))):
                        return False
        return is_word and 'word/document.xml' in names and '_rels/.rels' in names


def valid_doc(data):
    with olefile.OleFileIO(io.BytesIO(data)) as doc:
        if not doc.exists('WordDocument'):
            return False
        if any(part.casefold() in {'macros', 'vba', '_vba_project_cur'}
               for path in doc.listdir(storages=True) for part in path):
            return False
        header = doc.openstream('WordDocument').read(12)
        # Word 97+ File Information Block, rejecting encrypted or obfuscated reports.
        return (len(header) == 12 and header[:2] == b'\xec\xa5'
                and not int.from_bytes(header[10:12], 'little') & 0x8100)


def convert(kind, data, deadline):
    if kind not in FORMATS or not 0 < len(data) <= MAX_BYTES:
        return b'!invalid'
    try:
        if not (valid_docx(data) if kind == b'docx' else valid_doc(data)):
            return b'!invalid'
    except Exception:
        # Invalid containers can raise different parser exceptions. Never echo file data.
        return b'!invalid'

    suffix, input_filter = FORMATS[kind]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        source = root / f'report.{suffix}'
        source.write_bytes(data)
        profile = root / 'profile'
        (profile / 'user').mkdir(parents=True)
        (profile / 'user/registrymodifications.xcu').write_text(PROFILE, encoding='utf-8')
        try:
            command = [
                '/usr/lib/libreoffice/program/soffice.bin', '-env:UserInstallation=' + profile.as_uri(),
                '--headless', '--norestore', '--nodefault', '--nologo',
                '--infilter=' + input_filter, '--convert-to', 'pdf:writer_pdf_Export',
                '--outdir', directory, str(source),
            ]
            # Run the binary directly, without a shell or launcher in the jail.
            # A new profile can request a single initialization restart (exit 81).
            for _ in range(2):
                result = subprocess.run(
                    command, cwd=root, timeout=deadline - time.monotonic(),
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, check=False,
                )
                if result.returncode != 81:
                    break
        except subprocess.TimeoutExpired:
            # The unit kills any remaining LibreOffice children on exit.
            return b'!timeout'
        pdf = root / 'report.pdf'
        if result.returncode or not pdf.is_file() or pdf.is_symlink():
            return b'!invalid'
        with pdf.open('rb') as stream:
            output = stream.read(MAX_BYTES + 1)
        if len(output) > MAX_BYTES:
            return b'!large'
        if not output.startswith(b'%PDF-') or not output.rstrip().endswith(b'%%EOF'):
            return b'!invalid'
        return output


def main():
    # Accept exactly one job. systemd queues subsequent connections and starts a fresh unit.
    with socket.socket(fileno=3) as listener:
        peer, _ = listener.accept()
    with peer:
        peer.settimeout(5)
        deadline = time.monotonic() + 60
        try:
            with peer.makefile('rb') as stream:
                kind = stream.read(4)
                data = stream.read(MAX_BYTES + 1)
            output = convert(kind, data, deadline)
        except OSError:
            output = b'!unavailable'
        try:
            peer.sendall(output)
        except OSError:
            pass


if __name__ == '__main__':
    main()
