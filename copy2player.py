#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""copy2player.py —— 往 MP3 播放器/U 盘批量拷贝音乐，并做真实读写校验

两个子命令（用 --verify 切换）：
  拷贝：逐文件写入，边写边算源文件 MD5，记录到 _copied.json，可断点续传
  校验：用 FILE_FLAG_NO_BUFFERING 绕过系统缓存，从设备真实读回来比对 MD5
        （普通读取会命中页缓存，看着 900MB/s，其实根本没碰闪存）

用法
  python copy2player.py D: --src "C:/Users/Administrator/Music/mp3"
  python copy2player.py D: --verify
  python copy2player.py D: --src ... --dry-run
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import sys
import time
from ctypes import wintypes as wt

CHUNK = 2 * 1024 * 1024

k32 = ctypes.WinDLL('kernel32', use_last_error=True)
k32.CreateFileW.restype = wt.HANDLE
k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p,
                            wt.DWORD, wt.DWORD, wt.HANDLE]
k32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD,
                         ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
k32.ReadFile.restype = wt.BOOL
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.GetDiskFreeSpaceW.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.DWORD),
                                  ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD),
                                  ctypes.POINTER(wt.DWORD)]
k32.VirtualAlloc.restype = ctypes.c_void_p
k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD, wt.DWORD]
k32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wt.DWORD]

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 0x00000001
OPEN_EXISTING = 3
FILE_FLAG_NO_BUFFERING = 0x20000000
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
MEM_COMMIT, MEM_RELEASE, PAGE_READWRITE = 0x1000, 0x8000, 0x04
INVALID_HANDLE = ctypes.c_void_p(-1).value


def human(n):
    return f'{n / 1e6:.1f}MB'


def fmt_t(s):
    return f'{int(s // 60)}分{s % 60:04.1f}秒' if s >= 60 else f'{s:.1f}秒'


def sector_size(drive_root):
    """返回每扇区字节数。注意参数顺序：第 2 个是「每簇扇区数」，第 3 个才是扇区大小。"""
    spc, bps, free_c, total_c = wt.DWORD(), wt.DWORD(), wt.DWORD(), wt.DWORD()
    if not k32.GetDiskFreeSpaceW(drive_root, ctypes.byref(spc), ctypes.byref(bps),
                                 ctypes.byref(free_c), ctypes.byref(total_c)):
        return 512
    return bps.value or 512


def md5_raw(path, sector=512, bufsize=1024 * 1024):
    """绕过系统缓存读文件算 MD5。

    FILE_FLAG_NO_BUFFERING 要求：缓冲区地址按扇区对齐、每次读长度是扇区的整数倍。
    VirtualAlloc 返回 64KB 对齐内存，正好满足。
    """
    size = os.path.getsize(path)
    aligned = size // sector * sector
    h = hashlib.md5()

    handle = k32.CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, None, OPEN_EXISTING,
                             FILE_FLAG_NO_BUFFERING | FILE_FLAG_SEQUENTIAL_SCAN, None)
    if handle == INVALID_HANDLE or not handle:
        raise OSError(ctypes.get_last_error(), f'无法打开（无缓冲模式）: {path}')
    buf = k32.VirtualAlloc(None, bufsize, MEM_COMMIT, PAGE_READWRITE)
    if not buf:
        k32.CloseHandle(handle)
        raise MemoryError('VirtualAlloc 失败')
    try:
        got = wt.DWORD(0)
        left = aligned
        while left > 0:
            n = min(bufsize, left)
            if not k32.ReadFile(handle, buf, n, ctypes.byref(got), None):
                raise OSError(ctypes.get_last_error(), f'读取失败: {path}')
            if got.value == 0:
                break
            h.update(ctypes.string_at(buf, got.value))
            left -= got.value
    finally:
        k32.VirtualFree(buf, 0, MEM_RELEASE)
        k32.CloseHandle(handle)

    if aligned < size:                     # 末尾不足一个扇区的部分，用普通读取补齐
        with open(path, 'rb') as f:
            f.seek(aligned)
            h.update(f.read())
    return h.hexdigest()


def md5_file(path):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        while True:
            b = f.read(CHUNK)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def copy_one(src, dst):
    """边写边算 MD5，返回 (md5, bytes, seconds)。"""
    h = hashlib.md5()
    t0 = time.time()
    tmp = dst + '.part'
    total = 0
    with open(src, 'rb') as fi, open(tmp, 'wb') as fo:
        while True:
            b = fi.read(CHUNK)
            if not b:
                break
            h.update(b)
            fo.write(b)
            total += len(b)
        fo.flush()
        os.fsync(fo.fileno())
    os.replace(tmp, dst)
    return h.hexdigest(), total, time.time() - t0


def state_path(out_root):
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), '.ref', 'player_state.json')


