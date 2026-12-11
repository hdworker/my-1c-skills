#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cfe-build - сборка расширения конфигурации 1С (CFE) из XML-исходников.

Пайплайн по умолчанию (режим ibcmd):
    infobase create -> extension create -> config import -> config check -> config save

Опции:
    -SeedCfe <path.cfe>  вместо extension create расширение сначала загружается из
                         готового .cfe (load -> check -> apply), затем импорт XML.
    -Mode designer       ветка Designer: LoadConfigFromFiles -> DumpCfg; вердикт по
                         четырём сигналам: код возврата, /DumpResult, журнал, файл.
    -Verify              после сборки CFE загружается в свежую базу, применяется и
                         выгружается в XML; сверяются имя и версия расширения.
    -CommitDir <path>    каталог зеркала XML (по умолчанию D:\\Общая 1с\\Grishin1C\\_COMMIT,
                         переопределяется переменной окружения ONEC_COMMIT_DIR).
    -NoMirror            не обновлять зеркало XML после сборки (-NoCommit сохранён как псевдоним).

После успешной сборки XML-исходники расширения зеркалируются в
<CommitDir>/<ИмяРасширения> (папка всегда содержит последнюю версию в формате XML,
лишние файлы удаляются). Описание версии пишется в <CommitDir>/_meta/<Имя>.json.
Статус зеркала (updated/skipped/error) выводится и записывается в JSON и EXPORTS.md;
сбой зеркалирования не отменяет собранный .cfe.

Рабочая база - временная файловая (в каталоге -BasePath или %TEMP%). Базы проекта
(test5/test6) не используются, в рабочую базу ничего не применяется.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

NS = "http://v8.1c.ru/8.3/MDClasses"
Q = "{" + NS + "}"

EXIT_OK = 0
EXIT_STEP = 1
EXIT_ARGS = 2
EXIT_TIMEOUT = 3

IS_WIN = os.name == "nt"
IB = "ibcmd.exe" if IS_WIN else "ibcmd"
DESIGNER = "1cv8.exe" if IS_WIN else "1cv8"

NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё0-9_]*$")
VER_RE = re.compile(r"\d+\.\d+\.\d+\.\d+")
LOG_ERROR_RE = re.compile(r"(?i)(ошибк|error|не удалось|failed|недопустим)")


class BuildError(Exception):
    def __init__(self, code, message, detail=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail or []


# --------------------------------------------------------------------------- #
#  Вспомогательные функции
# --------------------------------------------------------------------------- #

def eprint(*parts):
    print(*parts, file=sys.stderr)


def fmt_ms(ms):
    return f"{ms / 1000:.1f} с" if ms >= 1000 else f"{ms} мс"


def decode_bytes(data):
    if not data:
        return ""
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def read_text(path):
    try:
        with open(path, "rb") as fh:
            return decode_bytes(fh.read()).lstrip("\ufeff")
    except OSError:
        return ""


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def _cc_export_log(kind, name, target, operation, source=""):
    """Запись в EXPORTS.md проекта (журнал выгрузок и сборок); нет помощника - молча пропускаем."""
    helper = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "_shared", "export_log.py")
    if not os.path.isfile(helper):
        return
    cmd = [sys.executable, helper, "add", "--kind", kind, "--name", name,
           "--target", target, "--operation", operation]
    if source:
        cmd += ["--source", source]
    try:
        subprocess.run(cmd, check=False, capture_output=True, text=True, timeout=30)
    except Exception:
        pass


