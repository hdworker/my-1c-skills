#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""commit_mirror - зеркалирование XML-исходников расширения в общий каталог _COMMIT.

Каталог зеркала по умолчанию:
    D:\\Общая 1с\\Grishin1C\\_COMMIT
Переопределение: -CommitDir <путь> или переменная окружения ONEC_COMMIT_DIR.

Правила:
    * в <CommitDir>/<ИмяРасширения> лежит последняя версия расширения в формате XML;
      состав файлов полностью повторяет SourceDir, лишние файлы удаляются;
    * описание версии пишется в <CommitDir>/_meta/<ИмяРасширения>.json;
    * зеркало не трогает остальные файлы <CommitDir> (например, собранные .cfe/.epf);
    * обновление атомарно: источник копируется во временный каталог, затем
      подменяет текущее зеркало; при сбое старое зеркало восстанавливается.

Вызов из cfe-build выполняется автоматически после успешной сборки.
Отдельный запуск - когда XML-исходники поменялись без сборки (или из другого навыка):

    python commit_mirror.py -SourceDir src\\cfe\\ИмяРасширения -Cfe build\\ИмяРасширения.cfe
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
import xml.etree.ElementTree as ET

DEFAULT_COMMIT_DIR = r"D:\Общая 1с\Grishin1C\_COMMIT"
META_DIR_NAME = "_meta"


class MirrorError(Exception):
    pass


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def read_extension_props(source_dir):
    """Имя и версия расширения из Configuration.xml (без полного разбора формата)."""
    cfg = os.path.join(source_dir, "Configuration.xml")
    if not os.path.isfile(cfg):
        raise MirrorError("нет Configuration.xml: %s" % source_dir)
    try:
        root = ET.parse(cfg).getroot()
    except ET.ParseError as exc:
        raise MirrorError("Configuration.xml не разобран: %s" % exc)

    conf = root
    for child in root:
        if _local(child.tag) == "Configuration":
            conf = child
            break

    props = {}
    for child in conf:
        if _local(child.tag) == "Properties":
            for item in child:
                tag = _local(item.tag)
                if tag in ("Name", "Version") and tag not in props:
                    props[tag] = (item.text or "").strip()
            break
    if not props:
        for el in conf.iter():
            tag = _local(el.tag)
            if tag in ("Name", "Version") and tag not in props:
                props[tag] = (el.text or "").strip()
            if len(props) == 2:
                break
    return cfg, props


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def count_files(root_dir):
    total = 0
    for _base, _dirs, files in os.walk(root_dir):
        total += len(files)
    return total


def write_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")


def mirror(source_dir, commit_dir=None, cfe_path=None, operation="cfe-build"):
    """Обновляет зеркало XML расширения. Возвращает сводку (dict)."""
    src = os.path.abspath(os.path.expanduser(source_dir))
    if not os.path.isdir(src):
        raise MirrorError("каталог исходников не найден: %s" % src)

    cfg, props = read_extension_props(src)
    name = props.get("Name") or ""
    if not name:
        raise MirrorError("Configuration.xml: не задано имя расширения (Properties/Name)")

    commit = os.path.abspath(os.path.expanduser(
        commit_dir or os.environ.get("ONEC_COMMIT_DIR") or DEFAULT_COMMIT_DIR))
    os.makedirs(commit, exist_ok=True)

    target = os.path.abspath(os.path.join(commit, name))
    if os.path.dirname(target) != commit:
        raise MirrorError("некорректный путь зеркала: %s" % target)
    if os.path.abspath(src) == target:
        raise MirrorError("источник и зеркало совпадают: %s" % target)

    token = "%d-%s" % (os.getpid(), uuid.uuid4().hex[:8])
    tmp = os.path.join(commit, ".mirror-tmp-" + token)
    old = os.path.join(commit, ".mirror-old-" + token)

    try:
        shutil.copytree(src, tmp)
        if os.path.isdir(target):
            os.replace(target, old)
        os.replace(tmp, target)
        if os.path.isdir(old):
            shutil.rmtree(old, ignore_errors=True)
    except Exception as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        if not os.path.isdir(target) and os.path.isdir(old):
            try:
                os.replace(old, target)
            except Exception:
                pass
        raise MirrorError("не удалось обновить зеркало %s: %s" % (target, exc))

    meta = {
        "name": name,
        "version": props.get("Version", ""),
        "target": target,
        "sourceDir": src,
        "cfeFile": os.path.abspath(os.path.expanduser(cfe_path)) if cfe_path else "",
        "operation": operation,
        "mirroredAt": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
        "files": count_files(target),
        "configurationSha256": sha256_file(cfg),
    }
    meta_path = os.path.join(commit, META_DIR_NAME, name + ".json")
    try:
        write_json(meta_path, meta)
    except OSError as exc:
        raise MirrorError("зеркало обновлено, но не записан %s: %s" % (meta_path, exc))

    result = dict(meta)
    result["ok"] = True
    result["commitDir"] = commit
    result["metaPath"] = meta_path
    return result


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        prog="commit_mirror.py",
        description="Зеркалирование XML-исходников расширения 1С в каталог _COMMIT.",
        add_help=True, allow_abbrev=False)
    parser.add_argument("-SourceDir", dest="source_dir", required=True,
                        help="каталог XML-исходников расширения или его Configuration.xml")
    parser.add_argument("-CommitDir", dest="commit_dir", default=None,
                        help="каталог зеркала (по умолчанию ONEC_COMMIT_DIR или %s)" % DEFAULT_COMMIT_DIR)
    parser.add_argument("-Cfe", dest="cfe", default=None,
                        help="собранный .cfe этой же сборки (пишется в описание версии)")
    parser.add_argument("-Operation", dest="operation", default="cfe-build",
                        help="кто обновил зеркало (пишется в описание версии)")
    parser.add_argument("-Json", dest="json", default=None, help="записать сводку в JSON")
    parser.add_argument("-Quiet", dest="quiet", action="store_true", help="не печатать сводку")
    args = parser.parse_args(argv)

    source_dir = args.source_dir
    if os.path.isfile(source_dir) and os.path.basename(source_dir).lower() == "configuration.xml":
        source_dir = os.path.dirname(os.path.abspath(source_dir))

    try:
        result = mirror(source_dir, commit_dir=args.commit_dir, cfe_path=args.cfe,
                        operation=args.operation)
    except MirrorError as exc:
        print("ОШИБКА: %s" % exc, file=sys.stderr)
        if args.json:
            try:
                write_json(args.json, {"ok": False, "error": str(exc)})
            except OSError:
                pass
        return 1

    if not args.quiet:
        print("Зеркало XML: %s" % result["target"])
        print("  версия: %s, файлов: %s" % (result["version"] or "?", result["files"]))
    if args.json:
        try:
            write_json(args.json, result)
        except OSError as exc:
            print("ВНИМАНИЕ: не удалось записать JSON %s: %s" % (args.json, exc), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
