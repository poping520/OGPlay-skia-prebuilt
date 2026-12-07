"""Device-only iOS 14 CPU Skia SDK; no signing or device execution."""
from collections import Counter
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import time

FRAMEWORKS = ['CoreFoundation', 'CoreGraphics', 'ImageIO']
EXCLUDED = ['libskia.SkCTFont.o', 'libskia.SkCTFontCreateExactCopy.o', 'pdf.SkDocument_PDF_None.o']


def tool(name):
    from build_skia import capture
    return capture(['xcrun', '--sdk', 'iphoneos', '-f', name])


def sdk():
    from build_skia import capture
    return capture(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'])


def flags():
    return ['--target=arm64-apple-ios14.0', '-isysroot', sdk()]


def gn_args(portable=False):
    from build_skia import gn_args_for, REPOSITORY_ROOT
    args = dict(arg.split('=', 1) for arg in gn_args_for('arm64'))
    target = ['--target=arm64-apple-ios14.0']
    args.update(target_os='"ios"', target_cpu='"arm64"', ios_min_target='"14.0"',
                ios_use_simulator='false',
                cc=json.dumps('<IOS_CLANG_WRAPPER>' if portable else str(REPOSITORY_ROOT / 'tools/ios_clang.py')),
                cxx=json.dumps('<IOS_CLANG_WRAPPER> --cxx' if portable else str(REPOSITORY_ROOT / 'tools/ios_clang.py') + ' --cxx'),
                xcode_sysroot=json.dumps('<IPHONEOS_SDK>' if portable else sdk()),
                extra_asmflags=json.dumps([*target, '-include', 'ios-sdk-version.h']), extra_cflags=json.dumps([*target, '-g0']),
                extra_ldflags=json.dumps(target))
    return [f'{key}={value}' for key, value in sorted(args.items())]


def fields(cpu='arm64'):
    from build_skia import PINNED_SKIA_COMMIT, MILESTONE, BUNDLED_DEPENDENCIES
    if cpu != 'arm64':
        raise RuntimeError('iOS SDK supports only device arm64')
    return dict(schema_version=1, skia_commit=PINNED_SKIA_COMMIT, milestone=MILESTONE,
                platform='ios', target_cpu=cpu, configuration='release', minimum_ios='14.0',
                gn_args=gn_args(True), system_frameworks=FRAMEWORKS, system_libraries=[],
                cxx_runtime='Apple libc++', bundled_dependencies=sorted(BUNDLED_DEPENDENCIES.values()),
                excluded_archive_members=EXCLUDED,
                known_gaps=['仅链接验证，未在设备运行；运行时冒烟留待 OGPlay iOS App 真机验证'])


def verify_image(path, count=1):
    from build_skia import capture
    arch = capture([tool('lipo'), '-archs', path])
    if arch != 'arm64':
        raise RuntimeError(f'Expected thin arm64: {arch}')
    output = capture([tool('otool'), '-l', path])
    versions = re.findall(r'cmd LC_BUILD_VERSION\n\s*cmdsize \d+\n\s*platform (\S+)\n\s*minos (\S+)\n\s*sdk (\S+)', output)
    if len(versions) != count or any(v not in (('2', '14.0', '26.2'), ('IOS', '14.0', '26.2')) for v in versions):
        raise RuntimeError(f'Expected IOS minos 14.0 sdk 26.2 in every object: {Counter(versions)}')
    if 'segname __LLVM' in output or 'segname __DWARF' in output:
        raise RuntimeError('Bitcode or debug sections found')
    if any(p in path.read_bytes() for p in (b'/Users/', b'/home/', b'/private/var/', b'/Applications/')):
        raise RuntimeError('Machine paths found')


def verify_archive(archive):
    from build_skia import archive_members, check_symbols
    members = archive_members(archive, tool('ar'))
    if not members or len(members) != len(set(members)):
        raise RuntimeError('Empty archive or duplicate object names')
    verify_image(archive, len(members))
    check_symbols(archive, tool('nm'), r'^_(?:CT[A-Z]|kCT[A-Z]|CGL[A-Z]|gl[A-Z])\w+')
    print(f'iOS archive verified: {len(members)} arm64 objects, minos 14.0 sdk 26.2; symbols, RTTI, PathOps passed', flush=True)


def whole_link(archive):
    with tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
        binary = Path(tmp) / 'whole'
        command = [tool('clang++'), *flags(), '-x', 'c++', '-',
                   '-Xlinker', '-force_load', '-Xlinker', archive]
        for framework in FRAMEWORKS:
            command += ['-framework', framework]
        subprocess.run([*command, '-o', binary], input='int main() { return 0; }\n',
                       encoding='utf-8', check=True)
        verify_image(binary)
    print('iOS whole-archive link passed; not executed', flush=True)


def build_ios(args):
    from build_skia import (LOCAL, BUILD_MANIFEST, SDK_TARGETS, SDK_ARTIFACT,
                           BUNDLED_DEPENDENCIES, verify_checkout, run, capture, sync,
                           configure, check_config, consumer_defines,
                           file_record, write_manifest, finalize_archive)
    if args.cpu not in (None, 'arm64'):
        raise RuntimeError('iOS SDK supports only device arm64')
    config = gn_args()
    if args.action == 'print-config':
        print('\n'.join(config))
        return
    source = args.source.resolve()
    output = (args.output or LOCAL / 'ios-arm64').resolve()
    steps = ('sync', 'configure', 'build', 'verify') if args.action == 'all' else (args.action,)
    for step in steps:
        started = time.monotonic()
        if step == 'sync':
            sync(source)
        else:
            verify_checkout(source)
            if step == 'configure':
                output.mkdir(parents=True, exist_ok=True)
                version = capture(['xcrun', '--sdk', 'iphoneos', '--show-sdk-version']).replace('.', ', ')
                (output / 'ios-sdk-version.h').write_text('#ifdef __ASSEMBLER__\n.build_version ios, 14, 0 sdk_version ' + version + '\n#endif\n', encoding='utf-8')
                configure(source, output, config)
            else:
                check_config(output, config)
                archive = output / SDK_ARTIFACT
                if step == 'build':
                    (output / BUILD_MANIFEST).unlink(missing_ok=True)
                    run(['ninja', '-C', output, '-j', str(args.jobs or 8), *SDK_TARGETS], source,
                        env={**os.environ, 'ZERO_AR_DATE': '1'})
                    finalize_archive(source, output, None)
                    (output / 'build-timing.json').write_text(json.dumps({'elapsed_seconds': round(time.monotonic() - started, 3)}), encoding='utf-8')
                else:
                    bundled = {label.split(':', 1)[0] for target in SDK_TARGETS
                               for label in capture([source / 'bin/gn', 'desc', output, f'//:{target}', 'deps', '--all'], source).splitlines()
                               if label.startswith(('//modules/', '//third_party/'))}
                    if bundled != BUNDLED_DEPENDENCIES.keys():
                        raise RuntimeError(f'Unexpected bundled dependencies: {sorted(bundled)}')
                    verify_archive(archive)
                    whole_link(archive)
                    write_manifest(output / BUILD_MANIFEST, {
                        **fields(), 'consumer_defines': consumer_defines(source, output),
                        'compiler': capture([tool('clang++'), '--version']).splitlines()[0],
                        'xcode_version': capture(['xcodebuild', '-version']),
                        'sdk_version': capture(['xcrun', '--sdk', 'iphoneos', '--show-sdk-version']),
                        'elapsed_seconds': json.loads((output / 'build-timing.json').read_text(encoding='utf-8'))['elapsed_seconds'],
                        'targets': [f'//:{target}' for target in SDK_TARGETS],
                        'artifacts': [SDK_ARTIFACT], 'files': [file_record(archive, output)]})
        print(f'{step}: {time.monotonic() - started:.2f}s', flush=True)
