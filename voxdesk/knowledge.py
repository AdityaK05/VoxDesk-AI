"""Local lexical knowledge base: extraction, chunking and FTS5 retrieval.

Retrieval is SQLite FTS5 (BM25) by design for the 8 GB target; a vector
backend (ChromaDB + Sentence Transformers) is a documented optional upgrade.
"""

import hashlib
import io
import re
import sqlite3
import unicodedata
import zipfile
import zlib
from datetime import UTC, datetime
from xml.etree import ElementTree

from .database import write_transaction


class KnowledgeError(ValueError):
    pass


NAME_PATTERN = re.compile(r'[\w][\w .-]{2,84}\.(txt|pdf|docx)$', re.IGNORECASE)
MAX_BYTES = 2_000_000
CHUNK_CHARS = 700
WORD = re.compile(r'\w+', re.UNICODE)
STOPWORDS = {'what', 'are', 'your', 'is', 'the', 'a', 'an', 'do', 'does', 'you', 'of', 'to', 'for',
             'we', 'our', 'i', 'when', 'how', 'much', 'it', 'at', 'in', 'on', 'and', 'or', 'can', 'please'}
DOCX_TEXT = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t'
DOCX_PARA = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}p'
PDF_STREAM = re.compile(rb'stream\r?\n(.*?)endstream', re.S)
PDF_LITERAL = re.compile(rb'\(((?:\\.|[^\\()])*)\)\s*(?:Tj|\'|")')
PDF_ARRAY = re.compile(rb'\[((?:\((?:\\.|[^\\()])*\)|[^\]])*)\]\s*TJ')
PDF_STRING = re.compile(rb'\(((?:\\.|[^\\()])*)\)')
PDF_ESCAPES = {b'n': b'\n', b'r': b'\r', b't': b'\t', b'(': b'(', b')': b')', b'\\': b'\\'}


def _pdf_unescape(raw: bytes) -> bytes:
    return re.sub(rb'\\(\d{1,3}|.)', lambda match: bytes([int(match.group(1), 8) & 0xFF])
                  if match.group(1).isdigit() else PDF_ESCAPES.get(match.group(1), match.group(1)), raw)


def _pdf_text(data: bytes) -> str:
    pieces = []
    for stream in PDF_STREAM.finditer(data):
        content = stream.group(1)
        try:
            content = zlib.decompressobj().decompress(content, MAX_BYTES * 5)
        except zlib.error:
            pass
        found = [match.group(1) for match in PDF_LITERAL.finditer(content)]
        for array in PDF_ARRAY.finditer(content):
            found.extend(match.group(1) for match in PDF_STRING.finditer(array.group(1)))
        pieces.extend(_pdf_unescape(item).decode('latin-1') for item in found)
    return ' '.join(pieces)


def _docx_text(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo('word/document.xml')
            if info.file_size > MAX_BYTES * 5:
                raise KnowledgeError('DOCX document content exceeds uncompressed size limit.')
            raw = archive.read(info)
            if len(raw) > MAX_BYTES * 5:
                raise KnowledgeError('DOCX document content exceeds uncompressed size limit.')
            document = ElementTree.fromstring(raw)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError) as error:
        raise KnowledgeError('Not a readable DOCX document.') from error
    paragraphs = (''.join(node.text or '' for node in paragraph.iter(DOCX_TEXT))
                  for paragraph in document.iter(DOCX_PARA))
    return '\n'.join(text for text in paragraphs if text.strip())


def extract_text(name: str, data: bytes) -> str:
    kind = name.rsplit('.', 1)[-1].lower()
    if kind == 'txt':
        try:
            return data.decode('utf-8-sig')
        except UnicodeDecodeError as error:
            raise KnowledgeError('Text documents must be UTF-8.') from error
    if kind == 'docx':
        return _docx_text(data)
    text = _pdf_text(data)
    if len(WORD.findall(text)) < 3:
        raise KnowledgeError('No extractable text in this PDF (scanned or complex layout). '
                             'Convert it to TXT/DOCX, or use the optional pypdf path in the docs.')
    return text


def clean(text: str) -> str:
    text = unicodedata.normalize('NFC', text)
    text = ''.join(char if char == '\n' or unicodedata.category(char)[0] != 'C' else ' ' for char in text)
    return '\n'.join(re.sub(r'[ \t]+', ' ', line).strip() for line in text.splitlines())


