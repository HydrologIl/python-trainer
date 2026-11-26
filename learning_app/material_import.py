from __future__ import annotations

import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from typing import Iterable

from learning_app.domain import ImportedSection, ImportedSource


TEXT_EXTENSIONS = {
    ".txt",
    ".md",
    ".markdown",
    ".py",
    ".sql",
    ".yaml",
    ".yml",
    ".json",
    ".toml",
    ".csv",
    ".html",
    ".htm",
}
SUBTITLE_EXTENSIONS = {".srt", ".vtt"}
SUPPORTED_EXTENSIONS = tuple(
    sorted(TEXT_EXTENSIONS | SUBTITLE_EXTENSIONS | {".pdf", ".docx", ".ipynb"})
)
CODE_LANGUAGES = {
    ".py": "python",
    ".sql": "sql",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".toml": "toml",
}
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_SECTION_CHARS = 14_000
MAX_SECTIONS = 100


class MaterialImportError(ValueError):
    pass


def _decode_text(data: bytes) -> tuple[str, list[str]]:
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return data.decode(encoding), ([] if encoding.startswith("utf-8") else [
                "Файл прочитан в кодировке Windows-1251. Проверьте специальные символы."
            ])
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1"), [
        "Кодировка файла определена приблизительно. Проверьте извлечённый текст."
    ]


def _clean_subtitles(text: str) -> str:
    timestamp = re.compile(
        r"^\s*(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}\s+-->\s+"
        r"(?:\d{1,2}:)?\d{2}:\d{2}[,.]\d{3}.*$"
    )
    result: list[str] = []
    previous = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line == "WEBVTT" or line.isdigit() or timestamp.match(line):
            continue
        line = re.sub(r"<[^>]+>", "", line).strip()
        if line and line != previous:
            result.append(line)
            previous = line
    return "\n".join(result)


