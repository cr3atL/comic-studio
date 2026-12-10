"""Build a replacement EXE using this release's existing PyInstaller runtime.

Use the original V10 EXE as input. The output uses its existing _internal
directory and does not require installing the original build environment.
"""

import argparse
import importlib.util
import marshal
from pathlib import Path
import struct
import sys
import zlib


COOKIE = struct.Struct("!8sIIII64s")
ENTRY = struct.Struct("!IIIIBc")
MAGIC = b"MEI\014\013\012\013\016"
SOURCE = Path(__file__).resolve().parent


def compile_entry(path, display_path):
    return marshal.dumps(compile(path.read_bytes(), str(display_path), "exec",
                                 dont_inherit=True, optimize=0))


def rebuild_pyz(archive):
    if archive[:8] != b"PYZ\0" + importlib.util.MAGIC_NUMBER:
        raise ValueError("The bundled Python bytecode version does not match this interpreter.")
    toc_offset = struct.unpack_from("!I", archive, 8)[0]
    toc = dict(marshal.loads(archive[toc_offset:]))
    stdlib = Path(sys.base_prefix) / "Lib"
    additions = {
        "comicstudio_version": SOURCE / "comicstudio_version.py",
        "ctypes.util": stdlib / "ctypes" / "util.py",
        "diagnostics": SOURCE / "diagnostics.py",
        "engines.project_history": SOURCE / "engines" / "project_history.py",
        "engines.captions": SOURCE / "engines" / "captions.py",
        "engines.jianying_recovery": SOURCE / "engines" / "jianying_recovery.py",
        "logging.handlers": stdlib / "logging" / "handlers.py",
    }
    entries = dict(toc)
    for name in additions:
        entries.setdefault(name, (0, 0, 0))

    data = bytearray(archive[:min(offset for _, offset, size in toc.values() if size)])
    updated = []
    for name, (kind, offset, length) in entries.items():
        relative = Path(*name.split("."))
        if kind == 1:
            relative /= "__init__.py"
        else:
            relative = relative.with_suffix(".py")
        source = additions.get(name, SOURCE / relative)
        if source.is_file():
            payload = zlib.compress(compile_entry(source, relative))
        else:
            payload = archive[offset:offset + length]
        updated.append((name, (kind, len(data), len(payload))))
        data.extend(payload)
    struct.pack_into("!I", data, 8, len(data))
    data.extend(marshal.dumps(updated))
    return data


def rebuild(original, destination):
    contents = original.read_bytes()
    marker = len(contents) - COOKIE.size
    magic, length, toc_offset, toc_length, version, library = COOKIE.unpack_from(contents, marker)
    if magic != MAGIC or version != sys.version_info.major * 100 + sys.version_info.minor:
        raise ValueError("Expected the unsigned V10 EXE and its matching Python version.")
    start = len(contents) - length
    toc_start = start + toc_offset
    position = toc_start
    output = bytearray()
    toc_out = bytearray()
    main_entry = SOURCE / "desktop" / "main_app.py"
    while position < toc_start + toc_length:
        size, offset, count, raw_count, compressed, kind = ENTRY.unpack_from(contents, position)
        name_blob = contents[position + ENTRY.size:position + size]
        name = name_blob.split(b"\0", 1)[0]
        payload = contents[start + offset:start + offset + count]
        if name == b"main_app":
            raw = compile_entry(main_entry, main_entry.relative_to(SOURCE))
            payload = zlib.compress(raw) if compressed else raw
            raw_count = len(raw)
        elif kind == b"z":
            if compressed:
                raise ValueError("Expected an uncompressed PYZ container.")
            payload = rebuild_pyz(payload)
            raw_count = len(payload)
        toc_out.extend(ENTRY.pack(size, len(output), len(payload), raw_count, compressed, kind))
        toc_out.extend(name_blob)
        output.extend(payload)

        position += size

    new_toc_offset = len(output)
    output.extend(toc_out)
    output.extend(COOKIE.pack(MAGIC, len(output) + COOKIE.size, new_toc_offset,
                              len(toc_out), version, library))
    with destination.open("xb") as target:
        target.write(contents[:start])
        target.write(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    rebuild(args.original, args.destination)