def chunk(text: str, size: int = CHUNK_CHARS) -> list[str]:
    units = []
    for paragraph in (part.strip() for part in re.split(r'\n\s*\n|\n', text) if part.strip()):
        if len(paragraph) <= size:
            units.append(paragraph)
        else:
            units.extend(part.strip() for part in re.findall(rf'.{{1,{size}}}(?:(?<=[.!?\u0964])|$|\s)', paragraph)
                         if part.strip())
    chunks, current = [], ''
    for unit in units:
        if current and len(current) + len(unit) + 1 > size:
            chunks.append(current)
            current = unit
        else:
            current = f'{current}\n{unit}'.strip()
    if current:
        chunks.append(current)
    return [piece for piece in chunks if len(WORD.findall(piece)) >= 3]


def _index(connection, name: str, pieces: list[str]) -> None:
    connection.execute("DELETE FROM knowledge_chunks WHERE document = ?", (name,))
    connection.executemany("INSERT INTO knowledge_chunks(content, document) VALUES (?, ?)",
                           [(piece, name) for piece in pieces])


def add_document(connection: sqlite3.Connection, name: str, data: bytes) -> dict:
    if not NAME_PATTERN.fullmatch(name or ''):
        raise KnowledgeError('Document names must be 3-85 safe characters ending in .txt, .pdf or .docx.')
    if not data or len(data) > MAX_BYTES:
        raise KnowledgeError('Documents must be between 1 byte and 2 MB.')
    text = clean(extract_text(name, data))
    pieces = chunk(text)
    if not pieces:
        raise KnowledgeError('No usable text after cleaning; nothing was indexed.')
    added_at = datetime.now(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')
    with write_transaction(connection):
        connection.execute("DELETE FROM knowledge_documents WHERE name = ?", (name,))
        connection.execute(
            "INSERT INTO knowledge_documents(name, kind, sha256, text, chunks, added_at) VALUES (?, ?, ?, ?, ?, ?)",
            (name, name.rsplit('.', 1)[-1].lower(), hashlib.sha256(data).hexdigest(), text, len(pieces), added_at))
        _index(connection, name, pieces)
    return {'name': name, 'chunks': len(pieces), 'characters': len(text)}


def remove_document(connection: sqlite3.Connection, name: str) -> None:
    with write_transaction(connection):
        deleted = connection.execute("DELETE FROM knowledge_documents WHERE name = ?", (name,)).rowcount
        connection.execute("DELETE FROM knowledge_chunks WHERE document = ?", (name,))
    if not deleted:
        raise KnowledgeError(f'No document named {name!r}.')


def reindex(connection: sqlite3.Connection) -> dict:
    documents = connection.execute("SELECT name, text FROM knowledge_documents").fetchall()
    total = 0
    with write_transaction(connection):
        for row in documents:
            pieces = chunk(row['text'])
            _index(connection, row['name'], pieces)
            connection.execute("UPDATE knowledge_documents SET chunks = ? WHERE name = ?",
                               (len(pieces), row['name']))
            total += len(pieces)
    return {'documents': len(documents), 'chunks': total}


def list_documents(connection: sqlite3.Connection) -> list[dict]:
    rows = connection.execute(
        "SELECT name, kind, chunks, added_at, length(text) AS characters FROM knowledge_documents ORDER BY name")
    return [dict(row) for row in rows]


def search(connection: sqlite3.Connection, query: str, limit: int = 3) -> list[dict]:
    tokens = [token for token in WORD.findall(query or '') if token.lower() not in STOPWORDS][:8]
    if not tokens:
        tokens = WORD.findall(query or '')[:8]
    if not tokens:
        return []
    for operator in (' AND ', ' OR '):
        match = operator.join(f'"{token}"' for token in tokens)
        rows = connection.execute(
            "SELECT document, content, round(bm25(knowledge_chunks), 3) AS score FROM knowledge_chunks"
            " WHERE knowledge_chunks MATCH ? ORDER BY bm25(knowledge_chunks) LIMIT ?", (match, limit)).fetchall()
        if rows:
            return [dict(row) for row in rows]
    return []
