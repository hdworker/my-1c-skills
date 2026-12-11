import codecs
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mxl-edit.py"
spec = importlib.util.spec_from_file_location("mxl_edit", SCRIPT)
mxl_edit = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mxl_edit
spec.loader.exec_module(mxl_edit)

NS = "http://v8.1c.ru/8.2/data/spreadsheet"


def xml_bytes(body):
    body = body.replace("~LF~", "\x00").replace("\n", "\r\n").replace("\x00", "\n")
    return codecs.BOM_UTF8 + b'<?xml version="1.0" encoding="UTF-8"?>\r\n' + body.encode("utf-8")


def fixture_target():
    return xml_bytes(f'''<document xmlns="{NS}" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <columns>
    <id>target-cols</id>
    <size>2</size>
  </columns>
  <rowsItem>
    <index>1</index>
    <indexTo>4</indexTo>
    <row><cell><text>keep~LF~LF</text><f>1</f></cell></row>
  </rowsItem>
  <defaultFormatIndex>1</defaultFormatIndex>
  <height>6</height>
  <vgRows>6</vgRows>
  <merge><r>4</r><c>0</c><w>1</w><h>0</h></merge>
  <namedItem xsi:type="NamedItemCells">
    <name>Later</name>
    <area><beginRow>2</beginRow><endRow>4</endRow><columnsID>target-cols</columnsID></area>
  </namedItem>
  <line width="1" gap="false"><style>Solid</style></line>
  <font faceName="Arial" height="10" bold="false"/>
  <format><font>1</font><leftBorder>1</leftBorder></format>
</document>''')


def fixture_source():
    return xml_bytes(f'''<document xmlns="{NS}" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <columns>
    <id>source-cols</id>
    <size>2</size>
    <columnsItem><index>0</index><column><formatIndex>1</formatIndex></column></columnsItem>
  </columns>
  <rowsItem>
    <index>1</index>
    <row><columnsID>source-cols</columnsID><cell><text>source</text><f>1</f></cell></row>
  </rowsItem>
  <rowsItem>
    <index>2</index>
    <row><columnsID>source-cols</columnsID><cell><text>footer</text><f>1</f></cell></row>
  </rowsItem>
  <height>4</height>
  <vgRows>4</vgRows>
  <merge><r>1</r><c>0</c><w>1</w><h>0</h></merge>
  <namedItem xsi:type="NamedItemCells">
    <name>Footer</name>
    <area><beginRow>1</beginRow><endRow>2</endRow><columnsID>source-cols</columnsID></area>
  </namedItem>
  <line width="3" gap="false"><style>Solid</style></line>
  <font faceName="Arial" height="12" bold="false"/>
  <format><font>1</font><leftBorder>1</leftBorder></format>
</document>''')


class MxlEditTests(unittest.TestCase):
    def test_roundtrip_preserves_bom_declaration_crlf_and_embedded_lf(self):
        data = fixture_target()
        # Exercise the serializer without creating a real input file.
        from lxml import etree
        root = etree.fromstring(data, etree.XMLParser(remove_blank_text=False))
        self.assertEqual(mxl_edit.serialize(root, data), data)
        self.assertTrue(data.startswith(codecs.BOM_UTF8 + b'<?xml version="1.0" encoding="UTF-8"?>\r\n'))
        self.assertIn(b"keep\nLF", data)
        self.assertIn(b"</columns>\r\n", data)

    def test_roundtrip_preserves_picture_crlf_with_mixed_text_eol(self):
        from lxml import etree
        data = xml_bytes(f'''<document xmlns="{NS}">
  <text>before~LF~after</text>
  <picture><index>0</index><picture t="false">iVBORw0KGgoAAAANSUhEUgAA
AARnQU1BAACxjwv8YQUAAAAgY0hSTQ==</picture></picture>
</document>''')
        root = etree.fromstring(data, etree.XMLParser(remove_blank_text=False))
        self.assertEqual(mxl_edit.serialize(root, data), data)

    def test_insert_splits_sparse_index_and_remaps_palettes_and_columns(self):
        with tempfile.TemporaryDirectory() as temp:
            target_path = Path(temp) / "target.xml"
            source_path = Path(temp) / "source.xml"
            target_path.write_bytes(fixture_target())
            source_path.write_bytes(fixture_source())
            target, target_bytes = mxl_edit.parse_xml(target_path)
            source, _ = mxl_edit.parse_xml(source_path)

            result = mxl_edit.apply_copy_area(target, source, "Footer", 3, "ImportedFooter")
            output = mxl_edit.serialize(target, target_bytes)
            mxl_edit.validate_result(etree_from_bytes(output))

            self.assertEqual(result["rowsInserted"], 2)
            self.assertEqual(mxl_edit.value_int(target, "height"), 8)
            self.assertEqual(mxl_edit.value_int(target, "vgRows"), 8)
            ranges = sorted((start, end) for _, start, end in mxl_edit.rows_indexed(target))
            self.assertIn((1, 2), ranges)
            self.assertIn((3, 3), ranges)
            self.assertIn((4, 4), ranges)
            self.assertIn((5, 6), ranges)

            later = mxl_edit.find_named_area(target, "Later")[1]
            self.assertEqual((mxl_edit.value_int(later, "beginRow"),
                              mxl_edit.value_int(later, "endRow")), (2, 6))
            imported = mxl_edit.find_named_area(target, "ImportedFooter")[1]
            self.assertEqual((mxl_edit.value_int(imported, "beginRow"),
                              mxl_edit.value_int(imported, "endRow")), (3, 4))
            merges = [mxl_edit.value_int(item, "r") for item in mxl_edit.direct(target, "merge")]
            self.assertIn(3, merges)
            self.assertIn(6, merges)
            self.assertEqual(len(mxl_edit.direct(target, "format")), 2)
            self.assertEqual(len(mxl_edit.direct(target, "font")), 2)
            self.assertEqual(len(mxl_edit.direct(target, "line")), 2)
            self.assertEqual(len(mxl_edit.direct(target, "columns")), 2)

            imported_rows = [item for item, start, end in mxl_edit.rows_indexed(target)
                             if start in (3, 4)]
            self.assertTrue(all(mxl_edit.child(mxl_edit.child(item, "row"), "columnsID").text
                                == "source-cols" for item in imported_rows))
            self.assertEqual(output[:len(codecs.BOM_UTF8)], codecs.BOM_UTF8)
            self.assertIn(b"keep\nLF", output)
            self.assertIn(b"</columns>\r\n", output)

    def test_rejects_non_utf8_or_non_roundtrippable_input(self):
        with self.assertRaises(mxl_edit.EditError):
            mxl_edit.split_header(b"<document/>")

    def test_duplicate_destination_area_is_rejected_without_writing(self):
        # Parse directly; the duplicate check runs before target row shifts.
        from lxml import etree
        target = etree.fromstring(fixture_target())
        source = etree.fromstring(fixture_source())
        with self.assertRaises(mxl_edit.EditError):
            mxl_edit.apply_copy_area(target, source, "Footer", 3, "Later")
        self.assertEqual(mxl_edit.value_int(target, "height"), 6)


def etree_from_bytes(data):
    from lxml import etree
    return etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True))


if __name__ == "__main__":
    unittest.main()
