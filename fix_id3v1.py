#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 MP3 的 ID3v1 标签改写为 GBK 编码（原地修，只动最后 128 字节）。

为什么需要这个：
    ffmpeg 的 -write_id3v1 1 会直接把 UTF-16/UTF-8 的字节塞进 ID3v1 字段，
    但 ID3v1 规范里那些字段是 Latin-1。中文播放器（尤其廉价 MP3/蓝牙音箱
    用的中科蓝讯、建荣一类芯片）普遍按 GBK 解码，拿到 UTF-8 字节要么显示
    成乱码，要么整条标签校验失败 → 退回显示文件名。

    参照物：QQ 音乐自己下载的 mp3，ID3v1 里就是 GBK 字节。
    所以这里统一改成 GBK。

用法：
    python fix_id3v1.py "D:\\"              # 目录下所有 mp3（不递归）
    python fix_id3v1.py "D:\\" -r           # 递归
    python fix_id3v1.py D:\\a.mp3 --dry-run
    python fix_id3v1.py "D:\\" --check      # 只报告，不写
"""

import argparse
import os
import struct
import sys

AUDIO_EXT = ('.mp3',)


# ────────────────────────── 读 ID3v2（拿准确的歌名/歌手/专辑） ──────────────────────────

def _synchsafe(b):
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def _decode_text(body):
    """ID3v2 文本帧 body → str（body[0] 是编码字节）。"""
    if not body:
        return ''
    enc, raw = body[0], body[1:]
    try:
        if enc == 0:
            txt = raw.decode('latin-1')
        elif enc == 1:
            txt = raw.decode('utf-16')
        elif enc == 2:
            txt = raw.decode('utf-16-be')
        else:
            txt = raw.decode('utf-8', 'replace')
    except Exception:                                   # noqa: BLE001
        for e in ('utf-16', 'utf-8', 'gbk', 'latin-1'):
            try:
                txt = raw.decode(e)
                break
            except Exception:                           # noqa: BLE001
                continue
        else:
            return ''
    return txt.split('\x00')[0].strip()


def read_id3v2(path, max_bytes=512 * 1024):
    """返回 {'title','artist','album','year'}，读不到就给空串。"""
    out = {'title': '', 'artist': '', 'album': '', 'year': ''}
    try:
        with open(path, 'rb') as f:
            head = f.read(10)
            if len(head) < 10 or head[:3] != b'ID3':
                return out
            ver, flags = head[3], head[5]
            size = _synchsafe(head[6:10])
            body = f.read(min(size, max_bytes))
    except OSError:
        return out
    if len(body) < size:                                # 标签被截断就别硬解析
        pass
    pos = 0
    if flags & 0x40:                                    # 跳过扩展头
        if len(body) >= 4:
            ext = struct.unpack('>I', body[0:4])[0]
            pos = 4 + ext if ver == 3 else ext
    want = {b'TIT2': 'title', b'TP1': 'title', b'TT2': 'title',
            b'TPE1': 'artist', b'TP1 ': 'artist', b'TP1': 'artist',
            b'TALB': 'album', b'TAL': 'album', b'TAL': 'album',
            b'TYER': 'year', b'TYE': 'year', b'TDRC': 'year'}
    while pos + 6 <= len(body):
        if ver == 2:
            fid, fsz, hdr = body[pos:pos + 3], struct.unpack('>I', b'\x00' + body[pos + 3:pos + 6])[0], 6
        else:
            fid = body[pos:pos + 4]
            if ver == 3:
                fsz = struct.unpack('>I', body[pos + 4:pos + 8])[0]
            else:
                fsz = _synchsafe(body[pos + 4:pos + 8])
            hdr = 10
        if not fid.strip(b'\x00'):
            break
        key = want.get(fid)
        if key:
            val = _decode_text(body[pos + hdr:pos + hdr + fsz])
            if val and not out[key]:
                out[key] = val
        if fsz <= 0:
            break
        pos += hdr + fsz
    return out


# ────────────────────────── 写 ID3v1（GBK） ──────────────────────────

def _field(text, limit=30, enc='gbk'):
    """编码成定长字段：多字节字符不会被截半个，空位补 0x00。"""
    if not text:
        return b'\x00' * limit
    b = text.encode(enc, errors='replace')
    if len(b) > limit:
        b = b[:limit]
        while b:                                        # 砍到能完整解码为止
            try:
                b.decode(enc)
                break
            except UnicodeDecodeError:
                b = b[:-1]
    return b.ljust(limit, b'\x00')[:limit]


def build_id3v1(title, artist, album, year='', comment='', genre=255):
    y = year.strip()[:4] if year else ''
    return (b'TAG'
            + _field(title) + _field(artist) + _field(album)
            + y.encode('ascii', 'ignore').ljust(4, b'\x00')[:4]
            + _field(comment, 30)
            + bytes([genre if 0 <= genre <= 255 else 255]))


def fix_file(path, tags=None, dry_run=False):
    """原地重写 ID3v1。返回 (原编码描述, 新编码描述) 或 None（跳过）。"""
    try:
        size = os.path.getsize(path)
    except OSError as e:
        return ('error', str(e))
    if size < 128:
        return None

    if tags is None:
        tags = read_id3v2(path)
    else:
        # 兼容上层传进来的别的键名（ffprobe 用的是 date 而不是 year）
        t = dict(tags)
        for k in ('title', 'artist', 'album', 'year'):
            t.setdefault(k, '')
        if not t['year']:
            t['year'] = str(tags.get('date', '') or '')
        tags = t
    if not any(tags.values()):
        stem = os.path.splitext(os.path.basename(path))[0]
        if ' - ' in stem:
            a, t = stem.split(' - ', 1)
            tags = {'title': t.strip(), 'artist': a.strip(), 'album': '', 'year': ''}
        else:
            tags = {'title': stem, 'artist': '', 'album': '', 'year': ''}

    with open(path, 'rb') as f:
        f.seek(size - 128)
        old = f.read(128)

    old_enc = 'none'
    if old[:3] == b'TAG':
        raw = old[3:33].rstrip(b'\x00')
        if not raw:
            old_enc = 'empty'
        else:
            # 顺序很重要：GBK 几乎能"解码"任意字节（只是解出乱码），必须先用
            # 严格的 UTF-8 试，否则 UTF-8 字节会被误判成 GBK。
            if _try(raw, 'utf-8') and _looks_cjk(raw, 'utf-8'):
                old_enc = 'utf-8'
            elif _try(raw, 'gbk') and _looks_cjk(raw, 'gbk'):
                old_enc = 'gbk'
            else:
                old_enc = 'latin-1/other'
        # 保留原有的年份 / 备注 / 流派，避免抹掉信息
        year = old[93:97].rstrip(b'\x00').decode('ascii', 'ignore')
        comment = old[97:127].rstrip(b'\x00').decode('gbk', 'ignore')
        genre = old[127]
    else:
        year, comment, genre = '', '', 255

    if not year and tags.get('year'):
        year = tags['year']

    new = build_id3v1(tags.get('title', ''), tags.get('artist', ''),
                      tags.get('album', ''), year, comment, genre)

    if old[:3] == b'TAG' and old == new:
        return ('already', old_enc)

    if not dry_run:
        with open(path, 'r+b') as f:
            f.seek(size - 128)
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
    return (old_enc, 'gbk')


def _try(raw, enc):
    try:
        raw.decode(enc)
        return True
    except Exception:                                   # noqa: BLE001
        return False


def _looks_cjk(raw, enc):
    """粗判：解出来含中日韩字符才算真的对；纯 ASCII 两种都成立。"""
    if all(b < 0x80 for b in raw):
        return True
    try:
        s = raw.decode(enc)
    except Exception:                                   # noqa: BLE001
        return False
    return any('\u4e00' <= ch <= '\u9fff' or '\u3040' <= ch <= '\u30ff'
               or '\uac00' <= ch <= '\ud7af' for ch in s)


# ────────────────────────── 批处理 ──────────────────────────

def iter_mp3(root, recursive=False):
    root = os.path.abspath(root)
    if os.path.isfile(root):
        yield root
        return
    if recursive:
        for dirpath, _dirs, names in os.walk(root):
            for n in sorted(names):
                if n.lower().endswith(AUDIO_EXT):
                    yield os.path.join(dirpath, n)
    else:
        for n in sorted(os.listdir(root)):
            p = os.path.join(root, n)
            if os.path.isfile(p) and n.lower().endswith(AUDIO_EXT):
                yield p


def main():
    ap = argparse.ArgumentParser(description='把 MP3 的 ID3v1 标签改写为 GBK 编码（原地）')
    ap.add_argument('path', help='mp3 文件或目录')
    ap.add_argument('-r', '--recursive', action='store_true', help='递归子目录')
    ap.add_argument('-n', '--dry-run', action='store_true', help='只报告不写入')
    ap.add_argument('--check', action='store_true', help='同 --dry-run，只看现状')
    ap.add_argument('-v', '--verbose', action='store_true', help='逐个列出')
    a = ap.parse_args()
    a.dry_run = a.dry_run or a.check

    files = list(iter_mp3(a.path, a.recursive))
    if not files:
        print('没有找到 mp3 文件')
        return 1

    stat = {'gbk': 0, 'utf-8': 0, 'none': 0, 'empty': 0, 'latin-1/other': 0,
            'already': 0, 'error': 0}
    changed = 0
    print(f'共 {len(files)} 个文件{"（只检查，不写入）" if a.dry_run else ""}\n')
    for i, p in enumerate(files, 1):
        r = fix_file(p, dry_run=a.dry_run)
        name = os.path.basename(p)
        if r is None:
            stat['error'] += 1
            continue
        old, new = r
        if old == 'error':
            stat['error'] += 1
            print(f'  FAIL {name}: {new}')
            continue
        if old == 'already':
            stat['already'] += 1
            if a.verbose:
                print(f'  ok   {name}  （已是 GBK）')
            continue
        stat[old] = stat.get(old, 0) + 1
        changed += 1
        if a.verbose or a.dry_run:
            print(f'  {"would" if a.dry_run else "fix "} {name:<50} {old} → gbk')
        elif i % 20 == 0 or i == len(files):
            sys.stdout.write(f'\r  处理中 {i}/{len(files)}')
            sys.stdout.flush()
    if not a.verbose and not a.dry_run and changed:
        print()

    print('\n原编码分布：')
    for k in ('gbk', 'utf-8', 'latin-1/other', 'empty', 'none'):
        if stat[k]:
            print(f'  {k:<15} {stat[k]}')
    print(f'  {"已是 GBK":<15} {stat["already"]}')
    if stat['error']:
        print(f'  {"失败":<15} {stat["error"]}')
    print(f'\n{"待修正" if a.dry_run else "已修正"}：{changed} 个')
    return 0


if __name__ == '__main__':
    sys.exit(main())
