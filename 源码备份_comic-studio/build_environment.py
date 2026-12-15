"""Offline checks shared by the Windows builder and release signing commands."""
import getpass
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
import zlib

from portable_update import APP, LAUNCHER, digest, safe_path

SOURCE = Path(__file__).resolve().parent
ROOT = SOURCE.parent
PINS = ROOT / "requirements-build.lock"
INPUTS = SOURCE / "build_inputs.json"
RECORD = "build-record.json"
STDLIB = (
    "ctypes.util", "logging.handlers", "dataclasses", "ipaddress", "http.client", "http.cookiejar",
    "urllib.request", "urllib.error", "urllib.response", "urllib.parse", "email.utils", "threading",
    "secrets", "hmac", "shlex", "subprocess", "tempfile", "zipfile", "uuid",
)


def compiler_path():
    return Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"


def stdlib_sources():
    lib = Path(sys.base_prefix) / "Lib"
    paths = {name: lib.joinpath(*name.split(".")).with_suffix(".py") for name in STDLIB}
    paths["zipfile"] = lib / "zipfile" / "__init__.py"
    return paths


def _fingerprint(paths):
    rows = [(name, digest(safe_path(path))) for name, path in sorted(paths.items())]
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def _versions():
    locked = {}
    for line in PINS.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        parts = re.fullmatch(r"([\w.-]+)==([\w.]+)", line)
        if not parts or parts[1] in locked:
            raise ValueError("构建依赖清单格式无效或存在重复条目。")
        name, wanted = parts.groups()
        if name == "PyCryptodome":
            # Some offline build machines use an extracted Crypto directory without dist-info.
            import Crypto
            actual = Crypto.__version__
        else:
            try:
                actual = metadata.version(name)
            except metadata.PackageNotFoundError:
                raise ValueError(f"缺少构建依赖 {name}=={wanted}") from None
        if actual != wanted:
            raise ValueError(f"构建依赖版本不符，要求 {name}=={wanted}，当前为 {actual}")
        locked[name] = actual
    for other in ("opencv-python", "opencv-contrib-python", "opencv-contrib-python-headless"):
        try:
            metadata.version(other)
        except metadata.PackageNotFoundError:
            continue
        raise ValueError(f"构建环境中存在冲突的 OpenCV 发行包 {other}")
    return locked


def environment_inputs():
    """Fingerprint the actual files used for compiling and signing, including loose Crypto installs."""
    versions = _versions()
    import Crypto
    directory = Path(Crypto.__file__).parent
    crypto = {p.relative_to(directory).as_posix(): p for p in directory.rglob("*")
              if p.suffix.lower() in (".py", ".pyd") and "SelfTest" not in p.relative_to(directory).parts}
    return {
        "python": sys.version.split()[0], "platform": sysconfig.get_platform(),
        "abi": sys.implementation.cache_tag, "zlib": zlib.ZLIB_RUNTIME_VERSION,
        "python_dll": digest(Path(sys.base_prefix) / "python312.dll"),
        "compiler": digest(compiler_path()), "stdlib": _fingerprint(stdlib_sources()),
        "dependencies": hashlib.sha256(json.dumps(versions, sort_keys=True).encode()).hexdigest(),
        "crypto": _fingerprint(crypto),
    }


def verify_environment():
    expected = json.loads(INPUTS.read_bytes())["environment"]
    actual = environment_inputs()
    if expected != actual:
        changed = sorted(k for k in expected.keys() | actual.keys() if expected.get(k) != actual.get(k))
        raise ValueError("构建环境与锁定记录不一致，请核对 " + "、".join(changed))
    return actual


def verify_template(contents):
    if hashlib.sha256(contents).hexdigest() != json.loads(INPUTS.read_bytes())["original_sha256"]:
        raise ValueError("原始 V10 程序 SHA-256 不符，已停止读取构建模板。")


def checked_head():
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()

    verify_environment()
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("正式构建与签名需要已提交且干净的源码副本。")
    if git("ls-files", "--others", "--", f"{SOURCE.name}/desktop/*.py", f"{SOURCE.name}/engines/*.py"):
        raise ValueError("发现未纳入提交的程序模块，请移出构建目录。")
    keys = git("-c", "core.quotepath=false", "ls-files", "--", "*.[pP][eE][mM]", "*.[kK][eE][yY]",
               "*.[pP]12", "*.[pP][fF][xX]")
    if set(keys.splitlines()) != {f"{SOURCE.name}/release_public_key.pem"}:
        raise ValueError("请检查仓库中的密钥文件，只应保留正式发布公钥。")
    return git("rev-parse", "HEAD")


def _program_record(directory, head, public_key):
    return {
        "commit": head, "inputs": digest(INPUTS), "key": hashlib.sha256(public_key.export_key("DER")).hexdigest(),
        "program": {name: digest(safe_path(directory / name)) for name in (APP, LAUNCHER)},
    }


def write_program_record(directory, head, public_key):
    from Crypto.PublicKey import RSA
    if checked_head() != head:
        raise ValueError("构建期间源码提交发生变化。")
    record = _program_record(directory, head, RSA.import_key(public_key.read_bytes()).public_key())
    with (directory / RECORD).open("x", encoding="utf-8") as out:
        json.dump(record, out, sort_keys=True, indent=2)


def verify_program_record(directory, head, public_key):
    if json.loads(safe_path(directory / RECORD).read_bytes()) != _program_record(directory, head, public_key):
        raise ValueError("程序、启动器、构建输入、密钥或提交与构建记录不符，请重新构建。")


def load_signing_key(path):
    from Crypto.PublicKey import RSA
    if path.resolve().is_relative_to(ROOT):
        raise ValueError("请在源码仓库外保管签名私钥。")
    raw = safe_path(path).read_bytes()
    password = getpass.getpass("发布密钥口令：") if b"ENCRYPTED" in raw else None
    key = RSA.import_key(raw, passphrase=password)
    if not key.has_private() or key.size_in_bits() < 3072:
        raise ValueError("签名需要 RSA-3072 或更高位数的私钥。")
    return key
