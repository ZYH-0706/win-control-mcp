"""Headless document reader — read file contents WITHOUT screenshots.

This is the 'no visual, no mouse' path: parse the file bytes directly.
Supports .pptx / .docx / .xlsx (all are ZIP+XML) using only stdlib, so it
works even without python-pptx / python-docx / openpyxl installed.

No window activation, no cursor movement, no screen capture.
"""
from __future__ import annotations

import os
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Any

# XML namespaces
A_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
P_NS = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
S_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def read_document(path: str) -> dict[str, Any]:
    """Read a document's text content headlessly.

    Returns a dict with type, pages/sheets, and text content.
    """
    if not os.path.isfile(path):
        return {"ok": False, "error": f"File not found: {path}"}
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pptx":
            return _read_pptx(path)
        if ext == ".docx":
            return _read_docx(path)
        if ext == ".xlsx":
            return _read_xlsx(path)
        if ext in (".txt", ".md", ".csv", ".json"):
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                return {"ok": True, "type": "text", "content": f.read()}
        return {"ok": False, "error": f"Unsupported type: {ext}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _slide_number(name: str) -> int:
    m = re.search(r"slide(\d+)\.xml", name)
    return int(m.group(1)) if m else 0


def _read_pptx(path: str) -> dict[str, Any]:
    slides: list[dict[str, Any]] = []
    with zipfile.ZipFile(path) as z:
        slide_files = [n for n in z.namelist()
                       if re.match(r"ppt/slides/slide\d+\.xml$", n)]
        slide_files.sort(key=_slide_number)
        for name in slide_files:
            root = ET.fromstring(z.read(name))
            texts = []
            # Collect all <a:t> text runs in document order
            for t in root.iter(A_NS + "t"):
                if t.text and t.text.strip():
                    texts.append(t.text.strip())
            # Group consecutive runs heuristically into lines; keep all text
            slides.append({
                "slide": _slide_number(name),
                "texts": texts,
                "text": "\n".join(texts),
            })
    return {
        "ok": True,
        "type": "pptx",
        "slide_count": len(slides),
        "slides": slides,
    }


def _read_docx(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
        paragraphs = []
        for p in root.iter(W_NS + "p"):
            texts = [t.text or "" for t in p.iter(W_NS + "t")]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
    return {
        "ok": True,
        "type": "docx",
        "paragraph_count": len(paragraphs),
        "paragraphs": paragraphs,
        "text": "\n".join(paragraphs),
    }


def _read_xlsx(path: str) -> dict[str, Any]:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        # Shared strings
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.iter(S_NS + "si"):
                shared.append("".join(t.text or "" for t in si.iter(S_NS + "t")))
        # Workbook sheet names
        sheet_names: list[str] = []
        if "xl/workbook.xml" in names:
            root = ET.fromstring(z.read("xl/workbook.xml"))
            for sh in root.iter(S_NS + "sheet"):
                sheet_names.append(sh.get("name", ""))
        # Sheet files
        sheet_files = [n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)]
        sheet_files.sort(key=lambda n: int(re.search(r"sheet(\d+)", n).group(1)))
        sheets = []
        for idx, name in enumerate(sheet_files):
            root = ET.fromstring(z.read(name))
            rows: list[list[str]] = []
            for row in root.iter(S_NS + "row"):
                cells: list[str] = []
                for c in row.iter(S_NS + "c"):
                    v = c.find(S_NS + "v")
                    val = v.text if v is not None else ""
                    if c.get("t") == "s" and val:
                        try:
                            val = shared[int(val)]
                        except (ValueError, IndexError):
                            pass
                    elif c.get("t") == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(S_NS + "t"))
                    cells.append(val or "")
                if cells:
                    rows.append(cells)
            sheets.append({
                "index": idx,
                "name": sheet_names[idx] if idx < len(sheet_names) else f"Sheet{idx+1}",
                "rows": rows,
                "row_count": len(rows),
            })
    return {
        "ok": True,
        "type": "xlsx",
        "sheet_count": len(sheets),
        "sheets": sheets,
    }


def search_files(directory: str, keyword: str,
                 exts: tuple[str, ...] = (".pptx", ".docx", ".xlsx", ".pdf", ".txt", ".md")) -> list[str]:
    """Find files whose name contains keyword (headless, no UI)."""
    results = []
    for dp, dn, fn in os.walk(directory):
        for f in fn:
            if f.lower().endswith(exts) and keyword.lower() in f.lower():
                results.append(os.path.join(dp, f))
    return sorted(results)


TOOL_DEFS = [
    {
        "name": "read_document",
        "description": "Headlessly read a .pptx/.docx/.xlsx/.txt file's text. No screenshot, no mouse, no window activation.",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    },
    {
        "name": "search_files",
        "description": "Search files by name in a directory, headlessly.",
        "inputSchema": {
            "type": "object",
            "properties": {"directory": {"type": "string"}, "keyword": {"type": "string"}},
            "required": ["directory", "keyword"],
        },
    },
]


def call_reader(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "read_document":
        return read_document(args.get("path", ""))
    if name == "search_files":
        return {"ok": True, "files": search_files(
            args.get("directory", ""), args.get("keyword", ""))}
    raise ValueError(f"Unknown reader tool: {name}")
