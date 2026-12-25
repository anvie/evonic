"""Self-contained document reader sent to the agent Python interpreter."""

import json

_DOC_TEXT_CAP_BYTES = 100 * 1024


class ConverterUnavailable(ImportError):
    """No supported converter was found in this interpreter."""


def extract(path, filename, pdf_fallback):
    try:
        import anydoc
    except ImportError:
        if not pdf_fallback or not filename.lower().endswith('.pdf'):
            raise ConverterUnavailable()
        try:
            from pypdf import PdfReader
        except ImportError:
            import shutil
            import subprocess
            if not shutil.which('pdftotext'):
                raise ConverterUnavailable()
            return subprocess.check_output(
                ['pdftotext', '-enc', 'UTF-8', path, '-'], timeout=25
            ).decode('utf-8', 'replace')
        return '\n'.join(page.extract_text() or '' for page in PdfReader(path).pages)

    with open(path, 'rb') as fh:
        return anydoc.to_markdown_bytes(fh.read())


def read_document(path, filename, offset, pdf_fallback=False, display_path=None):
    body = extract(path, filename, pdf_fallback)
    if not body or not body.strip():
        return (
            "[Document contains no extractable text — it may be image-only or scanned. "
            "Returning metadata instead.]\n\n"
            + json.dumps({
                'filename': filename,
                'mime_type': None,
                'path': display_path or path,
            }, indent=2)
        )

    # Cap output size before rendering.
    truncated = len(body) > _DOC_TEXT_CAP_BYTES
    if truncated:
        body = body[:_DOC_TEXT_CAP_BYTES]

    # Paginate before returning through the backend (64 KiB stdout limit).
    # Split unusually long lines so the next offset can reach the rest.
    width = 7900
    lines = [line[i:i + width] for line in body.splitlines()
             for i in range(0, max(1, len(line)), width)]
    total_lines = len(lines)
    start_idx = max(0, min(offset - 1, max(total_lines - 1, 0)))
    chunk_chars = 8000
    output_lines = []
    chars = 0
    end_idx = start_idx
    for i in range(start_idx, total_lines):
        line_str = f"{i + 1}: {lines[i].rstrip()}"
        if chars + len(line_str) + 1 > chunk_chars and output_lines:
            break
        output_lines.append(line_str)
        chars += len(line_str) + 1
        end_idx = i + 1
    header_line = (
        f"[Document: {filename} | {total_lines} extracted lines | "
        f"showing lines {start_idx + 1}-{end_idx}"
        + (" | text truncated at 100KB" if truncated else "")
        + "]"
    )
    content = "\n".join(output_lines)
    if end_idx < total_lines:
        remaining = total_lines - end_idx
        footer = (
            f"\n[...{remaining} lines remaining. "
            f"Call read_attachment with offset={end_idx + 1} to continue.]"
        )
        return f"{header_line}\n\n{content}{footer}"
    return f"{header_line}\n\n{content}"


def run(path, filename, offset):
    try:
        print(read_document(path, filename, offset, pdf_fallback=True))
    except ConverterUnavailable:
        raise SystemExit(42)
    except Exception as exc:
        raise SystemExit(str(exc))
