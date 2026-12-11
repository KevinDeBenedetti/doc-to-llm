"""The `docx` export (#140): an editable Word document, read back to check it."""

import io
import json

import docx
from docx.oxml.ns import qn

from src.core.plugins import PLUGINS
from src.domain.document import Block, Document
from src.domain.ports import Artifact
from src.extractors.detect import DOCX, detect_mime
from src.extractors.markdown import markdown_document
from tests.test_exporters import GOLDEN, SOURCE, every_kind


def export_docx(doc):
    return PLUGINS.exporter("docx").export(Artifact(document=doc))


def read_back(data):
    """The paragraphs (style and text) and tables (cell texts) of a DOCX."""
    document = docx.Document(io.BytesIO(data))
    return {
        "title": document.core_properties.title,
        "language": document.core_properties.language,
        "paragraphs": [
            [paragraph.style.name, paragraph.text] for paragraph in document.paragraphs
        ],
        "tables": [
            [[cell.text for cell in row.cells] for row in table.rows]
            for table in document.tables
        ],
    }


def test_the_docx_of_the_shared_document_matches_its_golden_file():
    content = read_back(export_docx(every_kind()))

    assert content == json.loads((GOLDEN / "every_kind.docx.json").read_text())


def test_lists_keep_their_kind_and_depth():
    doc = markdown_document(
        "- one\n  - nested\n    - deeper\n- two\n\n1. first\n2. second", SOURCE
    )

    paragraphs = read_back(export_docx(doc))["paragraphs"]

    assert paragraphs == [
        ["List Bullet", "one"],
        ["List Bullet 2", "nested"],
        ["List Bullet 3", "deeper"],
        ["List Bullet", "two"],
        ["List Number", "first"],
        ["List Number", "second"],
    ]


def test_a_list_indented_by_four_spaces_or_a_tab_nests_one_level():
    doc = markdown_document("- a\n    - b\n\t- c\n- d", SOURCE)

    styles = [style for style, _ in read_back(export_docx(doc))["paragraphs"]]

    assert styles == ["List Bullet", "List Bullet 2", "List Bullet 2", "List Bullet"]


def numbering(data):
    """Each numbered paragraph's (text, Word numbering id, start of that list)."""
    document = docx.Document(io.BytesIO(data))
    part = document.part.numbering_part.element
    found = []
    for paragraph in document.paragraphs:
        num_pr = paragraph._p.pPr.numPr if paragraph._p.pPr is not None else None
        if num_pr is None:
            continue
        num = part.num_having_numId(num_pr.numId.val)
        overrides = num.findall(qn("w:lvlOverride"))
        start = overrides[0].startOverride.val if overrides else None
        found.append((paragraph.text, num_pr.numId.val, start))
    return found


def test_each_numbered_list_counts_from_its_own_start():
    doc = markdown_document("1. a\n2. b\n\nText.\n\n5. c\n6. d", SOURCE)

    (a, first, one), (b, same, _), (c, second, five), _ = numbering(export_docx(doc))

    assert (a, b, c) == ("a", "b", "c")
    assert first == same != second
    assert (one, five) == (1, 5)


def test_headings_take_the_style_of_their_level():
    doc = markdown_document("# One\n\n## Two\n\n###### Six", SOURCE)

    paragraphs = read_back(export_docx(doc))["paragraphs"]

    assert paragraphs == [
        ["Heading 1", "One"],
        ["Heading 2", "Two"],
        ["Heading 6", "Six"],
    ]


def test_characters_xml_cannot_hold_are_dropped():
    doc = markdown_document(
        "# T\x0bitle\n\nHello\x00 world\n\n```\n\x1b[0mok\n```", SOURCE
    ).model_copy(update={"metadata": {"title": "a\x01b"}})

    content = read_back(export_docx(doc))

    assert content["title"] == "ab"
    assert content["paragraphs"] == [
        ["Heading 1", "Title"],
        ["Normal", "Hello world"],
        ["Code", "[0mok"],
    ]


def test_an_empty_table_is_left_out():
    doc = Document(source=SOURCE, blocks=[Block(kind="table", text="")])

    assert read_back(export_docx(doc))["tables"] == []


def test_a_code_block_keeps_its_lines_in_a_monospace_style():
    doc = markdown_document("```sh\nmake install\nmake test\n```", SOURCE)

    content = read_back(export_docx(doc))
    document = docx.Document(io.BytesIO(export_docx(doc)))

    assert content["paragraphs"] == [["Code", "make install\nmake test"]]
    assert document.styles["Code"].font.name == "Courier New"


def test_title_and_language_go_in_the_core_properties():
    doc = markdown_document("Text.", SOURCE).model_copy(
        update={"metadata": {"title": "Guide", "language": "fr"}}
    )

    content = read_back(export_docx(doc))

    assert (content["title"], content["language"]) == ("Guide", "fr")


def test_the_exported_bytes_are_typed_as_docx():
    data = export_docx(every_kind())

    assert detect_mime(data, None) == DOCX
    assert detect_mime(data, "guide.docx") == DOCX
