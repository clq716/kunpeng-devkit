#!/usr/bin/env python3
# pack.py — 把 smart-home-kit 目录打包成 zip
# 用法：python pack.py
# 输出：smart-home-kit.zip（与 smart-home-kit 同级）

import os
import zipfile
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(BASE, "smart-home-kit")
DST = os.path.join(BASE, "smart-home-kit.zip")

if not os.path.isdir(SRC):
    print(f"[ERROR] 目录不存在: {SRC}")
    sys.exit(1)

count = 0
total_size = 0

with zipfile.ZipFile(DST, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for root, dirs, files in os.walk(SRC):
        for f in files:
            full = os.path.join(root, f)
            arc = os.path.relpath(full, BASE)
            z.write(full, arc)
            count += 1
            total_size += os.path.getsize(full)

zip_size = os.path.getsize(DST)
print(f"[OK] 文件数: {count}")
print(f"[OK] 原始大小: {total_size / 1024:.1f} KB")
print(f"[OK] 压缩后: {zip_size / 1024:.1f} KB")
print(f"[OK] 输出路径: {DST}")
