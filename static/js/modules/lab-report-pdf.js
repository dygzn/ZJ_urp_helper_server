// Leave room for WebForms fields under ASP.NET's default 4 MiB request limit.
const preferredPdfSize = 3.5 * 1024 * 1024;
const imageSettings = [
    { maxEdge: 4096, quality: 0.95 },
    { maxEdge: 3000, quality: 0.84 },
    { maxEdge: 2200, quality: 0.72 },
    { maxEdge: 1600, quality: 0.62 },
    { maxEdge: 1200, quality: 0.52 },
];

async function encodeImage(file, { maxEdge, quality }, signal) {
    const source = URL.createObjectURL(file);
    const image = new Image();
    const canvas = document.createElement('canvas');
    try {
        image.src = source;
        try {
            await image.decode();
        } catch {
            throw new Error(`无法读取图片“${file.name}”，请重新选择有效的 JPG 或 PNG 图片`);
        }
        signal.throwIfAborted();
        const scale = Math.min(1, maxEdge / Math.max(image.naturalWidth, image.naturalHeight));
        const width = Math.max(1, Math.round(image.naturalWidth * scale));
        const height = Math.max(1, Math.round(image.naturalHeight * scale));
        canvas.width = width;
        canvas.height = height;
        const context = canvas.getContext('2d', { alpha: false });
        if (!context) throw new Error('当前设备无法处理这组图片，请减少图片数量或使用较小的图片');
        context.fillStyle = '#fff';
        context.fillRect(0, 0, width, height);
        context.imageSmoothingQuality = 'high';
        context.drawImage(image, 0, 0, width, height);
        const jpeg = await new Promise(resolve => canvas.toBlob(resolve, 'image/jpeg', quality));
        signal.throwIfAborted();
        if (!jpeg || jpeg.type !== 'image/jpeg') throw new Error(`无法转换图片“${file.name}”，请选择较小的图片重试`);
        return { image: jpeg, width, height, landscape: width > height };
    } finally {
        canvas.width = canvas.height = 1;
        image.removeAttribute('src');
        URL.revokeObjectURL(source);
    }
}

function buildImagePdf(pages, filename) {
    const header = '%PDF-1.4\n';
    const binaryComment = new Uint8Array([37, 226, 227, 207, 211, 10]);
    const parts = [header, binaryComment];
    const offsets = [0];
    let offset = header.length + binaryComment.length;
    // All PDF syntax below is ASCII. JPEG bytes can go directly into an image stream.
    const append = part => {
        parts.push(part);
        offset += typeof part === 'string' ? part.length : part.size;
    };
    const object = (...content) => {
        const id = offsets.length;
        offsets.push(offset);
        append(`${id} 0 obj\n`);
        content.forEach(append);
        append('\nendobj\n');
    };

    object('<< /Type /Catalog /Pages 2 0 R >>');
    const pageRefs = pages.map((_, index) => `${3 + index * 3} 0 R`).join(' ');
    object(`<< /Type /Pages /Count ${pages.length} /Kids [${pageRefs}] >>`);
    for (const page of pages) {
        const pageWidth = page.landscape ? 842 : 595;
        const pageHeight = page.landscape ? 595 : 842;
        const scale = Math.min((pageWidth - 36) / page.width, (pageHeight - 36) / page.height);
        const width = page.width * scale;
        const height = page.height * scale;
        const left = (pageWidth - width) / 2;
        const bottom = (pageHeight - height) / 2;
        const content = `q\n${width.toFixed(3)} 0 0 ${height.toFixed(3)} ${left.toFixed(3)} ${bottom.toFixed(3)} cm\n/Photo Do\nQ\n`;
        const imageId = offsets.length + 1;
        object(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${pageWidth} ${pageHeight}]`
            + ` /Resources << /XObject << /Photo ${imageId} 0 R >> >> /Contents ${imageId + 1} 0 R >>`);
        object(`<< /Type /XObject /Subtype /Image /Width ${page.width} /Height ${page.height}`
            + ` /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${page.image.size} >>\nstream\n`,
        page.image, '\nendstream');
        object(`<< /Length ${content.length} >>\nstream\n${content}endstream`);
    }
    const xref = offset;
    append(`xref\n0 ${offsets.length}\n0000000000 65535 f \n`);
    for (const start of offsets.slice(1)) append(`${String(start).padStart(10, '0')} 00000 n \n`);
    append(`trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`);
    return new File(parts, filename, { type: 'application/pdf' });
}

export async function convertImageReport(files, maxBytes, {
    signal, onCompress, fallbackName = '实验报告', preferredBytes = preferredPdfSize,
}) {
    const basename = files[0].name.replace(/\.[^.]+$/, '').trim() || fallbackName;
    const suffix = files.length > 1 ? '-合并.pdf' : '.pdf';
    const preferredName = basename + suffix;
    const filename = new TextEncoder().encode(preferredName).length <= 255 ? preferredName : fallbackName + suffix;
    const target = Math.min(preferredBytes, maxBytes);
    let fallback = null;

    for (const [index, settings] of imageSettings.entries()) {
        signal.throwIfAborted();
        if (index === 1) onCompress();
        const pages = [];
        let total = 0;
        for (const file of files) {
            const page = await encodeImage(file, settings, signal);
            total += page.image.size;
            if (total > maxBytes) break;
            pages.push(page);
        }
        if (pages.length !== files.length) continue;
        const file = buildImagePdf(pages, filename);
        const result = { file, compressed: index > 0 };
        if (file.size <= target) return result;
        if (file.size <= maxBytes && (!fallback || file.size < fallback.file.size)) fallback = result;
    }
    if (fallback) return fallback;
    throw new Error('压缩后的 PDF 仍超过 20 MB，请减少图片数量或换用较小的图片');
}
