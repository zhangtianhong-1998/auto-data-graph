"""Bounded checks shared by workbook readers before parsing XML parts."""
import zipfile

from auto_data_graph.errors import AutoDataGraphError

ALLOWED_ZIP_COMPRESSIONS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_EXTERNAL_LINK_MARKER = b"RELATIONSHIPS/EXTERNALLINK"


def forbidden_xml_declaration(data: bytes) -> bool:
    markup = data.replace(b"\x00", b"").upper()
    return b"<!DOCTYPE" in markup or b"<!ENTITY" in markup


def _looks_like_xml(chunk: bytes) -> bool:
    stripped = chunk.lstrip(b"\xef\xbb\xbf\xff\xfe\xfe\xff \t\r\n\x00")
    return stripped.startswith(b"<")


def inspect_workbook_archive(archive, *, max_bytes: int | None = None) -> tuple[bool, bool]:
    """Stream archive members safely, returning (has_xml_declarations, has_external_links).

    Rejects compression methods whose Python decompressor cannot bound output length
    and enforces an actual decompressed byte ceiling independent of ZIP headers.
    """
    total_read = 0
    has_external_links = False
    for part in archive.infolist():
        if part.compress_type not in ALLOWED_ZIP_COMPRESSIONS:
            raise AutoDataGraphError("excel_expansion_limit")
        lower = part.filename.lower()
        is_xml_name = lower.endswith((".xml", ".rels"))
        is_rels = lower.endswith(".rels")
        with archive.open(part) as stream:
            first = stream.read(65536)
            total_read += len(first)
            if max_bytes is not None and total_read > max_bytes:
                raise AutoDataGraphError("excel_expansion_limit")
            if not first:
                continue
            scan_xml = is_xml_name or _looks_like_xml(first)
            if not scan_xml:
                # Drain remaining bytes only when enforcing a hard decompressed byte cap.
                if max_bytes is not None:
                    while block := stream.read(65536):
                        total_read += len(block)
                        if total_read > max_bytes:
                            raise AutoDataGraphError("excel_expansion_limit")
                continue
            tail = b""
            block = first
            while block:
                data = tail + block
                if forbidden_xml_declaration(data):
                    return True, has_external_links
                if is_rels and _EXTERNAL_LINK_MARKER in data.replace(b"\x00", b"").upper():
                    has_external_links = True
                tail = data[-64:]
                block = stream.read(65536)
                total_read += len(block)
                if max_bytes is not None and total_read > max_bytes:
                    raise AutoDataGraphError("excel_expansion_limit")
    return False, has_external_links


def workbook_has_declarations(archive, *, max_bytes: int | None = None) -> bool:
    has_declarations, _ = inspect_workbook_archive(archive, max_bytes=max_bytes)
    return has_declarations