def run_commit_mirror(summary, args):
    """Обновить зеркало XML в _COMMIT (см. _shared/commit_mirror.py)."""
    helper = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "_shared", "commit_mirror.py")
    if not os.path.isfile(helper):
        return {"ok": False, "error": "нет помощника: %s" % helper}
    out_json = os.path.join(tempfile.mkdtemp(prefix="cfe-commit-"), "commit.json")
    cmd = [sys.executable, helper,
           "-SourceDir", summary["source"],
           "-Cfe", summary["output"]["path"],
           "-Operation", "cfe-build",
           "-Quiet",
           "-Json", out_json]
    if args.commit_dir:
        cmd += ["-CommitDir", args.commit_dir]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    data = {}
    if os.path.isfile(out_json):
        try:
            with open(out_json, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
    if proc.returncode != 0 or not data.get("ok"):
        error = (data.get("error") or proc.stderr.strip() or proc.stdout.strip()
                 or "код %d" % proc.returncode)
        return {"ok": False, "error": error}
    return data


def expected_mirror_target(name, args):
    """Путь XML-зеркала, даже если его обновление отключено или завершилось ошибкой."""
    root = (args.commit_dir or os.environ.get("ONEC_COMMIT_DIR")
            or r"D:\Общая 1с\Grishin1C\_COMMIT")
    return os.path.join(root, name)


def mirror_log_operation(status):
    return {
        "updated": "cfe-build-mirror",
        "skipped": "cfe-build-mirror-skipped",
        "error": "cfe-build-mirror-error",
    }[status]


def tail_lines(text, limit=15):
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines[-limit:]


def kill_tree(proc):
    """Остановить процесс и его потомков (таймаут операции)."""
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, timeout=30)
        else:
            os.killpg(os.getpgid(proc.pid), 9)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def safe_rmtree(path, base_path=None):
    """Удалить только каталог, созданный этим запуском."""
    target = os.path.abspath(path)
    temp_root = os.path.abspath(tempfile.gettempdir())
    allowed = False
    try:
        if os.path.commonpath([target, temp_root]) == temp_root and "cfe-build-" in os.path.basename(target):
            allowed = True
    except ValueError:
        pass
    if not allowed and base_path:
        base = os.path.abspath(base_path)
        try:
            allowed = os.path.commonpath([target, base]) == base and target != base
        except ValueError:
            allowed = False
    if allowed and os.path.isdir(target):
        shutil.rmtree(target, ignore_errors=True)
    return allowed


# --------------------------------------------------------------------------- #
#  Платформа
# --------------------------------------------------------------------------- #

def read_project_registry():
    cur = os.path.abspath(os.getcwd())
    while True:
        candidate = os.path.join(cur, ".v8-project.json")
        if os.path.isfile(candidate):
            try:
                with open(candidate, "r", encoding="utf-8-sig") as fh:
                    return json.load(fh)
            except (OSError, ValueError):
                return None
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _version_key(name):
    m = VER_RE.search(name)
    return tuple(int(x) for x in m.group(0).split(".")) if m else (0, 0, 0, 0)


def find_platform(v8path_arg):
    candidates = []
    if v8path_arg:
        raw = os.path.abspath(os.path.expanduser(v8path_arg))
        if os.path.isfile(raw):
            candidates.append(os.path.dirname(raw))
        else:
            candidates.append(raw)
            candidates.append(os.path.join(raw, "bin"))

    registry = read_project_registry() or {}
    if registry.get("v8path"):
        candidates.append(registry["v8path"])

    if IS_WIN:
        roots = [os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "1cv8")]
    else:
        roots = ["/opt/1cv8", "/opt/1C/v8.3"]
    for root in roots:
        if not os.path.isdir(root):
            continue
        versions = [d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))]
        for ver in sorted(versions, key=_version_key, reverse=True):
            candidates.append(os.path.join(root, ver, "bin"))

    for cand in candidates:
        ibcmd = os.path.join(cand, IB)
        designer = os.path.join(cand, DESIGNER)
        if os.path.isfile(ibcmd) or os.path.isfile(designer):
            ver = _version_key(os.path.basename(os.path.dirname(cand)))
            if ver == (0, 0, 0, 0):
                ver = _version_key(cand)
            return {
                "bin": cand,
                "ibcmd": ibcmd if os.path.isfile(ibcmd) else None,
                "designer": designer if os.path.isfile(designer) else None,
                "version": ".".join(str(x) for x in ver) if ver != (0, 0, 0, 0) else "",
            }
    return None


# --------------------------------------------------------------------------- #
#  Исходники расширения
# --------------------------------------------------------------------------- #

