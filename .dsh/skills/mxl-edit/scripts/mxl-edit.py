#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Точечный перенос именованной области строк между MXL без полной пересборки."""
from __future__ import annotations

import argparse
import codecs
import copy
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from lxml import etree

NS_D = "http://v8.1c.ru/8.2/data/spreadsheet"
NS_XSI = "http://www.w3.org/2001/XMLSchema-instance"
Q = "{" + NS_D + "}"
LINE_REFS = {"leftBorder", "topBorder", "rightBorder", "bottomBorder",
             "diagonalBorder", "diagonalDownBorder", "diagonalUpBorder"}


class EditError(RuntimeError):
    """Безопасная ошибка: файл назначения не записан."""


def local_name(node):
    return etree.QName(node).localname


def tag(local):
    return Q + local


def direct(parent, local):
    return [child for child in parent if local_name(child) == local]


def child(parent, local):
    return next((node for node in parent if local_name(node) == local), None)


def text_int(node, default=None):
    if node is None or node.text is None or not node.text.strip():
        return default
    try:
        return int(node.text.strip())
    except ValueError as exc:
        raise EditError(f"Ожидалось целое число в <{local_name(node)}>: {node.text!r}") from exc


def value_int(parent, local, default=None):
    return text_int(child(parent, local), default)


def set_int(parent, local, value):
    node = child(parent, local)
    if node is None:
        node = etree.SubElement(parent, tag(local))
    node.text = str(value)


def remove_child(parent, local):
    node = child(parent, local)
    if node is not None:
        parent.remove(node)


def parse_xml(path):
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise EditError(f"Не удалось прочитать {path}: {exc}") from exc
    if not data.startswith(codecs.BOM_UTF8) and b"encoding=\"utf-8\"" not in data[:160].lower() and b"encoding='utf-8'" not in data[:160].lower():
        # MXL может не иметь declaration; для безопасной сериализации допускается только UTF-8.
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EditError(f"Поддерживается только UTF-8 XML: {path}") from exc
    parser = etree.XMLParser(remove_blank_text=False, resolve_entities=False,
                             load_dtd=False, no_network=True, huge_tree=False)
    try:
        root = etree.fromstring(data, parser)
    except etree.XMLSyntaxError as exc:
        raise EditError(f"Некорректный XML {path}: {exc}") from exc
    if etree.QName(root).namespace != NS_D:
        raise EditError(f"Ожидался MXL namespace {NS_D!r}: {path}")
    # До любых изменений доказываем точное восстановление исходных байтов.
    if serialize(root, data) != data:
        raise EditError(f"XML-сериализатор меняет исходное содержимое {path}; файл не будет записан")
    return root, data


def split_header(data):
    end = data.find(b"?>")
    if end < 0:
        raise EditError("Нет XML declaration; безопасное редактирование остановлено")
    end += 2
    eol = b""
    if data[end:end + 2] == b"\r\n":
        eol = b"\r\n"
    elif data[end:end + 1] in (b"\n", b"\r"):
        eol = data[end:end + 1]
    return data[:end] + eol, data[end + len(eol):], eol


