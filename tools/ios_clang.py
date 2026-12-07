#!/usr/bin/env python3
"""Override M157's unconditional arm64e slice without editing upstream GN."""
import os
import subprocess
import sys

args = sys.argv[1:]
cpp = bool(args and args[0] == '--cxx')
if cpp:
    args.pop(0)
filtered = []
index = 0
while index < len(args):
    if args[index:index + 2] == ['-arch', 'arm64e']:
        index += 2
        continue
    filtered.append(args[index])
    index += 1
clang = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '-f', 'clang++' if cpp else 'clang'],
                                encoding='utf-8').strip()
os.execv(clang, [clang, *filtered])
