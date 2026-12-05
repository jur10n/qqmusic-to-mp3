#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ogg2mp3 —— Ogg Vorbis / FLAC 批量转「标准 MP3」的小工具

特性
  · 自动寻找 ffmpeg：脚本旁 bin/、.tools/ffmpeg-*/bin/、系统 PATH
  · 标准 CBR 320k（可选 VBR / 自定义码率 / 重采样 / 单声道）
  · 元数据：Vorbis 注释 → ID3v2.3 + ID3v1（含音轨级注释，避免丢歌名歌手）
  · 封面：自动从 Vorbis 的 METADATA_BLOCK_PICTURE 提取，写成 ID3 APIC
    （ffmpeg 不做这个映射，所以单独实现；封面写失败会自动回退无封面转码）
  · 原子写入：先写 .mp3.part，复核通过才改名，失败不会留下半成品
  · 复核：ffprobe 比对时长/编码，偏差超阈值直接丢弃；无 ffprobe 时跳过复核
  · 已存在的输出默认跳过，--force 覆盖重转

用法
  python ogg2mp3.py <文件或目录> [...]
  python ogg2mp3.py "C:/Music/VipSongsDownload" -o "C:/Music/mp3"
  python ogg2mp3.py song.ogg --vbr            # VBR ≈190k
  python ogg2mp3.py ./music -r -j 2           # 递归 + 双路并行
  python ogg2mp3.py ./music --dry-run         # 只列计划
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

DEFAULT_EXT = {'.ogg', '.oga'}
HERE = os.path.dirname(os.path.abspath(__file__))


# ───────────────────────────── ffmpeg 定位 ─────────────────────────────
def _candidates(name):
    exe = name + ('.exe' if os.name == 'nt' else '')
    yield os.path.join(HERE, 'bin', exe)
    yield os.path.join(HERE, '.tools', 'bin', exe)
    tools = os.path.join(HERE, '.tools')
    if os.path.isdir(tools):
        for d in sorted(os.listdir(tools)):
            yield os.path.join(tools, d, 'bin', exe)
            yield os.path.join(tools, d, exe)
    found = shutil.which(name)
    if found:
        yield found


def find_tool(name):
    for p in _candidates(name):
        if p and os.path.isfile(p):
            return p
    return None


def require_ffmpeg():
    ffmpeg = find_tool('ffmpeg')
    if not ffmpeg:
        sys.exit(
            "找不到 ffmpeg。三种解决方式任选：\n"
            "  1) 把 ffmpeg.exe 放进本脚本旁的 bin/ 目录\n"
            "  2) 下载静态构建解压到 .tools/ 下（形如 .tools/ffmpeg-*/bin/ffmpeg.exe）\n"
            "  3) 把 ffmpeg 加入系统 PATH\n"
            "下载：https://www.gyan.dev/ffmpeg/builds/  或  https://github.com/BtbN/FFmpeg-Builds/releases"
        )
    return ffmpeg, find_tool('ffprobe')


# ───────────────────────────── 封面提取 ─────────────────────────────
def extract_cover(src, workdir):
    """从 Ogg Vorbis 的 METADATA_BLOCK_PICTURE 抠出内嵌封面。

    注释值是 base64 的 FLAC PICTURE 结构：
    u32 type | u32 mimeLen | mime | u32 descLen | desc |
    u32 w | u32 h | u32 depth | u32 colors | u32 dataLen | data
    """
    if not src.lower().endswith(('.ogg', '.oga')):
        return None
    try:
        with open(src, 'rb') as f:
            head = f.read(512 * 1024)
    except OSError:
        return None
    marker = b'METADATA_BLOCK_PICTURE='
    i = head.find(marker)
    if i < 0:
        return None
    j = end = i + len(marker)
    b64chars = b'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/='
    while end < len(head) and head[end] in b64chars:
        end += 1
    b64 = head[j:end]
    try:
        blk = base64.b64decode(b64 + b'=' * (-len(b64) % 4))
    except Exception:
        return None
    try:
        p = 0
        (pic_type,) = struct.unpack('>I', blk[p:p + 4]); p += 4
        (mime_len,) = struct.unpack('>I', blk[p:p + 4]); p += 4
        mime = blk[p:p + mime_len].decode('ascii', 'ignore'); p += mime_len
        (desc_len,) = struct.unpack('>I', blk[p:p + 4]); p += 4
        p += desc_len + 16                       # desc + w/h/depth/colors
        (data_len,) = struct.unpack('>I', blk[p:p + 4]); p += 4
        data = blk[p:p + data_len]
    except struct.error:
        return None
    if data_len <= 64 or len(data) < 64:
        return None
    ext = {'image/png': '.png', 'image/webp': '.webp'}.get(mime.lower(), '.jpg')
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        ext = '.png'
    elif data[:2] == b'\xff\xd8':
        ext = '.jpg'
    path = os.path.join(workdir, f'cover_{pic_type}{ext}')
    with open(path, 'wb') as f:
        f.write(data)
    return path