def serialize(root, original):
    """Сохраняет BOM/declaration, смешанные LF в тексте и стиль форматирующих EOL."""
    header, original_body, eol = split_header(original)
    declaration = header[codecs.BOM_UTF8.__len__():] if header.startswith(codecs.BOM_UTF8) else header
    enc = re.search(rb"encoding\s*=\s*['\"]([^'\"]+)['\"]", declaration, re.I)
    encoding = enc.group(1).decode("ascii", errors="strict") if enc else "UTF-8"
    if encoding.lower().replace("_", "-") not in ("utf-8", "utf8"):
        raise EditError(f"Поддерживается только UTF-8 XML, указано {encoding!r}")
    body = etree.tostring(root, encoding="UTF-8", xml_declaration=False,
                          pretty_print=False, with_tail=True)
    # XML parser нормализует CRLF/CR в текстовых узлах. Для однородного файла
    # восстанавливаем EOL повсюду (включая длинные base64 picture); при смешанных
    # EOL меняем только форматирующие промежутки, чтобы не потерять embedded LF.
    if eol in (b"\r\n", b"\r"):
        has_bare_lf = bool(re.search(rb"(?<!\r)\n", original_body))
        has_bare_cr = bool(re.search(rb"\r(?!\n)", original_body))
        has_crlf = b"\r\n" in original_body
        homogeneous = (not has_bare_lf and
                       ((eol == b"\r\n" and not has_bare_cr) or
                        (eol == b"\r" and not has_crlf)))
        if homogeneous:
            body = body.replace(b"\n", eol)
        else:
            # Неоднородный файл может содержать LF в ячейках и CRLF в переносах
            # Base64 рисунка. Восстанавливаем переносы внутри <picture> отдельно.
            body = re.sub(
                rb"(<picture\b[^>]*>)(.*?)(</picture\s*>)",
                lambda match: match.group(1) + match.group(2).replace(b"\n", eol) + match.group(3),
                body, flags=re.DOTALL)
            body = re.sub(rb">([ \t]*\n[ \t]*)(?=<)",
                          lambda match: b">" + match.group(1).replace(b"\n", eol), body)
    trailing = re.search(rb"(?:\r\n|\n|\r)+$", original_body)
    if trailing:
        body = re.sub(rb"(?:\r\n|\n|\r)+$", b"", body)
        body += trailing.group(0)
    return header + body


def semantic(node, omit_direct=()):
    attrs = tuple(sorted((etree.QName(k).localname if k.startswith("{") else k, v)
                         for k, v in node.attrib.items()))
    content = (node.text or "").strip()
    children = []
    for sub in node:
        if local_name(sub) in omit_direct:
            continue
        children.append(semantic(sub))
    return local_name(node), attrs, content, tuple(children)


def get_height(root):
    height = value_int(root, "height")
    if height is None or height < 0:
        raise EditError("В MXL отсутствует корректный <height>")
    return height


def rows_indexed(root):
    result = []
    for item in direct(root, "rowsItem"):
        start = value_int(item, "index")
        if start is None or start < 0:
            raise EditError("Каждый <rowsItem> должен иметь неотрицательный <index>")
        end = value_int(item, "indexTo", start)
        if end < start:
            raise EditError(f"Некорректный диапазон rowsItem: {start}..{end}")
        result.append((item, start, end))
    return result


def set_row_bounds(item, start, end):
    set_int(item, "index", start)
    if end > start:
        set_int(item, "indexTo", end)
    else:
        remove_child(item, "indexTo")


def shift_target_rows(root, at, count):
    for item, start, end in list(rows_indexed(root)):
        if end < at:
            continue
        if start >= at:
            set_row_bounds(item, start + count, end + count)
            continue
        # Разделить разреженную строку, покрывающую точку вставки, на две части.
        left_end = at - 1
        right_start = at + count
        set_row_bounds(item, start, left_end)
        right = copy.deepcopy(item)
        set_row_bounds(right, right_start, end + count)
        root.insert(root.index(item) + 1, right)


def shift_range(begin, end, at, count):
    if begin is None or end is None or begin == -1 or end == -1:
        return begin, end
    if end < begin:
        raise EditError(f"Некорректный диапазон строк: {begin}..{end}")
    if at <= begin:
        return begin + count, end + count
    if begin < at <= end:
        return begin, end + count
    return begin, end


def shift_target_ranges(root, at, count):
    for item in direct(root, "namedItem"):
        area = child(item, "area")
        if area is None:
            continue
        begin, end = value_int(area, "beginRow"), value_int(area, "endRow")
        new_begin, new_end = shift_range(begin, end, at, count)
        if new_begin is not None:
            set_int(area, "beginRow", new_begin)
        if new_end is not None:
            set_int(area, "endRow", new_end)
    for drawing in direct(root, "drawing"):
        begin, end = value_int(drawing, "beginRow"), value_int(drawing, "endRow")
        new_begin, new_end = shift_range(begin, end, at, count)
        if new_begin is not None:
            set_int(drawing, "beginRow", new_begin)
        if new_end is not None:
            set_int(drawing, "endRow", new_end)
    for merge in direct(root, "merge"):
        row = value_int(merge, "r")
        if row is None or row == -1:
            continue
        span = value_int(merge, "h", 0)
        if row >= at:
            set_int(merge, "r", row + count)
        elif row + span >= at:
            set_int(merge, "h", span + count)


