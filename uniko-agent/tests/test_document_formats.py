"""Documents uniko can't read are converted to Markdown with anydoc before ingest; bytes no reader
recognizes are refused instead of being stored as garbled text."""

import base64
import io
import zipfile

import pytest
from uniko import Uniko

from rustic_ai.uniko_agent.integration import UnreadableDocument, build_source
from rustic_ai.uniko_agent.models import MemorySource

FACT = "The harbor renovation budget for 2026 is 42000 dollars."
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>{}</Types>'
)
RELATIONSHIPS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{}</Relationships>'
)
OFFICE_RELS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def relationship(kind: str, target: str) -> str:
    return f'<Relationship Id="rId1" Type="{OFFICE_RELS}/{kind}" Target="{target}"/>'


def override(part: str, content_type: str) -> str:
    return f'<Override PartName="{part}" ContentType="application/vnd.openxmlformats-officedocument.{content_type}"/>'


def package(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def docx() -> bytes:
    return package(
        {
            "[Content_Types].xml": CONTENT_TYPES.format(
                override("/word/document.xml", "wordprocessingml.document.main+xml")
            ),
            "_rels/.rels": RELATIONSHIPS.format(relationship("officeDocument", "word/document.xml")),
            "word/document.xml": '<?xml version="1.0"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            f"<w:p><w:r><w:t>{FACT}</w:t></w:r></w:p></w:body></w:document>",
        }
    )


def xlsx() -> bytes:
    return package(
        {
            "[Content_Types].xml": CONTENT_TYPES.format(
                override("/xl/workbook.xml", "spreadsheetml.sheet.main+xml")
                + override("/xl/worksheets/sheet1.xml", "spreadsheetml.worksheet+xml")
            ),
            "_rels/.rels": RELATIONSHIPS.format(relationship("officeDocument", "xl/workbook.xml")),
            "xl/workbook.xml": '<?xml version="1.0"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'xmlns:r="{OFFICE_RELS}"><sheets><sheet name="Budgets" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": RELATIONSHIPS.format(relationship("worksheet", "worksheets/sheet1.xml")),
            "xl/worksheets/sheet1.xml": '<?xml version="1.0"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1"><c r="A1" t="inlineStr"><is><t>Project</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>Budget</t></is></c></row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>Harbor</t></is></c><c r="B2"><v>42000</v></c></row>'
            "</sheetData></worksheet>",
        }
    )


def pptx() -> bytes:
    return package(
        {
            "[Content_Types].xml": CONTENT_TYPES.format(
                override("/ppt/presentation.xml", "presentationml.presentation.main+xml")
                + override("/ppt/slides/slide1.xml", "presentationml.slide+xml")
            ),
            "_rels/.rels": RELATIONSHIPS.format(relationship("officeDocument", "ppt/presentation.xml")),
            "ppt/presentation.xml": '<?xml version="1.0"?>'
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            f'xmlns:r="{OFFICE_RELS}"><p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>',
            "ppt/_rels/presentation.xml.rels": RELATIONSHIPS.format(relationship("slide", "slides/slide1.xml")),
            "ppt/slides/slide1.xml": '<?xml version="1.0"?>'
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody>'
            f"<a:p><a:r><a:t>{FACT}</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        }
    )


def rtf() -> bytes:
    return ("{\\rtf1\\ansi\\deff0{\\fonttbl{\\f0 Helvetica;}}\\f0 " + FACT + "\\par}").encode()


@pytest.fixture
async def ingest():
    """Builds the source as the memory agent does, ingests it, and returns the stored chunk text."""
    agent = (await Uniko.in_memory()).agent("documents")
    session = agent.session("corpus")

    async def run(data: bytes, name: str, mime: str | None = None) -> str:
        source = await build_source(
            MemorySource(base64_data=base64.b64encode(data).decode(), path_hint=name, mime_type=mime),
            None,
            1_000_000,
        )
        record = f"doc:{name}:{mime}"
        outcome = await session.ingest(source.with_id(record))
        assert outcome.chunk_node_ids and not outcome.extraction_failed
        rows = await agent.query(
            f"MATCH (a:Artifact)-[:HAS_CHUNK]->(c:Chunk) WHERE a.artifact_id = '{record}' "
            "RETURN c.text AS text ORDER BY c.chunk_index"
        )
        return "\n".join(row["text"] for row in rows)

    return run


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make, name, mime, expected",
    [
        (docx, "budget.docx", DOCX, [FACT]),
        (pptx, "budget.pptx", PPTX, [FACT]),
        (xlsx, "budget.xlsx", XLSX, ["| Project | Budget |", "| Harbor | 42000 |"]),
        (rtf, "budget.rtf", "application/rtf", [FACT]),
        # Uploads often arrive labelled as generic bytes, or with no type at all.
        (docx, "budget.docx", "application/octet-stream", [FACT]),
        (docx, "upload", None, [FACT]),
    ],
)
async def test_documents_are_stored_as_their_text(ingest, make, name, mime, expected):
    text = await ingest(make(), name, mime)
    for part in expected:
        assert part in text
    assert "PK\x03\x04" not in text and "�" not in text


@pytest.mark.asyncio
async def test_plain_text_and_csv_keep_uniko_readers(ingest):
    assert FACT in await ingest(FACT.encode(), "notes.txt", "text/plain")
    # uniko's structured reader renders a CSV as a table.
    assert "| Harbor | 42000 |" in await ingest(b"Project,Budget\nHarbor,42000\n", "budgets.csv", "text/csv")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data, name, message",
    [
        (bytes(range(256)) * 8, "export.bin", "export.bin is not a format that can be read"),
        (package({"word/document.xml": "<broken"}), "broken.docx", "broken.docx could not be read"),
    ],
)
async def test_unreadable_files_are_refused_by_name(data, name, message):
    with pytest.raises(UnreadableDocument, match=message):
        await build_source(MemorySource(base64_data=base64.b64encode(data).decode(), path_hint=name), None, 10**6)