# ───────────────────────────── 探测 ─────────────────────────────
def probe(ffprobe, path):
    if not ffprobe:
        return None
    cmd = [ffprobe, '-v', 'error', '-select_streams', 'a:0',
           '-show_entries',
           'stream=codec_name,sample_rate,channels,duration:format=duration,bit_rate',
           '-of', 'json', path]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if r.returncode != 0:
        raise RuntimeError(f'ffprobe 失败: {(r.stderr or "").strip()[:200]}')
    j = json.loads(r.stdout or '{}')
    st = (j.get('streams') or [{}])[0]
    fmt = j.get('format') or {}
    try:
        dur = float(st.get('duration') or fmt.get('duration') or 0)
    except (TypeError, ValueError):
        dur = 0.0
    return {
        'codec': st.get('codec_name'),
        'rate': int(st.get('sample_rate') or 0),
        'channels': int(st.get('channels') or 0),
        'duration': dur,
        'bitrate': int(float(fmt.get('bit_rate') or 0)),
    }


# ogg 解复用器会把这些内部字段塞进 metadata，不该进 ID3
JUNK_TAGS = {'end', 'endserial', 'endgran', 'encoder', 'vendor', 'language',
             'handler_name', 'major_brand', 'minor_version', 'compatible_brands',
             'creation_time', 'duration', 'size', 'bitrate', 'encoder_options'}

# Vorbis 习惯叫法 → ffmpeg/ID3 认得的名字
KEY_MAP = {'tracknumber': 'track', 'tracktotal': 'track', 'discnumber': 'disc',
           'disctotal': 'disc', 'albumartist': 'album_artist',
           'album artist': 'album_artist', 'description': 'comment',
           'date': 'date', 'year': 'date', 'organization': 'publisher'}


def read_tags(ffprobe, path):
    """读出干净的标签（格式级 + 音轨级合并，去掉内部字段）。"""
    if not ffprobe:
        return {}
    cmd = [ffprobe, '-v', 'error', '-show_entries', 'format_tags:stream_tags',
           '-select_streams', 'a:0', '-of', 'json', path]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if r.returncode != 0:
        return {}
    try:
        j = json.loads(r.stdout or '{}')
    except json.JSONDecodeError:
        return {}
    raw = {}
    raw.update(j.get('format', {}).get('tags') or {})
    for st in j.get('streams') or []:
        raw.update(st.get('tags') or {})

    out = {}
    for k, v in raw.items():
        kl = k.lower()
        if kl in JUNK_TAGS or not str(v).strip():
            continue
        out[KEY_MAP.get(kl, kl)] = str(v)
    return out