def find_named_area(root, name):
    matches = []
    for item in direct(root, "namedItem"):
        name_node = child(item, "name")
        if name_node is not None and (name_node.text or "") == name:
            matches.append(item)
    if len(matches) != 1:
        raise EditError(f"Именованная область {name!r}: найдено {len(matches)}, ожидалась одна")
    item = matches[0]
    area = child(item, "area")
    if area is None:
        raise EditError(f"Элемент {name!r} не содержит <area>")
    type_name = next((value for key, value in item.attrib.items()
                      if etree.QName(key).localname == "type"), "")
    if type_name and "NamedItemCells" not in type_name:
        raise EditError(f"Элемент {name!r} не является именованной областью ячеек")
    begin, end = value_int(area, "beginRow"), value_int(area, "endRow")
    if begin is None or end is None or begin < 0 or end < begin:
        raise EditError(f"Область {name!r} должна задавать конечный диапазон строк")
    if end >= get_height(root):
        raise EditError(f"Область {name!r} выходит за высоту исходного MXL")
    return item, area, begin, end


def collect_rows(root, begin, end, insert_at):
    copied = []
    covered = []
    for item, start, finish in rows_indexed(root):
        left, right = max(begin, start), min(end, finish)
        if left > right:
            continue
        clone = copy.deepcopy(item)
        dest_start = insert_at + left - begin
        dest_end = insert_at + right - begin
        set_row_bounds(clone, dest_start, dest_end)
        copied.append(clone)
        covered.append((left, right))
    covered.sort()
    for previous, current in zip(covered, covered[1:]):
        if current[0] <= previous[1]:
            raise EditError("Исходные rowsItem пересекаются; невозможно определить данные строки")
    return copied


def collect_merges(root, begin, end, insert_at):
    copied = []
    for merge in direct(root, "merge"):
        row = value_int(merge, "r")
        if row is None:
            raise EditError("В source <merge> отсутствует <r>")
        if row == -1:
            raise EditError("Объединение r=-1 нельзя безопасно переносить вместе с областью строк")
        span = value_int(merge, "h", 0)
        if begin <= row <= end:
            if row + span > end:
                raise EditError(f"Объединение строки {row} выходит за границы переносимой области")
            clone = copy.deepcopy(merge)
            set_int(clone, "r", insert_at + row - begin)
            copied.append(clone)
    return copied


def palette_items(root, palette):
    return direct(root, palette)


def palette_map(source_items, target_root, palette, refs, remap_inner=None):
    target_items = palette_items(target_root, palette)
    result = {0: 0}
    for index in sorted(ref for ref in refs if ref > 0):
        if index > len(source_items):
            raise EditError(f"Ссылка {palette}={index} вне исходной палитры ({len(source_items)})")
        clone = copy.deepcopy(source_items[index - 1])
        if remap_inner:
            remap_inner(clone)
        signature = semantic(clone)
        match = next((i + 1 for i, existing in enumerate(target_items)
                      if semantic(existing) == signature), None)
        if match is None:
            target_items = append_palette(target_root, palette, [clone])
            match = len(target_items)
        result[index] = match
    return result


def append_palette(root, palette, additions):
    for item in additions:
        items = direct(root, palette)
        if items:
            root.insert(root.index(items[-1]) + 1, item)
        else:
            root.append(item)
    return direct(root, palette)


def read_refs(nodes, names):
    refs = set()
    for node in nodes:
        for descendant in node.iter():
            if local_name(descendant) in names:
                value = text_int(descendant)
                if value is not None:
                    refs.add(value)
    return refs


def map_refs(nodes, names, mapping, label):
    for node in nodes:
        for descendant in node.iter():
            if local_name(descendant) not in names or descendant.text is None:
                continue
            value = text_int(descendant)
            if value is None:
                continue
            if value not in mapping:
                raise EditError(f"Нет отображения ссылки {label}={value}")
            descendant.text = str(mapping[value])


def collect_format_refs(nodes):
    return read_refs(nodes, {"f", "formatIndex"})