def resolve_source(src_arg):
    path = os.path.abspath(os.path.expanduser(src_arg))
    if os.path.isfile(path):
        if os.path.basename(path).lower() == "configuration.xml":
            return os.path.dirname(path), path
        raise BuildError(EXIT_ARGS, f"-SourceDir: ожидается каталог исходников или Configuration.xml, получено {path}")
    if not os.path.isdir(path):
        raise BuildError(EXIT_ARGS, f"-SourceDir: каталог не найден: {path}")
    cfg = os.path.join(path, "Configuration.xml")
    if not os.path.isfile(cfg):
        raise BuildError(EXIT_ARGS, f"-SourceDir: нет Configuration.xml в {path}")
    return path, cfg


def load_extension_props(cfg_path):
    try:
        root = ET.parse(cfg_path).getroot()
    except ET.ParseError as exc:
        raise BuildError(EXIT_ARGS, f"Configuration.xml не разобран: {exc}")
    if root.tag == Q + "MetaDataObject":
        config = root.find(Q + "Configuration")
        if config is None:
            raise BuildError(EXIT_ARGS, "Configuration.xml: нет узла Configuration")
    elif root.tag == Q + "Configuration":
        config = root
    else:
        raise BuildError(EXIT_ARGS, f"Configuration.xml: корень {root.tag}, ожидался {Q}MetaDataObject")
    props = config.find(Q + "Properties")
    if props is None:
        raise BuildError(EXIT_ARGS, "Configuration.xml: нет узла Properties")
    data = {"uuid": config.get("uuid", "")}
    for tag in ("Name", "NamePrefix", "Version", "ConfigurationExtensionPurpose",
                "DefaultLanguage", "ConfigurationExtensionCompatibilityMode"):
        node = props.find(Q + tag)
        data[tag] = (node.text or "").strip() if node is not None else ""
    return data


PURPOSE_MAP = {"addon": "add-on", "customization": "customization", "patch": "patch"}


def derive_prefix(name, xml_prefix):
    if xml_prefix and NAME_RE.match(xml_prefix):
        return xml_prefix
    clean = re.sub(r"[^A-Za-zА-Яа-яЁё0-9_]", "", name) or "Ext"
    return clean[:3] + "_"


# --------------------------------------------------------------------------- #
#  Запуск внешних команд
# --------------------------------------------------------------------------- #

class Runner:
    def __init__(self, timeout):
        self.timeout = timeout
        self.steps = []

    def run(self, key, label, cmd, index, total, timeout=None):
        limit = timeout or self.timeout
        started = time.perf_counter()
        popen_kwargs = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        if IS_WIN:
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            popen_kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
        except FileNotFoundError:
            raise BuildError(EXIT_ARGS, f"не найден исполняемый файл: {cmd[0]}")

        timed_out = False
        try:
            raw, _ = proc.communicate(timeout=limit)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
            try:
                raw, _ = proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                raw = b""
        ms = int((time.perf_counter() - started) * 1000)
        text = decode_bytes(raw or b"")
        step = {
            "key": key, "label": label, "cmd": cmd, "exit": proc.returncode,
            "ms": ms, "timed_out": timed_out, "output": text, "ok": False,
        }
        self.steps.append(step)
        status = "таймаут" if timed_out else ("ok" if proc.returncode == 0 else f"код {proc.returncode}")
        print(f"[{index}/{total}] {label:<26} {status:>10}  {fmt_ms(ms):>8}")
        return step


def run_required(runner, key, label, cmd, index, total, tolerate=None, tolerate_msg=None):
    step = runner.run(key, label, cmd, index, total)
    if step["timed_out"]:
        raise BuildError(EXIT_TIMEOUT,
                         f"таймаут операции «{label}» ({runner.timeout} с); процесс остановлен",
                         tail_lines(step["output"]))
    if step["exit"] != 0:
        if tolerate and tolerate.search(step["output"]):
            step["ok"] = True
            step["tolerated"] = True
            print(f"        {tolerate_msg or '(шаг уже выполнен ранее - пропущен)'}")
            return step
        raise BuildError(EXIT_STEP, f"шаг «{label}» завершился с кодом {step['exit']}",
                         tail_lines(step["output"]))
    step["ok"] = True
    return step