def _extract_pdf(data: bytes) -> tuple[str, list[str]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise MaterialImportError("Для PDF не установлен пакет pypdf.") from exc

    try:
        reader = PdfReader(BytesIO(data))
    except Exception as exc:
        raise MaterialImportError(f"Не удалось открыть PDF: {exc}") from exc

    pages: list[str] = []
    empty_pages: list[int] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        if not text:
            empty_pages.append(index)
            continue
        pages.append(f"## Страница {index}\n\n{text}")
    if not pages:
        raise MaterialImportError(
            "В PDF не найден текстовый слой. Для сканированного документа нужен OCR."
        )
    warnings = []
    if empty_pages:
        shown = ", ".join(map(str, empty_pages[:10]))
        suffix = "…" if len(empty_pages) > 10 else ""
        warnings.append(f"Не удалось извлечь текст со страниц: {shown}{suffix}")
    return "\n\n".join(pages), warnings


def _extract_docx(data: bytes) -> tuple[str, list[str]]:
    try:
        from docx import Document
    except ImportError as exc:
        raise MaterialImportError("Для DOCX не установлен пакет python-docx.") from exc
    try:
        document = Document(BytesIO(data))
    except Exception as exc:
        raise MaterialImportError(f"Не удалось открыть DOCX: {exc}") from exc

    blocks: list[str] = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if not text:
            continue
        style_name = str(getattr(paragraph.style, "name", "") or "")
        heading = re.search(r"Heading\s+(\d+)|Заголовок\s+(\d+)", style_name, re.I)
        if heading:
            level = min(3, int(heading.group(1) or heading.group(2)))
            blocks.append(f"{'#' * level} {text}")
        else:
            blocks.append(text)
    for table in document.tables:
        rows = []
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            blocks.append("\n".join(rows))
    return "\n\n".join(blocks), []


def _extract_notebook(data: bytes) -> tuple[str, list[str]]:
    text, warnings = _decode_text(data)
    try:
        notebook = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MaterialImportError(f"Некорректный Jupyter Notebook: {exc}") from exc
    blocks: list[str] = []
    for cell in notebook.get("cells", []):
        source = "".join(cell.get("source", [])).strip()
        if not source:
            continue
        if cell.get("cell_type") == "code":
            blocks.append(f"```python\n{source}\n```")
        else:
            blocks.append(source)
    return "\n\n".join(blocks), warnings


def _normalize_content(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.splitlines())
    return re.sub(r"\n{4,}", "\n\n\n", text).strip()


def extract_source(filename: str, data: bytes, title: str = "") -> ImportedSource:
    if not filename.strip():
        raise MaterialImportError("У файла нет названия.")
    if len(data) > MAX_FILE_BYTES:
        raise MaterialImportError("Файл больше 20 МБ. Разделите его на несколько частей.")

    extension = Path(filename).suffix.lower()
    warnings: list[str] = []
    if extension == ".pdf":
        content, warnings = _extract_pdf(data)
    elif extension == ".docx":
        content, warnings = _extract_docx(data)
    elif extension == ".ipynb":
        content, warnings = _extract_notebook(data)
    elif extension in TEXT_EXTENSIONS | SUBTITLE_EXTENSIONS:
        content, warnings = _decode_text(data)
        if extension in SUBTITLE_EXTENSIONS:
            content = _clean_subtitles(content)
        elif extension in CODE_LANGUAGES:
            content = f"```{CODE_LANGUAGES[extension]}\n{content.strip()}\n```"
    else:
        supported = ", ".join(SUPPORTED_EXTENSIONS)
        raise MaterialImportError(f"Формат {extension or 'без расширения'} не поддерживается. Подойдут: {supported}.")

    content = _normalize_content(content)
    if not content:
        raise MaterialImportError("После извлечения файл оказался пустым.")
    content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    clean_title = title.strip() or Path(filename).stem.replace("_", " ").strip() or "Материал"
    return ImportedSource(
        source_id=f"source_{content_hash[:16]}",
        original_name=filename,
        title=clean_title[:240],
        source_type=extension.lstrip(".") or "text",
        content_hash=content_hash,
        content=content,
        warnings=warnings,
    )


def source_from_text(title: str, content: str) -> ImportedSource:
    clean_content = _normalize_content(content)
    if not clean_content:
        raise MaterialImportError("Вставленный текст не может быть пустым.")
    content_hash = hashlib.sha256(clean_content.encode("utf-8")).hexdigest()
    clean_title = title.strip() or "Вставленный конспект"
    return ImportedSource(
        source_id=f"source_{content_hash[:16]}",
        original_name=f"{clean_title}.txt",
        title=clean_title[:240],
        source_type="pasted_text",
        content_hash=content_hash,
        content=clean_content,
    )


def revise_source(
    source: ImportedSource,
    title: str,
    content: str,
) -> ImportedSource:
    clean_content = _normalize_content(content)
    if not clean_content:
        raise MaterialImportError("Материал не может быть пустым.")
    content_hash = hashlib.sha256(clean_content.encode("utf-8")).hexdigest()
    return source.model_copy(
        update={
            "source_id": f"source_{content_hash[:16]}",
            "title": (title.strip() or source.title)[:240],
            "content_hash": content_hash,
            "content": clean_content,
        }
    )


def _split_long_text(title: str, content: str) -> list[tuple[str, str]]:
    if len(content) <= MAX_SECTION_CHARS:
        return [(title, content)]
    paragraphs = re.split(r"\n\s*\n", content)
    chunks: list[str] = []
    current: list[str] = []
    current_size = 0
    for paragraph in paragraphs:
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if current and current_size + len(paragraph) + 2 > MAX_SECTION_CHARS:
            chunks.append("\n\n".join(current))
            current = []
            current_size = 0
        if len(paragraph) > MAX_SECTION_CHARS:
            for start in range(0, len(paragraph), MAX_SECTION_CHARS):
                if current:
                    chunks.append("\n\n".join(current))
                    current = []
                    current_size = 0
                chunks.append(paragraph[start : start + MAX_SECTION_CHARS])
            continue
        current.append(paragraph)
        current_size += len(paragraph) + 2
    if current:
        chunks.append("\n\n".join(current))
    return [
        (f"{title} — часть {index}", chunk)
        for index, chunk in enumerate(chunks, start=1)
    ]


def _heading_sections(source: ImportedSource) -> list[tuple[str, str]]:
    heading = re.compile(r"^(#{1,3})\s+(.+?)\s*$", re.M)
    matches = list(heading.finditer(source.content))
    if not matches:
        return _split_long_text(source.title, source.content)

    result: list[tuple[str, str]] = []
    prefix = source.content[: matches[0].start()].strip()
    if prefix:
        result.extend(_split_long_text(f"{source.title} — введение", prefix))
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(source.content)
        section_content = source.content[match.start() : end].strip()
        section_title = match.group(2).strip()[:240]
        result.extend(_split_long_text(section_title, section_content))
    return result


def split_sources(sources: Iterable[ImportedSource]) -> list[ImportedSection]:
    sections: list[ImportedSection] = []
    for source in sources:
        source_sections = _heading_sections(source)
        for position, (title, content) in enumerate(source_sections, start=1):
            sections.append(
                ImportedSection(
                    section_id=f"{source.source_id}_section_{position}",
                    source_id=source.source_id,
                    source_name=source.original_name,
                    title=title,
                    content=content,
                    position=position,
                )
            )
    if len(sections) > MAX_SECTIONS:
        raise MaterialImportError(
            f"Получилось {len(sections)} разделов. Для одного импорта допускается не больше {MAX_SECTIONS}; "
            "разделите материалы на две загрузки."
        )
    return sections