def collect_column_ids(nodes):
    return {node.text.strip() for root in nodes for node in root.iter()
            if local_name(node) == "columnsID" and node.text and node.text.strip()}


def columns_id(column_set):
    node = child(column_set, "id")
    return node.text.strip() if node is not None and node.text else None


def remap_columns(source_root, target_root, copied_nodes, source_area):
    referenced = collect_column_ids(copied_nodes + [source_area])
    source_sets = {columns_id(item): item for item in direct(source_root, "columns") if columns_id(item)}
    target_sets = {columns_id(item): item for item in direct(target_root, "columns") if columns_id(item)}
    mapping = {}
    added = []
    for source_id in sorted(referenced):
        source_set = source_sets.get(source_id)
        if source_set is None:
            raise EditError(f"Исходный columnsID {source_id!r} не найден")
        target_set = target_sets.get(source_id)
        if target_set is not None and semantic(target_set) == semantic(source_set):
            mapping[source_id] = source_id
            continue
        if target_set is not None:
            equivalent = next((columns_id(item) for item in target_sets.values()
                               if semantic(item, omit_direct=("id",)) ==
                               semantic(source_set, omit_direct=("id",))), None)
            new_id = equivalent or str(uuid4())
            if not equivalent:
                clone = copy.deepcopy(source_set)
                child(clone, "id").text = new_id
                added.append(clone)
                target_sets[new_id] = clone
        else:
            equivalent = next((columns_id(item) for item in target_sets.values()
                               if semantic(item, omit_direct=("id",)) ==
                               semantic(source_set, omit_direct=("id",))), None)
            if equivalent:
                new_id = equivalent
            else:
                new_id = source_id
                clone = copy.deepcopy(source_set)
                added.append(clone)
                target_sets[new_id] = clone
        mapping[source_id] = new_id
    for clone in added:
        sets = direct(target_root, "columns")
        if sets:
            target_root.insert(target_root.index(sets[-1]) + 1, clone)
        else:
            target_root.insert(0, clone)
    for node in copied_nodes + [source_area]:
        for ref in node.iter():
            if local_name(ref) == "columnsID" and ref.text and ref.text.strip():
                value = ref.text.strip()
                if value not in mapping:
                    raise EditError(f"Не удалось сопоставить columnsID {value!r}")
                ref.text = mapping[value]
    return added


def copy_named_area(source_root, target_root, source_area_item, begin, end,
                    insert_at, new_name, source_rows, source_merges):
    source_item = source_area_item
    source_area = child(source_item, "area")
    count = end - begin + 1
    copied_rows = collect_rows(source_root, begin, end, insert_at)
    copied_merges = collect_merges(source_root, begin, end, insert_at)
    copied_named = copy.deepcopy(source_item)
    name_node = child(copied_named, "name")
    if new_name:
        name_node.text = new_name
    area = child(copied_named, "area")
    set_int(area, "beginRow", insert_at)
    set_int(area, "endRow", insert_at + count - 1)
    copied_nodes = copied_rows + copied_merges
    copied_columns = remap_columns(source_root, target_root, copied_nodes, area)
    palette_nodes = copied_nodes + copied_columns

    source_formats = palette_items(source_root, "format")
    source_fonts = palette_items(source_root, "font")
    source_lines = palette_items(source_root, "line")
    format_refs = collect_format_refs(palette_nodes)
    referenced_formats = [source_formats[i - 1] for i in sorted(format_refs) if i > 0 and i <= len(source_formats)]
    if any(i > len(source_formats) for i in format_refs):
        invalid = min(i for i in format_refs if i > len(source_formats))
        raise EditError(f"Ссылка format={invalid} вне исходной палитры ({len(source_formats)})")
    font_refs = read_refs(referenced_formats, {"font"})
    line_refs = read_refs(referenced_formats, LINE_REFS)

    font_map = palette_map(source_fonts, target_root, "font", font_refs)
    line_map = palette_map(source_lines, target_root, "line", line_refs)

    def remap_format_palette(item):
        map_refs([item], {"font"}, font_map, "font")
        map_refs([item], LINE_REFS, line_map, "line")

    format_map = palette_map(source_formats, target_root, "format", format_refs, remap_format_palette)
    map_refs(palette_nodes, {"f", "formatIndex"}, format_map, "format")

    # Рисунки/графические объекты не копируются: не допускаем потери их зависимостей.
    if any(local_name(node) in {"pictureIndex", "pict", "picture", "drawingIndex"}
           for root in palette_nodes for node in root.iter()):
        raise EditError("Область содержит графический объект; его перенос этим инструментом не поддержан")
    return count, copied_rows, copied_merges, copied_named