# --------------------------------------------------------------------------- #
#  Вердикт Designer
# --------------------------------------------------------------------------- #

def designer_errors(log_text):
    errors = []
    for line in log_text.splitlines():
        line = line.strip()
        if not line or not LOG_ERROR_RE.search(line):
            continue
        low = line.lower()
        if "ошибок не" in low or "без ошибок" in low or "ошибок: 0" in low or "ошибок 0" in low:
            continue
        errors.append(line)
    return errors


def run_designer(runner, key, label, cmd, index, total, res_file, log_file, artifact=None):
    step = runner.run(key, label, cmd, index, total)
    signals = {"exit": step["exit"], "dumpresult": None, "log_errors": [], "artifact": None}
    if step["timed_out"]:
        raise BuildError(EXIT_TIMEOUT,
                         f"таймаут Designer «{label}» ({runner.timeout} с); процесс остановлен",
                         tail_lines(step["output"]))
    if os.path.isfile(res_file):
        signals["dumpresult"] = read_text(res_file).strip()
    log_text = read_text(log_file) if os.path.isfile(log_file) else ""
    signals["log_errors"] = designer_errors(log_text)
    if artifact:
        signals["artifact"] = check_artifact(artifact, time.time() - step["ms"] / 1000.0 - 2)

    ok = (step["exit"] == 0 and signals["dumpresult"] == "0" and not signals["log_errors"]
          and (signals["artifact"] is None or signals["artifact"]["ok"]))
    step["signals"] = signals
    step["ok"] = ok
    if not ok:
        detail = [f"/DumpResult: {signals['dumpresult']}", f"журнал: {log_text.strip()[:400] or 'пуст'}"]
        if signals["log_errors"]:
            detail += signals["log_errors"][-5:]
        raise BuildError(EXIT_STEP, f"Designer «{label}»: вердикт отрицательный (код {step['exit']})", detail)
    return step


# --------------------------------------------------------------------------- #
#  Постусловие и проверка артефакта
# --------------------------------------------------------------------------- #

def check_artifact(path, since_ts):
    info = {"path": os.path.abspath(path), "exists": False, "size": 0, "fresh": False,
            "sha256": None, "ok": False, "reason": ""}
    if not os.path.isfile(path):
        info["reason"] = "файл не создан"
        return info
    info["exists"] = True
    st = os.stat(path)
    info["size"] = st.st_size
    info["fresh"] = st.st_mtime >= (since_ts - 2.0)
    if info["size"] <= 0:
        info["reason"] = "файл пуст (0 байт)"
    elif not info["fresh"]:
        info["reason"] = "файл не обновлён этим запуском"
    else:
        info["ok"] = True
        info["sha256"] = sha256_file(path)
    return info


# --------------------------------------------------------------------------- #
#  Сборка
# --------------------------------------------------------------------------- #

