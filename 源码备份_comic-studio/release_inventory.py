"""Content-based comparison of the installed base, independent of ZIP timestamps."""
from collections import defaultdict
from contextlib import contextmanager, nullcontext
import hashlib
import json
from pathlib import Path
import zipfile

from build_portable_bundle import add_base_files, check_signed_inputs, verify_program_contents
from official_assets import MANIFEST, read_manifest, verify_archive
from portable_update import APP, GITHUB_REPO, LAUNCHER, PLATFORM, asset_names, digest
from release_assets import FIRST_RUN, ROOT, metadata
from runtime_inventory import GUIDES, runtime_files

BASE_FILE = Path(__file__).with_name("release_base.json")
PATCH_FILES = {APP, *GUIDES}
MIGRATION = {LAUNCHER, FIRST_RUN, FIRST_RUN + ".sig"}
CATALOG = "assets/official_assets.json"


def base_assets(version):
    return (f"ComicStudio-{version}-{PLATFORM}-portable.zip",
            f"comicstudio-media-v{version}.zip", f"comicstudio-ocr-v{version}.zip", "official_assets.json")


def asset_url(version, name):
    return f"https://github.com/{GITHUB_REPO}/releases/download/v{version}/{name}"


def group(name):
    if name.startswith("tools/"):
        return "/".join(name.split("/")[:2])
    return name.split("/")[0] if "/" in name else "other"


class Inventory:
    """A write-only ZipFile destination. Hash large streams without retaining their contents."""
    def __init__(self):
        self.entries = {}
        self._seen = set()

    def record(self, name, size, sha):
        if name.casefold() in self._seen:
            raise ValueError(f"便携包包含重复路径：{name}")
        self._seen.add(name.casefold())
        self.entries[name] = (size, sha)

    def writestr(self, name, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        if name == CATALOG:
            # Pack contents and archive hashes must match. Only the app label may differ.
            doc = json.loads(data)
            doc.pop("version")
            data = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
        self.record(name, len(data), hashlib.sha256(data).hexdigest())

    def write(self, path, name):
        if name == CATALOG:
            self.writestr(name, path.read_bytes())
        else:
            self.record(name, path.stat().st_size, digest(path))

    @contextmanager
    def open(self, name, mode):
        if mode != "w":
            raise ValueError(mode)
        sha = hashlib.sha256()
        size = 0

        class Sink:
            def write(self, data):
                nonlocal size
                sha.update(data)
                size += len(data)
                return len(data)

        yield Sink()
        self.record(name, size, sha.hexdigest())

    def summary(self):
        groups = defaultdict(list)
        for name, (size, sha) in sorted(self.entries.items()):
            if name != "CHANGELOG.md":
                groups[group(name)].append([name, size, sha])
        return {k: {"files": len(rows), "sha256": hashlib.sha256(
            json.dumps(rows, separators=(",", ":")).encode()).hexdigest()} for k, rows in groups.items()}


def contracts():
    # .NET launcher builds can have different timestamps even with identical sources.
    src = Path(__file__).parent
    return {path.name: hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            for path in (src / "update_launcher.cs", src / "release_public_key.pem", ROOT / "requirements.txt")}


def current_groups(runtime_root, components=PATCH_FILES):
    # A full release can also deliver a reviewed DLL or catalog to older clients.
    # Keep it in the reusable base even when this migration happens to carry it.
    if not PATCH_FILES <= components:
        raise ValueError("完整包缺少主程序或写作指南。")
    inventory = Inventory()
    add_base_files(inventory, read_manifest(MANIFEST), PATCH_FILES | MIGRATION, runtime_root)
    unknown = components - PATCH_FILES - inventory.entries.keys()
    if unknown:
        raise ValueError(f"签名包包含未审核的基础文件：{min(unknown)}")
    return inventory.summary()


def archive_groups(portable, migration, update=None, signed_files=None):
    """Verify the full installation contains the exact signed migration and current metadata."""
    result = Inventory()
    with zipfile.ZipFile(portable) as bundle, zipfile.ZipFile(migration) as program, \
            (zipfile.ZipFile(update) if update is not None else nullcontext()) as patch:
        core = verify_program_contents(bundle, program, patch, signed_files)
        if signed_files is not None:
            check_signed_inputs(signed_files)
        reviewed = runtime_files()
        runtime = {n for n in bundle.namelist() if n.startswith(("_internal/", "licenses/"))}
        changed = runtime ^ (reviewed.keys() | GUIDES)
        if changed:
            raise ValueError(f"完整包运行库文件集合与审核清单不一致：{min(changed)}")
        for entry in bundle.infolist():
            name = entry.filename
            if name in core and (name in PATCH_FILES or name in MIGRATION):
                continue
            if name in ("CHANGELOG.md", CATALOG):
                data = bundle.read(entry)
                if data != (ROOT / name).read_bytes():
                    raise ValueError(f"完整包元数据已过期：{name}")
                result.writestr(name, data)
            else:
                with bundle.open(entry) as stream:
                    sha = hashlib.file_digest(stream, "sha256").hexdigest()
                if name in reviewed and sha != reviewed[name]:
                    raise ValueError(f"完整包运行库与审核清单不一致：{name}")
                result.record(name, entry.file_size, sha)
        if "CHANGELOG.md" not in result.entries or CATALOG not in result.entries:
            raise ValueError("完整包缺少更新记录或素材清单。")
    return result.summary()


def compare_groups(reference, current):
    return sorted(k for k in reference.keys() | current.keys() if reference.get(k) != current.get(k))


def inspect_full(directory, version, head, groups):
    """Called only after verify_bundle. Output can be pinned after release review."""
    portable, media, ocr, catalog = base_assets(version)
    files = [directory / portable, directory / media, directory / ocr, ROOT / "assets" / catalog]
    manifest = read_manifest(MANIFEST)
    if manifest["version"] != version:
        raise ValueError("完整发布需要与程序版本一致的素材清单。")
    for pack, path in zip(("media", "ocr"), files[1:3]):
        verify_archive(path, manifest["packs"][pack], manifest["archives"][pack])
    update, signed, _, migration = asset_names(version)
    actual = archive_groups(files[0], directory / migration, directory / update,
                            json.loads((directory / signed).read_bytes())["files"])
    changed = compare_groups(actual, groups)
    if changed:
        raise ValueError("完整包与构建输入不一致：" + "、".join(changed))
    reference = {"version": version, "commit": head, "contracts": contracts(), "groups": actual,
                 "assets": {p.name: metadata(p) for p in files}}
    return files, reference


def check_base(reference, groups):
    if reference["contracts"] != contracts():
        raise ValueError("启动器、公钥或依赖声明变化，需复核旧设备兼容性并构建完整包。")
    changed = compare_groups(reference["groups"], groups)
    if changed:
        raise ValueError("基础组件变化，已阻止精简发布：" + "、".join(changed) + "。请重新验收完整包。")
    if set(reference["assets"]) != set(base_assets(reference["version"])):
        raise ValueError("基础附件清单不完整。")
