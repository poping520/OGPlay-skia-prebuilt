"""Native Linux x64 build and verification for the pinned CPU Skia SDK."""
from pathlib import Path
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile

LIBRARIES = ["pthread", "dl", "m"]
EXCLUDED = ["pdf.SkDocument_PDF_None.o"]


def gn_args():
    from build_skia import gn_args_for
    args = dict(arg.split("=", 1) for arg in gn_args_for("x64"))
    args.update(target_os='"linux"', cc='"clang"', cxx='"clang++"',
                extra_asmflags='[]', extra_cflags='["-g0", "-fPIC"]',
                extra_ldflags='[]', is_trivial_abi='false',
                skia_use_x11='false', skia_use_egl='false')
    return [f"{key}={value}" for key, value in sorted(args.items())]


def fields(cpu="x64"):
    from build_skia import PINNED_SKIA_COMMIT, MILESTONE, BUNDLED_DEPENDENCIES
    if cpu != "x64":
        raise RuntimeError("Linux currently supports only x64")
    return dict(schema_version=1, skia_commit=PINNED_SKIA_COMMIT, milestone=MILESTONE,
                platform="linux", target_cpu=cpu, configuration="release",
                gn_args=gn_args(), system_frameworks=[], system_libraries=LIBRARIES,
                cxx_runtime="libstdc++.so.6", cxx_standard="c++20", is_trivial_abi=False,
                bundled_dependencies=sorted(BUNDLED_DEPENDENCIES.values()),
                excluded_archive_members=EXCLUDED)


def verify_archive(archive):
    from build_skia import capture, check_symbols, REPOSITORY_ROOT
    # Reuse the SDK archive parser; each body must be an ELF64 ET_REL for x86-64.
    raw = archive.read_bytes()
    if not raw.startswith(b"!<arch>\n"):
        raise RuntimeError("expected a regular static archive")
    offset, count = 8, 0
    while offset < len(raw):
        header = raw[offset:offset + 60]
        if len(header) != 60 or header[58:60] != b"`\n":
            raise RuntimeError("invalid archive member header")
        size = int(header[48:58])
        body = raw[offset + 60:offset + 60 + size]
        name = header[:16].decode().strip()
        if len(body) != size:
            raise RuntimeError("truncated archive member")
        if body.startswith(b"\x7fELF"):
            if body[:6] != b"\x7fELF\x02\x01" or struct.unpack_from("<HH", body, 16) != (1, 62):
                raise RuntimeError("expected ELF64 x86-64 relocatable objects")
            count += 1
        elif name not in ("/", "//"):
            raise RuntimeError(f"unexpected archive member: {name}")
        offset += 60 + size + size % 2
    if not count:
        raise RuntimeError("empty archive")
    if any(path.encode() in raw for path in (str(REPOSITORY_ROOT), str(Path.home()))):
        raise RuntimeError("archive contains build machine paths")
    sections = capture(["readelf", "-SW", archive])
    if re.search(r"\.(?:debug|zdebug)_", sections):
        raise RuntimeError("archive contains debug sections")
    check_symbols(archive, "nm", r"^(?:(?:egl|gl)[A-Z]\w+|Fc\w+|XOpenDisplay)$")
    print(f"{archive}: {count} ELF x86-64 objects; symbols, RTTI and PathOps passed", flush=True)


def whole_link(archive):
    from build_skia import capture
    with tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
        binary = Path(tmp) / "whole"
        subprocess.run(["clang++", "-x", "c++", "-", "-x", "none",
                        "-Wl,--whole-archive", archive, "-Wl,--no-whole-archive",
                        *["-l" + name for name in LIBRARIES], "-o", binary],
                       input="int main() { return 0; }\n", text=True, check=True)
        subprocess.run([binary], check=True)
        versions = sorted(set(re.findall(r"(?:GLIBC|GLIBCXX|CXXABI)_[\d.]+",
                                         capture(["readelf", "-V", binary]))))
    print("whole-archive link and execution passed", flush=True)
    return versions


def build_linux(args):
    from build_skia import (LOCAL, BUILD_MANIFEST, SDK_TARGETS, SDK_ARTIFACT,
                           BUNDLED_DEPENDENCIES, verify_checkout, run, capture,
                           configure, check_config, consumer_defines,
                           file_record, write_manifest)
    if sys.platform != "linux" or os.uname().machine != "x86_64":
        raise RuntimeError("Linux x64 builds require a Linux x86-64 host")
    if args.cpu not in (None, "x64"):
        raise RuntimeError("Linux currently supports only x64")
    config = gn_args()
    if args.action == "print-config":
        print("\n".join(config))
        return
    for tool in ("clang", "clang++", "ar", "nm", "readelf", "strip", "git", "ninja"):
        if not shutil.which(tool):
            raise RuntimeError(f"missing required tool: {tool}")
    source = args.source.resolve()
    output = (args.output or LOCAL / "linux-x64").resolve()
    steps = ("sync", "configure", "build", "verify") if args.action == "all" else (args.action,)
    for step in steps:
        if step == "sync":
            from windows_skia import sync_windows
            # This upstream-pinned CPU dependency fetcher is host independent.
            sync_windows(source)
            continue
        verify_checkout(source)
        if step == "configure":
            configure(source, output, config)
            continue
        check_config(output, config)
        archive = output / SDK_ARTIFACT
        if step == "build":
            (output / BUILD_MANIFEST).unlink(missing_ok=True)
            run(["ninja", "-C", output, "-j", str(args.jobs or 2), *SDK_TARGETS], source)
            archive.parent.mkdir(exist_ok=True)
            shutil.copyfile(output / "libskia.a", archive)
            members = capture(["ar", "t", archive]).splitlines()
            if any(members.count(name) != 1 for name in EXCLUDED):
                raise RuntimeError("expected one disabled PDF placeholder")
            run(["ar", "d", archive, *EXCLUDED], output)
            desc = json.loads(capture([source / "bin/gn", "desc", output, "//:pathops",
                                       "source_outputs", "--format=json"], source))
            objects = [output / name for names in desc["//:pathops"]["source_outputs"].values()
                       for name in names if name.endswith(".o")]
            if not objects or not all(p.is_file() for p in objects):
                raise RuntimeError("missing PathOps objects")
            run(["ar", "r", archive, *objects], output)
            run(["strip", "--strip-debug", archive], output)
            continue
        bundled = {label.split(":", 1)[0] for target in SDK_TARGETS
                   for label in capture([source / "bin/gn", "desc", output, f"//:{target}",
                                         "deps", "--all"], source).splitlines()
                   if label.startswith(("//modules/", "//third_party/"))}
        if bundled != BUNDLED_DEPENDENCIES.keys():
            raise RuntimeError(f"unexpected bundled dependencies: {sorted(bundled)}")
        verify_archive(archive)
        versions = whole_link(archive)
        write_manifest(output / BUILD_MANIFEST, {
            **fields(), "consumer_defines": consumer_defines(source, output),
            "compiler": capture(["clang++", "--version"]).splitlines()[0],
            "whole_archive_symbol_versions": versions,
            "targets": [f"//:{target}" for target in SDK_TARGETS],
            "artifacts": [SDK_ARTIFACT], "files": [file_record(archive, output)]})