def build(args, state=None):
    src_dir, cfg_path = resolve_source(args.source_dir)
    props = load_extension_props(cfg_path)

    xml_name = props["Name"]
    if not xml_name:
        raise BuildError(EXIT_ARGS, "Configuration.xml: не задано имя расширения (Properties/Name)")
    if not NAME_RE.match(xml_name):
        raise BuildError(EXIT_ARGS, f"Configuration.xml: недопустимое имя расширения «{xml_name}»")
    name = xml_name
    if args.name and args.name != xml_name:
        eprint(f"ВНИМАНИЕ: -Name «{args.name}» не совпадает с именем в Configuration.xml «{xml_name}»; "
               f"используется имя из XML (оно попадает в .cfe)")
    if not NAME_RE.match(name):
        raise BuildError(EXIT_ARGS, f"недопустимое имя расширения «{name}»")

    purpose = (args.purpose or PURPOSE_MAP.get(props["ConfigurationExtensionPurpose"].lower(), "")).lower()
    if purpose not in ("add-on", "customization", "patch"):
        purpose = "add-on"
    prefix = args.name_prefix or derive_prefix(name, props["NamePrefix"])
    if not NAME_RE.match(prefix):
        raise BuildError(EXIT_ARGS, f"недопустимый префикс имён «{prefix}»")

    platform = find_platform(args.v8_path)
    if not platform:
        raise BuildError(EXIT_ARGS, "платформа 1С не найдена: укажи -V8Path <каталог bin>")
    if not platform["ibcmd"]:
        raise BuildError(EXIT_ARGS, f"ibcmd не найден в {platform['bin']} (нужен для создания рабочей базы)")
    if args.mode == "designer" and not platform["designer"]:
        raise BuildError(EXIT_ARGS, f"1cv8 не найден в {platform['bin']}")

    if args.seed_cfe:
        seed = os.path.abspath(os.path.expanduser(args.seed_cfe))
        if not os.path.isfile(seed):
            raise BuildError(EXIT_ARGS, f"-SeedCfe: файл не найден: {seed}")
        args.seed_cfe = seed

    out_path = os.path.abspath(os.path.expanduser(args.output_file))
    if os.path.isdir(out_path):
        raise BuildError(EXIT_ARGS, f"-OutputFile: это каталог: {out_path}")
    if not out_path.lower().endswith(".cfe"):
        eprint(f"ВНИМАНИЕ: -OutputFile «{out_path}» без расширения .cfe")
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

    owned = args.base_path is None
    if args.base_path:
        work = os.path.abspath(os.path.expanduser(args.base_path))
        os.makedirs(work, exist_ok=True)
    else:
        work = tempfile.mkdtemp(prefix="cfe-build-")
    db = os.path.join(work, "db")
    data = os.path.join(work, "data")
    os.makedirs(data, exist_ok=True)
    if state is not None:
        state["work"] = work
        state["owned"] = owned
    reuse = os.path.isfile(os.path.join(db, "1Cv8.1CD"))

    print(f"cfe-build: {name} ({purpose}), исходники {src_dir}")
    print(f"Платформа: {platform['version'] or '?'} ({platform['bin']})")
    print(f"Режим: {args.mode}" + (", seed .cfe" if args.seed_cfe else "")
          + (", verify" if args.verify else ""))
    print(f"Рабочая база: {work}{' (переиспользуется)' if reuse else ''}")

    ibcmd = platform["ibcmd"]
    common = [ibcmd, "config", "--data", data, "--database-path", db] if ibcmd else None
    log_dir = os.path.join(work, "designer")
    os.makedirs(log_dir, exist_ok=True)
    load_log = os.path.join(log_dir, "load.log")
    load_res = os.path.join(log_dir, "load.result")
    dump_log = os.path.join(log_dir, "dump.log")
    dump_res = os.path.join(log_dir, "dump.result")

    plan = []
    if not reuse:
        plan.append({"key": "infobase", "label": "infobase create", "cmd": [
            ibcmd, "infobase", "create", "--data", data, "--database-path", db]})
    if args.seed_cfe:
        plan += [
            {"key": "seed-load", "label": "config load (seed)", "cmd":
                common + ["load", "--extension", name, "--force", args.seed_cfe]},
            {"key": "seed-check", "label": "config check (seed)", "cmd":
                common + ["check", "--extension", name, "--force"]},
            {"key": "seed-apply", "label": "config apply (seed)", "cmd":
                common + ["apply", "--extension", name, "--force", "--dynamic=disable",
                          "--session-terminate=force"],
             "tolerate": re.compile(r"(?i)(контролируем|controlled propert|не совпадает)"),
             "tolerate_msg": "(apply в пустую базу отвергнут контролируемым свойством; импорт продолжается)"},
        ]
    else:
        plan.append({"key": "extension", "label": "extension create", "cmd": [
            ibcmd, "extension", "--data", data, "--database-path", db, "create",
            f"--name={name}", f"--name-prefix={prefix}", f"--purpose={purpose}"],
            "tolerate": re.compile(r"(?i)(уже существ|already exist)")})

    if args.mode == "ibcmd":
        plan += [
            {"key": "import", "label": "config import", "cmd":
                common + ["import", "--extension", name, src_dir]},
            {"key": "check", "label": "config check", "cmd":
                common + ["check", "--extension", name, "--force"]},
            {"key": "save", "label": "config save", "cmd":
                common + ["save", "--extension", name, out_path]},
        ]
    else:
        plan += [
            {"key": "designer-load", "label": "Designer LoadConfigFromFiles", "kind": "designer",
             "cmd": [platform["designer"], "DESIGNER", "/F" + db, "/DisableStartupMessages",
                     "/DisableStartupDialogs", "/LoadConfigFromFiles", src_dir,
                     "-Extension", name, "/Out", load_log, "/DumpResult", load_res]},
            {"key": "designer-dump", "label": "Designer DumpCfg", "kind": "designer",
             "artifact": out_path,
             "cmd": [platform["designer"], "DESIGNER", "/F" + db, "/DisableStartupMessages",
                     "/DisableStartupDialogs", "/DumpCfg", out_path, "-Extension", name,
                     "/Out", dump_log, "/DumpResult", dump_res]},
        ]

    runner = Runner(args.timeout)
    total = len(plan) + (4 if args.verify else 0)
    for index, item in enumerate(plan, start=1):
        if item.get("kind") == "designer":
            res_file = load_res if item["key"] == "designer-load" else dump_res
            log_file = load_log if item["key"] == "designer-load" else dump_log
            run_designer(runner, item["key"], item["label"], item["cmd"], index, total,
                         res_file, log_file, artifact=item.get("artifact"))
        else:
            run_required(runner, item["key"], item["label"], item["cmd"], index, total,
                         tolerate=item.get("tolerate"), tolerate_msg=item.get("tolerate_msg"))

    save_step = next((s for s in runner.steps if s["key"] in ("save", "designer-dump")), None)
    since = time.time() - (save_step["ms"] / 1000.0 + 2) if save_step else time.time() - 5
    artifact = check_artifact(out_path, since)
    if not artifact["ok"]:
        raise BuildError(EXIT_STEP, f"CFE не собран: {artifact['reason']}", [artifact["path"]])

    verify = None
    if args.verify:
        verify = run_verify(args, platform, work, name, props, out_path, runner, total, len(plan))

    total_ms = sum(s["ms"] for s in runner.steps)
    summary = {
        "ok": True,
        "mode": args.mode,
        "seed_cfe": args.seed_cfe,
        "source": src_dir,
        "extension": {"name": name, "purpose": purpose, "prefix": prefix,
                      "version": props["Version"], "uuid": props["uuid"]},
        "platform": platform,
        "work": work,
        "work_kept": bool(args.base_path or args.keep_base),
        "output": artifact,
        "steps": [{k: s[k] for k in ("key", "label", "exit", "ms", "ok")} for s in runner.steps],
        "total_ms": total_ms,
        "verify": verify,
    }
    return summary


