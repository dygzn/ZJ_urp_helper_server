"""Exercise the installed queue with an in-memory synthetic document, never a school account."""
import io
import secrets
import subprocess
import time
import zipfile

from services import lab_word_queue as queue


def sample():
    document = io.BytesIO()
    with zipfile.ZipFile(document, 'w', zipfile.ZIP_DEFLATED) as doc:
        doc.writestr('[Content_Types].xml', """<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Default Extension="xml" ContentType="application/xml"/>
          <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        </Types>""")
        doc.writestr('_rels/.rels', """<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
        </Relationships>""")
        doc.writestr('word/document.xml', """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><w:body>
          <w:p><w:r><w:rPr><w:rFonts w:eastAsia="黑体"/></w:rPr><w:t>实验报告</w:t></w:r></w:p>
          <w:p><w:r><w:rPr><w:rFonts w:eastAsia="宋体"/></w:rPr><w:t>测量结果</w:t></w:r></w:p>
          <w:p><w:r><w:rPr><w:rFonts w:eastAsia="仿宋"/></w:rPr><w:t>实验数据</w:t></w:r></w:p>
          <w:p><w:r><w:rPr><w:rFonts w:eastAsia="楷体"/></w:rPr><w:t>计算公式</w:t></w:r>
          <m:oMath><m:f><m:num><m:r><m:t>217</m:t></m:r></m:num>
          <m:den><m:r><m:t>311</m:t></m:r></m:den></m:f></m:oMath></w:p>
        </w:body></w:document>""")
    return document


def run():
    owner = ('smoke-' + secrets.token_hex(16), 'local')
    start = time.monotonic()
    # A just-started worker may still be acquiring its exclusive lock.
    while True:
        try:
            task = queue.enqueue(owner, 'sample.docx', sample())
            break
        except queue.ConversionError as error:
            if error.status != 503 or time.monotonic() - start > 5:
                raise
            time.sleep(0.2)
    try:
        while time.monotonic() - start < 75:
            _, stream = queue.get_task(owner, task)
            if stream:
                with stream:
                    pdf = stream.read()
                break
            time.sleep(0.2)
        else:
            raise TimeoutError('No PDF from Word queue')
    finally:
        queue.get_task(owner, task, cancel=True)

    text = subprocess.check_output(['pdftotext', '-', '-'], input=pdf, timeout=10).decode()
    fonts = subprocess.check_output(['pdffonts', '-'], input=pdf, timeout=10).decode()
    for item in ('实验报告', '测量结果', '实验数据', '计算公式', '217', '311'):
        if item not in ''.join(text.split()):
            raise RuntimeError(f'Missing text or equation: {item}')
    for font in ('NotoSansCJKsc', 'NotoSerifCJKsc', 'UKaiCN', 'FandolFang'):
        if font not in fonts:
            raise RuntimeError(f'Missing font: {font}')
    print(f'Word queue, Chinese fonts and equation OK ({time.monotonic()-start:.2f}s)')


if __name__ == '__main__':
    run()