def insert_section_node(root, node, section, later_sections):
    existing = direct(root, section)
    if existing:
        position = root.index(existing[-1]) + 1
    else:
        later = set(later_sections)
        position = next((i for i, current in enumerate(root)
                         if local_name(current) in later), len(root))
    root.insert(position, node)


def insert_nodes(root, nodes, before_row):
    if not nodes:
        return
    rows = direct(root, "rowsItem")
    anchor = next((item for item, start, _ in rows_indexed(root)
                   if start >= before_row), None)
    if anchor is not None:
        position = root.index(anchor)
    elif rows:
        position = root.index(rows[-1]) + 1
    else:
        # После таблиц колонок, перед drawing/прочими секциями.
        columns = direct(root, "columns")
        position = root.index(columns[-1]) + 1 if columns else 0
    for node in sorted(nodes, key=lambda x: value_int(x, "index", value_int(x, "r", 0))):
        root.insert(position, node)
        position += 1


def validate_result(root):
    height = get_height(root)
    for _, start, end in rows_indexed(root):
        if end >= height:
            raise EditError(f"rowsItem {start}..{end} выходит за height={height}")
    for merge in direct(root, "merge"):
        row = value_int(merge, "r")
        if row is not None and row != -1:
            span = value_int(merge, "h", 0)
            if row + span >= height:
                raise EditError(f"Объединение строки {row} выходит за height={height}")
    for item in direct(root, "namedItem"):
        area = child(item, "area")
        if area is None:
            continue
        for key in ("beginRow", "endRow"):
            value = value_int(area, key)
            if value is not None and value != -1 and value >= height:
                raise EditError(f"{key}={value} именованной области выходит за height={height}")
    format_count = len(direct(root, "format"))
    for item in direct(root, "rowsItem"):
        for node in item.iter():
            if local_name(node) in ("f", "formatIndex"):
                value = text_int(node)
                if value is not None and value > format_count:
                    raise EditError(f"Ссылка format={value} вне итоговой палитры ({format_count})")


def apply_copy_area(target_root, source_root, area_name, insert_at, new_name=None):
    source_item, source_area, begin, end = find_named_area(source_root, area_name)
    count = end - begin + 1
    target_height = get_height(target_root)
    if insert_at < 0 or insert_at > target_height:
        raise EditError(f"-InsertBefore должен быть в диапазоне 0..{target_height}")
    target_name = new_name or area_name
    if any((child(item, "name") is not None and child(item, "name").text == target_name)
           for item in direct(target_root, "namedItem")):
        raise EditError(f"В target уже есть именованная область {target_name!r}")
    for drawing in direct(source_root, "drawing"):
        b, e = value_int(drawing, "beginRow"), value_int(drawing, "endRow")
        if b is None or e is None or b == -1 or e == -1 or not (e < begin or b > end):
            raise EditError("Исходная область пересекает drawing; перенос рисунков не поддержан")
    for candidate in direct(source_root, "namedItem"):
        if candidate is source_item:
            continue
        area = child(candidate, "area")
        if area is None:
            continue
        b, e = value_int(area, "beginRow"), value_int(area, "endRow")
        if b is not None and e is not None and b != -1 and e != -1 and not (e < begin or b > end):
            raise EditError("В исходном диапазоне есть другие namedItem; перенесите их отдельно")

    # Сначала готовим и валидируем импортируемые узлы, затем меняем целевое дерево.
    count, new_rows, new_merges, new_named = copy_named_area(
        source_root, target_root, source_item, begin, end, insert_at, new_name,
        direct(source_root, "rowsItem"), direct(source_root, "merge"))
    shift_target_rows(target_root, insert_at, count)
    shift_target_ranges(target_root, insert_at, count)
    set_int(target_root, "height", target_height + count)
    vg_rows = value_int(target_root, "vgRows")
    if vg_rows is not None:
        set_int(target_root, "vgRows", vg_rows + count)
    else:
        set_int(target_root, "vgRows", target_height + count)
    insert_nodes(target_root, new_rows, insert_at)
    # Merges and named areas follow rows in the MXL root structure.
    for merge in new_merges:
        insert_section_node(target_root, merge, "merge", ("namedItem", "line", "font", "format"))
    insert_section_node(target_root, new_named, "namedItem", ("line", "font", "format"))
    validate_result(target_root)
    return {
        "area": area_name,
        "targetArea": new_name or area_name,
        "sourceRows": f"{begin}..{end}",
        "insertBefore": insert_at,
        "rowsInserted": count,
        "rowItemsCopied": len(new_rows),
        "mergesCopied": len(new_merges),
        "height": target_height + count,
    }