def run_verify(args, platform, work, name, props, out_path, runner, total, index):
    vdb = os.path.join(work, "verify-db")
    vdata = os.path.join(work, "verify-data")
    vexp = os.path.join(work, "verify-src")
    os.makedirs(vdata, exist_ok=True)
    ibcmd = platform["ibcmd"]
    steps = [
        ("verify-infobase", "verify: infobase create", [ibcmd, "infobase", "create",
                                                       "--data", vdata, "--database-path", vdb]),
        ("verify-load", "verify: load CFE", [ibcmd, "config", "--data", vdata, "--database-path", vdb,
                                            "load", "--extension", name, "--force", out_path]),
        ("verify-check", "verify: check CFE", [ibcmd, "config", "--data", vdata, "--database-path", vdb,
                                              "check", "--extension", name, "--force"]),
        ("verify-export", "verify: export XML", [ibcmd, "config", "--data", vdata, "--database-path", vdb,
                                                "export", "--extension", name, "--force", vexp]),
    ]
    result = {"ok": False, "name": None, "version": None, "checks": []}
    for offset, (key, label, cmd) in enumerate(steps, start=1):
        step = runner.run(key, label, cmd, index + offset, total)
        if step["timed_out"] or step["exit"] != 0:
            result["checks"].append({"step": key, "ok": False,
                                     "detail": tail_lines(step["output"], 5)})
            return result
    exported = os.path.join(vexp, "Configuration.xml")
    if not os.path.isfile(exported):
        result["checks"].append({"step": "verify-export", "ok": False,
                                 "detail": [f"нет {exported}"]})
        return result
    got = load_extension_props(exported)
    result["name"] = got["Name"]
    result["version"] = got["Version"]
    checks = [
        {"check": "имя", "expected": name, "actual": got["Name"], "ok": got["Name"] == name},
        {"check": "версия", "expected": props["Version"], "actual": got["Version"],
         "ok": got["Version"] == props["Version"]},
    ]
    result["checks"] = checks
    result["ok"] = all(c["ok"] for c in checks)
    return result


# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #

def ci_parse_args(parser, argv=None):
    """Имена параметров и значения choices регистронезависимы (как в PowerShell)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    names = {opt.lower(): opt for action in parser._actions for opt in action.option_strings}
    choices = {}
    for action in parser._actions:
        if action.choices:
            choices[action.dest] = {str(c).lower(): str(c) for c in action.choices}
    for i, token in enumerate(argv):
        if token.startswith("-") and token.lower() in names:
            argv[i] = names[token.lower()]
        elif token.lower() in ("--help", "-h", "-?"):
            argv[i] = "-h"
    parsed = parser.parse_args(argv)
    for dest, mapping in choices.items():
        value = getattr(parsed, dest, None)
        if isinstance(value, str):
            setattr(parsed, dest, mapping.get(value.lower(), value))
    return parsed


def build_parser():
    p = argparse.ArgumentParser(
        prog="cfe-build.py",
        description="Сборка расширения конфигурации 1С (CFE) из XML-исходников во временной базе.",
        add_help=True, allow_abbrev=False)
    p.add_argument("-SourceDir", dest="source_dir", required=True,
                   help="каталог XML-исходников расширения или его Configuration.xml")
    p.add_argument("-OutputFile", dest="output_file", required=True, help="путь к собираемому .cfe")
    p.add_argument("-Name", dest="name", default=None,
                   help="имя расширения (по умолчанию из Configuration.xml)")
    p.add_argument("-SeedCfe", dest="seed_cfe", default=None,
                   help="готовый .cfe для seed: load -> check -> apply перед импортом")
    p.add_argument("-BasePath", dest="base_path", default=None,
                   help="каталог рабочей базы (по умолчанию временный, удаляется)")
    p.add_argument("-V8Path", dest="v8_path", default=None,
                   help="каталог bin платформы или путь к 1cv8.exe/ibcmd.exe")
    p.add_argument("-Timeout", dest="timeout", type=int, default=300,
                   help="таймаут одной операции, секунд (по умолчанию 300)")
    p.add_argument("-Mode", dest="mode", default="ibcmd", choices=["ibcmd", "designer"],
                   help="ibcmd (по умолчанию) или designer")
    p.add_argument("-Purpose", dest="purpose", default=None, choices=["add-on", "customization", "patch"],
                   help="назначение расширения (по умолчанию из Configuration.xml)")
    p.add_argument("-NamePrefix", dest="name_prefix", default=None,
                   help="префикс имён (по умолчанию из Configuration.xml)")
    p.add_argument("-Verify", dest="verify", action="store_true",
                   help="после сборки загрузить CFE в свежую базу и сверить XML-выгрузку")
    p.add_argument("-KeepBase", dest="keep_base", action="store_true",
                   help="не удалять временную рабочую базу")
    p.add_argument("-Json", dest="json", default=None, help="записать сводку в JSON")
    p.add_argument("-NoLog", dest="no_log", action="store_true",
                   help="не писать сборку в EXPORTS.md проекта")
    p.add_argument("-CommitDir", dest="commit_dir", default=None,
                   help="каталог зеркала XML (по умолчанию ONEC_COMMIT_DIR или "
                        "D:\\Общая 1с\\Grishin1C\\_COMMIT)")
    p.add_argument("-NoCommit", "-NoMirror", dest="no_commit", action="store_true",
                   help="не обновлять зеркало XML после сборки (-NoCommit сохранён для совместимости)")
    return p


def write_json(path, data):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as exc:
        eprint(f"ВНИМАНИЕ: не удалось записать JSON {path}: {exc}")


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = ci_parse_args(build_parser(), argv)
    if args.timeout < 5:
        eprint("ОШИБКА: -Timeout должен быть не меньше 5 секунд")
        return EXIT_ARGS

    started = time.perf_counter()
    summary = None
    state = {"work": None, "owned": False}
    try:
        summary = build(args, state)
    except BuildError as exc:
        eprint(f"ОШИБКА: {exc.message}")
        for line in exc.detail:
            eprint(f"    {line}")
        if args.json:
            write_json(args.json, {"ok": False, "exit": exc.code, "error": exc.message,
                                   "detail": exc.detail, "args": vars(args)})
        return exc.code
    finally:
        if state["owned"] and not args.keep_base:
            safe_rmtree(state["work"], base_path=args.base_path)

    elapsed = int((time.perf_counter() - started) * 1000)
    art = summary["output"]
    print()
    print(f"Итог: {summary['extension']['name']} v{summary['extension']['version'] or '?'} — "
          f"{art['path']}")
    print(f"      {art['size']} Б, sha256 {art['sha256'][:16]}…, "
          f"операции {fmt_ms(summary['total_ms'])}, всего {fmt_ms(elapsed)}")
    if summary["verify"]:
        v = summary["verify"]
        if v["ok"]:
            print(f"Проверка: CFE загружен в пустую базу и выгружен в XML — "
                  f"имя и версия совпадают ({v['name']} v{v['version']})")
        else:
            print("Проверка: CFE не прошёл контрольную загрузку/выгрузку")
            for check in v["checks"]:
                print(f"      {check}")
    if summary["work_kept"]:
        print(f"Рабочая база сохранена: {summary['work']}")
    extension_name = summary["extension"]["name"]
    mirror_target = expected_mirror_target(extension_name, args)
    if args.no_commit:
        summary["mirror"] = {
            "status": "skipped", "ok": False, "target": mirror_target,
            "reason": "disabled by -NoMirror/-NoCommit",
        }
        print(f"Зеркало XML: пропущено по флагу -NoMirror/-NoCommit ({mirror_target})")
    else:
        summary["commit"] = run_commit_mirror(summary, args)
        commit = summary["commit"]
        if commit.get("ok"):
            summary["mirror"] = {
                "status": "updated", "ok": True,
                "target": commit.get("target", mirror_target),
                "version": commit.get("version"), "files": commit.get("files"),
                "sourceDir": commit.get("sourceDir", args.source_dir),
            }
            print(f"Зеркало XML: обновлено — {summary['mirror']['target']} "
                  f"(v{commit.get('version') or '?'}, {commit.get('files')} файлов)")
        else:
            summary["mirror"] = {
                "status": "error", "ok": False, "target": mirror_target,
                "error": commit.get("error"),
            }
            eprint(f"ВНИМАНИЕ: зеркало XML: ошибка обновления {mirror_target}: "
                   f"{commit.get('error')}")
    summary["elapsed_ms"] = elapsed
    if not args.no_log:
        _cc_export_log("CFE", os.path.basename(art["path"]), art["path"],
                       "cfe-build", args.source_dir)
        mirror = summary.get("mirror")
        if mirror:
            _cc_export_log("XML", extension_name, mirror["target"],
                           mirror_log_operation(mirror["status"]),
                           mirror.get("sourceDir", args.source_dir))
    if args.json:
        write_json(args.json, summary)
    if args.verify and summary["verify"] and not summary["verify"]["ok"]:
        eprint("ОШИБКА: -Verify: CFE не прошёл контрольную загрузку/выгрузку")
        return EXIT_STEP
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