# ───────────────────────────── 转码 ─────────────────────────────
def _run_ffmpeg(ffmpeg, src, dst, a, cover, tmp, extra_tags=None):
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error', '-y', '-i', src]
    if cover:
        cmd += ['-i', cover]
    cmd += ['-map', '0:a:0']
    if cover:
        # Ogg 的封面藏在注释里，得我们自己当成第二路输入送进去
        cmd += ['-map', '1:v:0', '-c:v', 'copy', '-disposition:v:0', 'attached_pic']
    elif src.lower().endswith(('.flac', '.m4a', '.mp4')):
        # FLAC/M4A 的封面 ffmpeg 自己就认得，映射可选（'?' 表示没有也不报错）
        cmd += ['-map', '0:v:0?', '-c:v', 'copy', '-disposition:v:0', 'attached_pic']
    cmd += ['-c:a', 'libmp3lame']
    cmd += ['-q:a', str(a.vbr_quality)] if a.vbr else ['-b:a', f'{a.bitrate}k']
    if a.sample_rate:
        cmd += ['-ar', str(a.sample_rate)]
    if a.mono:
        cmd += ['-ac', '1']
    # 元数据：不复用 -map_metadata —— 那会把 ogg 解复用器的内部字段
    # （end/endgran/endserial）也当成标签写进 ID3，而且顺序难以控制。
    # 这里改成从 ffprobe 读出干净标签后逐个显式写入，可控且不会带垃圾。
    for k, v in (extra_tags or {}).items():
        cmd += ['-metadata', f'{k}={v}']
    cmd += ['-id3v2_version', '3', '-write_id3v1', '1', '-f', 'mp3', tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    return r.returncode, (r.stderr or '').strip()


QUALITY_SUFFIX = re.compile(r'_(H|SQ|HQ|MQ|LG|FLAC|DSD|HIRES|ATMOS|\d+)$', re.I)


def tags_from_name(src):
    """从「歌手 - 歌名_H」这类文件名猜出 artist/title（QQ 音乐下载的命名习惯）。"""
    stem = os.path.splitext(os.path.basename(src))[0]
    stem = QUALITY_SUFFIX.sub('', stem).strip()
    if ' - ' in stem:
        artist, title = stem.rsplit(' - ', 1)
        artist = artist.replace(' _ ', ' / ').strip()
        return {'artist': artist, 'title': title.strip()} if artist and title.strip() else {}
    return {'title': stem} if stem else {}


def convert(ffmpeg, ffprobe, src, dst, a):
    t0 = time.time()
    src_info = probe(ffprobe, src)
    if src_info and src_info['duration'] <= 0:
        raise RuntimeError('源文件时长为 0，可能已损坏')

    tmp = dst + '.part'
    if os.path.exists(tmp):
        os.remove(tmp)

    def cleanup():
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    try:
        with tempfile.TemporaryDirectory(prefix='o2m_') as wd:
            cover = None if a.no_cover else extract_cover(src, wd)
            tags = read_tags(ffprobe, src)
            if a.guess_tags:
                # 只补缺失的字段，绝不覆盖源文件里已有的准确信息
                for k, v in tags_from_name(src).items():
                    tags.setdefault(k, v)
            rc, err = _run_ffmpeg(ffmpeg, src, dst, a, cover, tmp, tags)
            if (rc != 0 or not os.path.exists(tmp)) and cover:
                # 封面这一步最容易出问题（webp 之类），回退成不带封面再来一次
                cleanup()
                rc, err = _run_ffmpeg(ffmpeg, src, dst, a, None, tmp, tags)
                cover = None
            if rc != 0 or not os.path.exists(tmp):
                raise RuntimeError(f'ffmpeg 失败: {err[:300] or "未知错误"}')

        out_info = probe(ffprobe, tmp)
        if src_info and out_info and src_info['duration'] > 0:
            drift = abs(out_info['duration'] - src_info['duration'])
            tol = max(1.0, src_info['duration'] * 0.01)
            if drift > tol:
                raise RuntimeError(f'时长不符（源 {src_info["duration"]:.2f}s → 出 '
                                   f'{out_info["duration"]:.2f}s），已丢弃')
        if out_info and out_info['codec'] != 'mp3':
            raise RuntimeError(f'输出编码异常: {out_info["codec"]}')

        os.replace(tmp, dst)
    except Exception:
        cleanup()          # 失败绝不留 .part 残渣
        raise

    # ffmpeg 的 -write_id3v1 会往 ID3v1 里写 UTF-8 字节，而规范只认 Latin-1，
    # 中文播放器按 GBK 读就是乱码（或直接放弃标签、退回显示文件名）。
    # 这里统一改写成 GBK —— 与 QQ 音乐自己产出的文件一致。
    try:
        import fix_id3v1
        fix_id3v1.fix_file(dst, tags=tags)
    except Exception as e:                              # noqa: BLE001
        print(f'        [警告] ID3v1 转 GBK 失败（不影响播放）: {e}')

    return {'src': src, 'dst': dst, 'src_info': src_info, 'out_info': out_info,
            'cover': has_cover(dst), 'seconds': time.time() - t0,
            'size': os.path.getsize(dst)}
    return {'src': src, 'dst': dst, 'src_info': src_info, 'out_info': out_info,
            'cover': has_cover(dst), 'seconds': time.time() - t0,
            'size': os.path.getsize(dst)}


# ───────────────────────────── 文件收集 ─────────────────────────────
def collect(targets, exts, recursive):
    files = []
    for t in targets:
        if os.path.isdir(t):
            if recursive:
                for root, _d, names in os.walk(t):
                    files += [os.path.join(root, n) for n in names
                              if os.path.splitext(n)[1].lower() in exts]
            else:
                files += [os.path.join(t, n) for n in sorted(os.listdir(t))
                          if os.path.splitext(n)[1].lower() in exts
                          and os.path.isfile(os.path.join(t, n))]
        elif os.path.isfile(t):
            files.append(t)
        else:
            print(f'  跳过（路径不存在）: {t}')
    return sorted(set(files))


def human(n):
    return f'{n / 1e6:.2f}MB'


def unique_path(path, claimed, ignore_disk=False):
    """撞名时追加 (1)(2)…；ignore_disk=True 时只避开本批次已占用的名字
    （覆盖模式下磁盘上的旧文件会被删掉，不该再避让）。"""
    stem, ext = os.path.splitext(path)
    cand, i = path, 1
    while cand.lower() in claimed or (not ignore_disk and os.path.exists(cand)):
        cand = f'{stem} ({i}){ext}'
        i += 1
    return cand


def has_cover(path):
    """看输出文件里有没有 APIC 帧（比信 ffmpeg 的日志更直接）。"""
    try:
        with open(path, 'rb') as f:
            return b'APIC' in f.read(4 * 1024 * 1024)
    except OSError:
        return False


def fmt_dur(s):
    return f'{int(s // 60)}:{s % 60:05.2f}'


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description='Ogg Vorbis / FLAC → 标准 MP3 批量转码',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n'
               '  python ogg2mp3.py "C:/Music/VipSongsDownload" -o "C:/Music/mp3"\n'
               '  python ogg2mp3.py song.ogg --vbr\n'
               '  python ogg2mp3.py ./music -r -j 2 --bitrate 192\n')
    ap.add_argument('targets', nargs='+', help='源文件或目录')
    ap.add_argument('-o', '--out-dir', help='输出目录（默认与源同目录）')
    ap.add_argument('-b', '--bitrate', type=int, default=320,
                    choices=[128, 160, 192, 224, 256, 320], help='CBR 码率 kbps，默认 320')
    ap.add_argument('--vbr', action='store_true', help='改用 VBR（-q:a）')
    ap.add_argument('--vbr-quality', type=int, default=2, choices=range(0, 10), metavar='0-9',
                    help='VBR 质量，默认 2（≈190k）')
    ap.add_argument('--sample-rate', type=int, help='重采样，例如 44100（默认保持源）')
    ap.add_argument('--mono', action='store_true', help='转单声道')
    ap.add_argument('--no-cover', action='store_true', help='不提取内嵌封面')
    ap.add_argument('--guess-tags', action='store_true',
                    help='源文件没标签时，按「歌手 - 歌名_H」文件名补 title/artist')
    ap.add_argument('--ext', help='自定义源扩展名，逗号分隔（默认 ogg,oga）')
    ap.add_argument('-r', '--recursive', action='store_true', help='递归子目录')
    ap.add_argument('-f', '--force', action='store_true', help='已存在也覆盖重转')
    ap.add_argument('-j', '--jobs', type=int, default=1, help='并行文件数，默认 1')
    ap.add_argument('--dry-run', action='store_true', help='只打印计划，不执行')
    a = ap.parse_args()

    exts = ({'.' + e.strip().lstrip('.').lower() for e in a.ext.split(',')}
            if a.ext else DEFAULT_EXT)
    files = collect(a.targets, exts, a.recursive)
    if not files:
        print(f'没有找到 {",".join(sorted(exts))} 文件')
        return 1

    todo, skipped = [], 0
    claimed = set()
    for f in files:
        dst_dir = a.out_dir or os.path.dirname(os.path.abspath(f))
        stem = os.path.splitext(os.path.basename(f))[0]
        dst = os.path.join(dst_dir, stem + '.mp3')
        if dst.lower() in claimed:
            # 同批次同名（如 x.ogg 与 x.flac）：用源扩展名区分，保证可重复、不累积 (1)(2)
            src_ext = os.path.splitext(f)[1].lstrip('.').lower()
            dst = unique_path(os.path.join(dst_dir, f'{stem}_{src_ext}.mp3'),
                              claimed, ignore_disk=a.force)
        elif os.path.exists(dst) and not a.force:
            skipped += 1
            print(f'  跳过（已存在）: {os.path.basename(dst)}')
            continue
        claimed.add(dst.lower())
        todo.append((f, dst, dst_dir))

    print(f'\n待转 {len(todo)} 个，跳过 {skipped} 个')
    if not todo:
        return 0
    if a.dry_run:
        for f, d, _ in todo:
            print(f'  {os.path.basename(f)}  →  {d}')
        return 0

    ffmpeg, ffprobe = require_ffmpeg()
    ver = subprocess.run([ffmpeg, '-version'], capture_output=True, text=True,
                         encoding='utf-8', errors='replace').stdout.splitlines()[0]
    print(f'编码器: {ver.split(" Copyright")[0]}')
    print(f'参数  : {"VBR -q:a " + str(a.vbr_quality) if a.vbr else "CBR " + str(a.bitrate) + "k"}'
          f'{"  单声道" if a.mono else ""}'
          f'{"  重采样 " + str(a.sample_rate) if a.sample_rate else ""}'
          f'{"  无封面" if a.no_cover else ""}'
          f'{"" if ffprobe else "  (无 ffprobe，跳过复核)"}\n')

    for _f, d, dd in todo:
        os.makedirs(dd, exist_ok=True)

    ok = fail = 0
    total_out = total_src = 0
    report = []
    t0 = time.time()

    def work(item):
        src, dst, _dd = item
        if a.force and os.path.exists(dst):
            os.remove(dst)                      # 覆盖语义：真覆盖，不产生 (1)
        return convert(ffmpeg, ffprobe, src, dst, a)

    with ThreadPoolExecutor(max_workers=max(1, a.jobs)) as ex:
        futs = {ex.submit(work, it): it for it in todo}
        for n, fut in enumerate(as_completed(futs), 1):
            src = futs[fut][0]
            print(f'[{n}/{len(todo)}] {os.path.basename(src)}')
            try:
                r = fut.result()
                ok += 1
                total_out += r['size']
                total_src += os.path.getsize(src)
                report.append(r)
                si, oi = r['src_info'], r['out_info']
                head = (f'{si["codec"]} {si["rate"]}Hz/{si["channels"]}ch'
                        if si else '源未知')
                tail = (f'mp3 {oi["bitrate"] // 1000}k  {fmt_dur(oi["duration"])}'
                        if oi else '已生成')
                print(f'      OK   {human(os.path.getsize(src))} → {human(r["size"])}'
                      f'   {head} → {tail}'
                      f'{"  [封面]" if r["cover"] else ""}   {r["seconds"]:.1f}s')
            except Exception as e:
                fail += 1
                print(f'      FAIL {e}')

    el = time.time() - t0
    print(f'\n{"─" * 60}')
    print(f'完成 {ok}，失败 {fail}，耗时 {el:.1f}s')
    if ok and total_src:
        print(f'输出合计 {human(total_out)}（源 {human(total_src)}，占 {total_out / total_src * 100:.0f}%）')

    if report:
        log_dir = a.out_dir or os.path.dirname(os.path.abspath(report[0]['src']))
        os.makedirs(log_dir, exist_ok=True)
        log = os.path.join(log_dir, 'ogg2mp3.log')
        try:
            with open(log, 'a', encoding='utf-8') as f:
                f.write(f'\n# {time.strftime("%Y-%m-%d %H:%M:%S")}  '
                        f'{"VBR q" + str(a.vbr_quality) if a.vbr else str(a.bitrate) + "k CBR"}\n')
                for r in report:
                    oi = r['out_info'] or {}
                    f.write(f"{os.path.basename(r['dst'])}\t"
                            f"{oi.get('bitrate', 0) // 1000}k\t"
                            f"{oi.get('duration', 0):.2f}s\t{r['size']}\n")
            print(f'日志: {log}')
        except OSError:
            pass
    return 0 if fail == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