def ci_parse_args(parser, argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    names = {opt.lower(): opt for action in parser._actions for opt in action.option_strings}
    for i, token in enumerate(argv):
        if token.startswith("-") and token.lower() in names:
            argv[i] = names[token.lower()]
    return parser.parse_args(argv)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="mxl-edit.py",
        description="Безопасно вставить строки именованной области из одного MXL в другой.",
        allow_abbrev=False)
    parser.add_argument("-TargetPath", required=True, help="целевой Template.xml")
    parser.add_argument("-SourcePath", required=True, help="исходный Template.xml")
    parser.add_argument("-Area", required=True, help="имя именованной области в исходном MXL")
    parser.add_argument("-InsertBefore", required=True, type=int,
                        help="нулевой индекс строки target, перед которой вставить область")
    parser.add_argument("-NewAreaName", default=None, help="новое имя области в target; по умолчанию исходное")
    parser.add_argument("-OutputPath", default=None, help="новый файл результата (по умолчанию <target>.edited.xml)")
    parser.add_argument("-InPlace", action="store_true", help="заменить target после создания резервной копии")
    parser.add_argument("-DryRun", action="store_true", help="проверить операцию, не записывая файл")
    return parser


def write_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = ci_parse_args(build_parser(), argv)
    target_path, source_path = Path(args.TargetPath), Path(args.SourcePath)
    if os.path.abspath(target_path) == os.path.abspath(source_path):
        print("ОШИБКА: source и target должны быть разными файлами", file=sys.stderr)
        return 2
    if args.InPlace and args.OutputPath:
        print("ОШИБКА: -InPlace и -OutputPath несовместимы", file=sys.stderr)
        return 2
    try:
        target_root, target_bytes = parse_xml(target_path)
        source_root, source_bytes = parse_xml(source_path)
        summary = apply_copy_area(target_root, source_root, args.Area,
                                  args.InsertBefore, args.NewAreaName)
        output_bytes = serialize(target_root, target_bytes)
        # Финальная повторная проверка разбора и структурных границ до записи.
        final_root = etree.fromstring(output_bytes, etree.XMLParser(resolve_entities=False, no_network=True))
        validate_result(final_root)
        if args.InPlace:
            output_path = target_path
        else:
            output_path = Path(args.OutputPath) if args.OutputPath else target_path.with_name(
                target_path.stem + ".edited" + target_path.suffix)
            if os.path.abspath(output_path) == os.path.abspath(target_path):
                raise EditError("Для замены исходного target укажите -InPlace")
            if output_path.exists() and not args.DryRun:
                raise EditError(f"Файл результата уже существует: {output_path}")
        print("План MXL-редактирования:")
        for key, value in summary.items():
            print(f"  {key}: {value}")
        if args.DryRun:
            print("Режим: DryRun; файлы не изменены")
            return 0
        if args.InPlace:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup = target_path.with_name(target_path.name + ".bak." + stamp)
            suffix = 1
            while backup.exists():
                backup = target_path.with_name(target_path.name + f".bak.{stamp}.{suffix}")
                suffix += 1
            backup.write_bytes(target_bytes)
            print(f"Резервная копия: {backup}")
        write_atomic(output_path, output_bytes)
        print(f"Результат: {output_path}")
        return 0
    except (EditError, OSError, ValueError) as exc:
        print(f"ОШИБКА: {exc}; исходный файл не изменён", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
