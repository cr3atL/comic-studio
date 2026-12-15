"""Offline source evidence for CI. Exit 1 on inconsistencies, 2 on open reviews in strict mode."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import string
import sys
import zipfile

from build_portable_bundle import tool_files
from engines.tool_packages import FFMPEG_NOTICE, PIPER_DLLS
from official_assets import checked_bytes, read_manifest, verify_archive
from portable_update import UpdateError, safe_path
from runtime_inventory import runtime_files, valid_member


SOURCE = Path(__file__).resolve().parent
ROOT = SOURCE.parent
MEDIA_NOTES = "assets/素材授权说明.md"
CATALOG = "assets/commercial_assets.json"
OCR_NOTES = "assets/ocr_models/来源.md"
LICENSES = ("PaddleOCR-LICENSE.txt", "RapidOCR-LICENSE.txt", "RapidOCR-MODEL_LICENSES.md")
SOURCES = {
    "effect": ("effects", ".mov", "Kenney", {"https://kenney.nl/assets/particle-pack"}),
    "transition": ("transitions", ".mov", "Screaming Brain Studios",
                   {"https://opengameart.org/content/animated-transitions-pack"}),
    "sfx": ("sfx", ".wav", "Kenney",
            {"https://kenney.nl/assets/" + name for name in ("impact-sounds", "digital-audio", "rpg-audio")}),
}
RUNTIME_NOTICES = {"PyQt6", "PyQt6-Qt6", "PyQt6-WebEngine", "PyQt6-WebEngine-Qt6",
                   "PyQt6-sip", "Pillow", "opencv-python-headless", "edge-tts", "aiohttp"}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("JSON 有重名字段")
    return result


def _input(path, report):
    data = safe_path(path).read_bytes()
    report["input_sha256"][path.name] = hashlib.sha256(data).hexdigest()
    return data


def _require(ok, issue):
    if not ok:
        raise ValueError(issue)


def _exact(actual, expected, label):
    extra, missing = set(actual) - set(expected), set(expected) - set(actual)
    if extra or missing:
        raise ValueError(f"{label} · 多余 {sorted(extra)} · 缺少 {sorted(missing)}")


def _official(root, report):
    path = root / "assets/official_assets.json"
    # Keep the packer's rules for names and line endings, and reject duplicate JSON keys.
    json.loads(_input(path, report), object_pairs_hook=_unique)
    manifest = read_manifest(path)
    _exact(manifest["archives"], {"media", "ocr"}, "官方附件")
    members, missing, checked = {}, [], 0
    for pack, entries in manifest["packs"].items():
        archive = manifest["archives"][pack]
        _require(type(archive["size"]) is int and archive["size"] > 0
                 and re.fullmatch("[0-9a-f]{64}", archive["sha256"]), f"{pack} 附件摘要格式错误")
        members[pack] = {}
        for entry in entries:
            name = entry["path"]
            _require(valid_member(name) and type(entry["size"]) is int, f"官方素材记录无效 · {name}")
            member = safe_path(root / name)
            if name.endswith((".mov", ".onnx")) and not member.exists():
                missing.append(name)
                status = "not_in_source"
            else:
                checked_bytes(root, entry)
                checked += 1
                status = "verified"
            members[pack][name] = {"size": entry["size"], "sha256": entry["sha256"], "status": status}
    report["official"] = {
        "version": manifest["version"], "declared_archives": manifest["archives"],
        "verified_files": checked, "not_in_source": sorted(missing), "members": members,
    }
    if missing:
        report["needs_review"].append({"scope": "official/binaries", "count": len(missing),
            "reason": "源库未随附的视频和 OCR 权重只登记摘要，发包前需用实际构建输入核验。"})


def _commercial(root, report):
    catalog = json.loads(_input(root / CATALOG, report), object_pairs_hook=_unique)
    notes = _input(root / MEDIA_NOTES, report).decode("utf-8")
    _require("https://creativecommons.org/publicdomain/zero/1.0/" in notes, "素材说明缺少 CC0 1.0 来源")
    _exact(catalog["local_visuals"], {"effect", "transition"}, "本地画面类别")
    groups = {**catalog["local_visuals"], "sfx": catalog["sfx_catalog"]}
    evidence = {}
    for kind, (folder, suffix, creator, urls) in SOURCES.items():
        _require(groups[kind], f"{kind} 缺少素材记录")
        for label, item in groups[kind].items():
            filename = item["filename"]
            path = f"assets/{folder}/{filename}"
            _require(label and valid_member(filename) and "/" not in filename
                     and filename.endswith(suffix) and path not in evidence, f"素材引用无效或重复 · {path}")
            src = item["source"]
            original = src["original"]
            _require(src["creator"] == creator and src["url"] in urls and src["license"] == "CC0-1.0"
                     and creator in notes and src["url"] in notes and valid_member(original.rstrip("/"))
                     and original.endswith({"effect": ".png", "transition": "/", "sfx": ".ogg"}[kind]),
                     f"来源、作者、原件或许可与入库记录不符 · {path}")
            evidence[path] = {"label": label, "creator": creator, "url": src["url"],
                              "original": original, "license": src["license"]}
    for i, rule in enumerate(catalog["director_rules"], 1):
        for kind in SOURCES:
            _require(rule[kind] == "无" or rule[kind] in groups[kind],
                     f"编排规则 {i} 引用了未知的 {kind} 素材 · {rule[kind]}")
    report["commercial"] = {"counts": {k: len(v) for k, v in groups.items()},
                             "rules": len(catalog["director_rules"]), "sources": evidence}
    if "official" in report:
        _exact(report["official"]["members"]["media"], {*evidence, CATALOG, MEDIA_NOTES}, "媒体包和来源目录")


def _baseline(source, report):
    """Cross-check an existing release pin, without claiming to have read the ZIPs."""
    path = source / "release_base.json"
    if "official" not in report:
        return
    base = json.loads(_input(path, report), object_pairs_hook=_unique)
    version = report["official"]["version"]
    if base["version"] != version:
        report["needs_review"].append({"scope": "official/base", "version": base["version"],
            "reason": "当前素材与固定的完整版本不同，需要用对应发布附件核对清单。"})
        return
    for kind, item in report["official"]["declared_archives"].items():
        name = f"comicstudio-{kind}-v{version}.zip"
        _require(base["assets"].get(name) == item, f"附件摘要与同版本基线不符 · {name}")
    _require(base["assets"]["official_assets.json"]["sha256"] == report["input_sha256"]["official_assets.json"],
             "官方清单摘要与同版本基线不符")
    report["official"]["matched_base"] = {"version": version, "commit": base["commit"]}


def _ocr(root, report):
    notes = _input(root / OCR_NOTES, report).decode("utf-8")
    registry = re.search(r"https://github\.com/RapidAI/RapidOCR/blob/[0-9a-f]{40}/python/rapidocr/default_models\.yaml", notes)
    _require(registry, "OCR 缺少固定版本模型注册表")
    models = re.findall(r"https://www\.modelscope\.cn/models/RapidAI/RapidOCR/resolve/v[\d.]+/onnx/[\w/-]+\.onnx", notes)
    dictionaries = re.findall(r"https://github\.com/PaddlePaddle/PaddleOCR/blob/[0-9a-f]{40}/ppocr/utils/dict/\w+\.txt", notes)
    files = {url.rsplit("/", 1)[1]: url for url in models + dictionaries}
    required = {f"{lang}_PP-OCRv4_rec_mobile.onnx" for lang in ("en", "japan", "korean")}
    _exact(files, required | {"ch_PP-OCRv4_det_mobile.onnx", "japan_dict.txt", "korean_dict.txt"}, "OCR 来源")
    english = "".join(c + "\n" for c in string.digits + string.ascii_lowercase + string.ascii_uppercase + " ")
    _require(safe_path(root / "assets/ocr_models/en_dict.txt").read_bytes() == english.encode(), "OCR 英文字典内容不符")
    licenses = []
    for name in LICENSES:
        path = "assets/licenses/" + name
        data = _input(root / path, report).decode("utf-8")
        markers = ("Apache-2.0", "PaddleOCR", "RapidOCR") if name.endswith(".md") else (
            "Apache License", "Version 2.0", "END OF TERMS AND CONDITIONS")
        _require("../licenses/" + name in notes and all(s in data for s in markers), f"OCR 许可文件或引用缺失 · {path}")
        licenses.append(path)
    report["ocr"] = {"registry": registry.group(), "sources": files, "licenses": licenses,
                     "english_dictionary": "verified_63_lines"}
    if "official" in report:
        expected = {"assets/ocr_models/" + name for name in files}
        _exact(report["official"]["members"]["ocr"],
               expected | {OCR_NOTES, "assets/ocr_models/en_dict.txt", *licenses}, "OCR 文件与来源")


def _legacy(root, report):
    old = json.loads(_input(root / "assets/jianying_templates.json", report), object_pairs_hook=_unique)
    sfx = sorted("assets/sfx/" + item["filename"] for item in old["sfx_catalog"].values())
    music = ["assets/bgm/this_far.m4a", "assets/bgm/toji_march.m4a"]
    if "official" in report:
        shared = set(sfx + music) & report["official"]["members"]["media"].keys()
        _require(not shared, f"旧版素材混入官方媒体包 · {sorted(shared)}")
    report["needs_review"].extend([
        {"scope": "legacy/audio", "sfx": sfx, "bgm": music,
         "reason": "旧版音效及音乐未见逐项随包再分发记录，保持在官方包之外。"},
        {"scope": "legacy/jianying", "effects": sorted(old["video_effects"]),
         "transitions": sorted(old["transitions"]),
         "reason": "区分预设引用与本机剪映缓存，补充原生素材的来源和分发范围。"},
    ])


def _inventories(source, report):
    runtime = source / "portable_runtime.sha256"
    tools = source / "portable_tools.sha256"
    for path in (tools, runtime):
        _input(path, report)
    tool_index, runtime_index = tool_files(tools), runtime_files(runtime)
    groups = Counter(name.split("/")[1] for name in tool_index)
    licenses = {name: sha for index in (runtime_index, tool_index) for name, sha in index.items()
                if name.startswith("licenses/") or "/licenses/" in name
                or Path(name).name.upper().startswith(("LICENSE", "NOTICE", "COPYING"))}
    packages = {name.split("/")[1] for name in runtime_index if name.startswith("licenses/")}
    _require(RUNTIME_NOTICES <= packages, f"运行库清单缺少依赖许可 · {sorted(RUNTIME_NOTICES - packages)}")
    report["inventories"] = {
        "tool_files": len(tool_index), "runtime_files": len(runtime_index), "tool_group_files": dict(groups),
        "runtime_notice_groups": sorted(packages), "declared_notices": licenses,
        "generated_ffmpeg_notice_sha256": hashlib.sha256(FFMPEG_NOTICE).hexdigest(),
        "piper_copies": PIPER_DLLS,
    }
    issues = {
        "ffmpeg": "核对具体构建、源码对应关系、分发条款和生成的 SOURCE.txt。",
        "fonts": "逐个核对字体来源、字库授权正文及嵌入和分发条件。",
        "lama_model": "核对 LaMa 权重的上游版本、来源和模型分发记录。",
        "lama_worker": "依赖库的许可文件不能替代擦字程序及其完整依赖的来源记录。",
        "piper": "分别核对 Piper、语音数据、音色权重和复用的运行库。",
        "realesrgan": "分别核对超分程序、推理框架和每组模型权重。",
    }
    for group in sorted(groups):
        prefix = "tools/" + group + "/"
        items = {n: sha for n, sha in tool_index.items() if n.startswith(prefix)
                 and (n.endswith((".ttf", ".pt", ".onnx", ".bin", ".exe")) or "/models/" in n)}
        report["needs_review"].append({"scope": prefix.rstrip("/"), "selected_files": items,
                                       "reason": issues.get(group, "补充组件来源、许可正文及分发记录。")})
    report["needs_review"].append({"scope": "runtime", "reason":
        "运行库清单记录了许可证路径及预期摘要，需核对安装包正文、适用依赖和实际交付方式。"})


def _check_archives(root, directory, report):
    manifest = read_manifest(root / "assets/official_assets.json")
    data = report["official"]
    verified = {}
    for group, entries in manifest["packs"].items():
        archive = f"comicstudio-{group}-v{manifest['version']}.zip"
        path = safe_path(directory / archive)
        verify_archive(path, entries, manifest["archives"][group])
        verified[archive] = len(entries)
    for members in data["members"].values():
        for entry in members.values():
            if entry["status"] == "not_in_source":
                entry["status"] = "verified_in_archive"
    data["verified_archives"] = verified
    data["verified_files"] = sum(verified.values())
    report["needs_review"] = [item for item in report["needs_review"] if item["scope"] != "official/binaries"]


def review(root=ROOT, source=SOURCE, *, pack_dir=None):
    result = {"schema": 1, "input_sha256": {}, "errors": [], "needs_review": [],
              "scope": "仅核对本地入库记录及源库文件。未访问上游、核验发行 ZIP 或执行工具。"}
    for label, check, directory in (("官方清单", _official, root), ("完整包基线", _baseline, source),
                                    ("商用媒体", _commercial, root),
                                    ("OCR", _ocr, root), ("旧素材", _legacy, root),
                                    ("工具和运行库", _inventories, source)):
        try:
            check(directory, result)
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, UpdateError) as exc:
            message = str(exc).replace(str(source), "<source>").replace(str(root), "<root>")
            result["errors"].append(f"{label} · {message}")
    if pack_dir is not None and not result["errors"]:
        result["scope"] = "核对本地入库记录、源库文件与媒体、OCR 压缩包。未访问上游或执行工具。"
        try:
            _check_archives(root, pack_dir, result)
        except (OSError, ValueError, zipfile.BadZipFile, UpdateError) as exc:
            result["errors"].append("素材包核验失败 · " + str(exc).replace(str(pack_dir), "<packs>"))
    result["checks_passed"] = not result["errors"]
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="Fail also on outstanding manual reviews")
    parser.add_argument("--output", type=Path, help="Write a new JSON file instead of stdout")
    parser.add_argument("--pack-dir", type=Path, help="Verify the pinned media and OCR ZIPs as well")
    args = parser.parse_args(argv)
    result = review(pack_dir=args.pack_dir)
    text = json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if args.output:
        with args.output.open("x", encoding="utf-8", newline="\n") as output:
            output.write(text)
    else:
        sys.stdout.write(text)
    if not result["checks_passed"]:
        return 1
    return 2 if args.strict and result["needs_review"] else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