def load_state(p):
    if os.path.exists(p):
        try:
            return json.load(open(p, encoding='utf-8'))
        except Exception:
            pass
    return {}


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument('drive', help='目标盘符，例如 D:')
    ap.add_argument('--src', help='源目录')
    ap.add_argument('--verify', action='store_true', help='校验已拷贝的文件')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()

    root = a.drive.rstrip('\\/') + '\\'
    if not os.path.isdir(root):
        print(f'盘符不存在: {root}')
        return 1
    st_path = state_path(root)
    state = load_state(st_path)

    if a.verify:
        files = [n for n in sorted(os.listdir(root)) if n.lower().endswith('.mp3')]
        print(f'校验 {len(files)} 个文件（绕过系统缓存真实读取）\n')
        sec = sector_size(root)
        bad, miss, ok = [], [], 0
        total = sum(os.path.getsize(os.path.join(root, n)) for n in files)
        done = 0
        t0 = time.time()
        for i, n in enumerate(files, 1):
            p = os.path.join(root, n)
            rec = state.get(n)
            if not rec or not rec.get('md5'):
                miss.append(n)
                print(f'[{i}/{len(files)}] ? 无记录 {n}')
                continue
            if os.path.getsize(p) != rec['size']:
                bad.append((n, '大小不符'))
                print(f'[{i}/{len(files)}] ✗ 大小不符 {n}')
                continue
            try:
                h = md5_raw(p, sec)
            except Exception as e:              # noqa: BLE001
                bad.append((n, str(e)))
                print(f'[{i}/{len(files)}] ✗ {e}')
                continue
            if h != rec['md5']:
                bad.append((n, 'MD5 不符'))
                print(f'[{i}/{len(files)}] ✗ MD5 不符 {n}')
            else:
                ok += 1
                done += os.path.getsize(p)
                el = time.time() - t0
                rate = done / el / 1e6 if el else 0
                print(f'[{i}/{len(files)}] ✓ {n}   {rate:.2f} MB/s  '
                      f'剩余 {fmt_t((total - done) / 1e6 / rate) if rate else "?"}')
        el = time.time() - t0
        print(f'\n{"═" * 60}')
        print(f'校验通过 {ok}/{len(files)}，失败 {len(bad)}，无记录 {len(miss)}')
        if bad:
            for n, why in bad[:20]:
                print(f'  ✗ {n}: {why}')
        print(f'读取 {human(done)}，耗时 {fmt_t(el)}，平均 '
              f'{done / el / 1e6 if el else 0:.2f} MB/s')
        return 0 if not bad else 2

    if not a.src or not os.path.isdir(a.src):
        print('需要 --src 指定源目录')
        return 1
    srcs = [n for n in sorted(os.listdir(a.src)) if n.lower().endswith('.mp3')]
    if not srcs:
        print('源目录里没有 mp3')
        return 1
    total = sum(os.path.getsize(os.path.join(a.src, n)) for n in srcs)
    free = __import__('shutil').disk_usage(root).free
    print(f'源  : {a.src}  {len(srcs)} 个  {human(total)}')
    print(f'目标: {root}  可用 {human(free)}')
    if total > free * 0.98:
        print('空间不足')
        return 1
    if a.dry_run:
        return 0

    print()
    ok = skip = fail = 0
    moved = 0
    t0 = time.time()
    for i, n in enumerate(srcs, 1):
        s, d = os.path.join(a.src, n), os.path.join(root, n)
        rec = state.get(n)
        if os.path.exists(d) and (not rec or (os.path.getsize(d) == rec.get('size')
                                              and rec.get('md5'))):
            skip += 1
            moved += os.path.getsize(d)
            print(f'[{i}/{len(srcs)}] 跳过（已存在） {n}')
            continue
        try:
            h, size, sec = copy_one(s, d)
        except Exception as e:                  # noqa: BLE001
            fail += 1
            print(f'[{i}/{len(srcs)}] ✗ {n}: {e}')
            continue
        ok += 1
        moved += size
        state[n] = {'md5': h, 'size': size, 'src': s,
                    'time': time.strftime('%Y-%m-%d %H:%M:%S')}
        json.dump(state, open(st_path, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
        el = time.time() - t0
        rate = moved / el / 1e6 if el else 0
        eta = (total - moved) / 1e6 / rate if rate else 0
        print(f'[{i}/{len(srcs)}] ✓ {n}\n'
              f'        {human(size)}  {rate:.2f} MB/s  已传 {human(moved)}/{human(total)}'
              f'  剩余 {fmt_t(eta)}')

    el = time.time() - t0
    print(f'\n{"═" * 60}')
    print(f'完成: 拷贝 {ok}，跳过 {skip}，失败 {fail}，{human(moved)}，耗时 {fmt_t(el)}')
    return 0 if fail == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
