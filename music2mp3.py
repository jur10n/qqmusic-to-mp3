#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""music2mp3 —— 整个音乐库一键整理：扫描 → 解密 → 去重 → 转 MP3

和 ogg2mp3.py 的分工：
  ogg2mp3.py   只管「一个音频文件 → 一个 mp3」，是底层零件
  music2mp3.py 负责编排：决定处理哪些文件、哪些是重复的、解密交给谁

处理链路
  .mgg/.mflac/.mmp4 …  ──解密──┐
  .ogg/.flac/.m4a …    ────────┼──► 音频指纹去重 ──► libmp3lame ──► out/*.mp3
  .mp3                 ────────┘                                   （直接复制）

去重是三级判定，任何一级命中即视为重复：
  1. 解码后音频 MD5 完全相同
  2. Chromaprint 声学指纹相似度 ≥ 阈值（同一首歌不同码率/容器/来源都能认出来）
  3. 时长差 > 5 秒的一律不算重复（同名不同版本，比如 Live 与录音室版）

保留策略：无损 > Vorbis/Opus > MP3/AAC，同档取码率高者。

用法
  python music2mp3.py                                  # 扫 C:/Users/Administrator/Music
  python music2mp3.py "D:/Music" -o "D:/Music/mp3"
  python music2mp3.py --dry-run                        # 只扫描+去重，不转码
  python music2mp3.py --force                          # 重转已有的 mp3
  python music2mp3.py --recheck                        # 忽略缓存，重新算指纹
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed

HERE = os.path.dirname(os.path.abspath(__file__))
REF = os.path.join(HERE, '.ref')
for p in (HERE, REF):
    if p not in sys.path:
        sys.path.insert(0, p)

import ogg2mp3 as o2m  # noqa: E402

# ───────────────────────────── 常量 ─────────────────────────────
ENC_EXTS = {'.mgg', '.mgg0', '.mgg1', '.mgg2', '.mflac', '.mflac0', '.mflac1',
            '.mmp4', '.qmc0', '.qmc2', '.qmc3', '.qmc4', '.qmc6', '.qmc8',
            '.qmcflac', '.qmcogg', '.tkm', '.bkcmp3', '.bkcflac',
            '.tm0', '.tm2', '.tm3', '.tm6'}
PLAIN_EXTS = {'.ogg', '.oga', '.flac', '.mp3', '.m4a', '.aac', '.wav', '.opus'}
LOSSLESS = {'flac', 'alac', 'wavpack', 'ape', 'pcm_s16le', 'pcm_s24le', 'wav'}

FP_SECONDS = 150          # 指纹只取前 150 秒，足够区分且快
FP_SIM_THRESHOLD = 0.90   # 比特级相似度阈值（同曲实测 ≥0.983，异曲 ≈0.54）
DUR_TOLERANCE = 5.0       # 时长差超过这么多秒就不认为是同一首歌

INDEX_NAME = '_index.json'
REPORT_NAME = '_report.json'


# ───────────────────────────── 小工具 ─────────────────────────────
def human(n):
    return f'{n / 1e6:.1f}MB'


def fmt_dur(s):
    return f'{int(s // 60)}:{s % 60:04.1f}'


def short(s, n=52):
    return s if len(s) <= n else s[:n - 1] + '…'


def md5_of(path, limit=None):
    h = hashlib.md5()
    with open(path, 'rb') as f:
        left = limit
        while True:
            n = 1 << 20 if left is None else min(1 << 20, left)
            if n <= 0:
                break
            b = f.read(n)
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
    return h.hexdigest()


# ───────────────────────────── 扫描 ─────────────────────────────
def scan(root, out_dir, excludes, max_age_skip):
    """递归收集音频文件，返回 [(path, kind)]，kind ∈ {'enc','plain'}。"""
    root = os.path.abspath(root)
    out_abs = os.path.abspath(out_dir).lower()
    ex = {e.lower() for e in excludes}
    found, young = [], []
    for dirpath, dirnames, names in os.walk(root):
        keep = []
        for d in dirnames:
            full = os.path.join(dirpath, d)
            if full.lower() == out_abs or d.startswith('.') or d.lower() in ex:
                continue
            keep.append(d)
        dirnames[:] = keep
        for n in names:
            ext = os.path.splitext(n)[1].lower()
            if ext in ENC_EXTS:
                kind = 'enc'
            elif ext in PLAIN_EXTS:
                kind = 'plain'
            else:
                continue
            p = os.path.join(dirpath, n)
            try:
                age = time.time() - os.path.getmtime(p)
            except OSError:
                continue
            if age < max_age_skip:
                young.append(p)
                continue
            found.append((p, kind))
    return found, young


# ───────────────────────────── 指纹 ─────────────────────────────
def fingerprint(ffmpeg, path, seconds=FP_SECONDS):
    cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error',
           '-i', path, '-t', str(seconds), '-f', 'chromaprint',
           '-fp_format', 'raw', '-']
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        return b''
    return r.stdout if r.returncode == 0 and r.stdout else b''


def fp_sim(a, b, max_shift=12):
    """两段 Chromaprint raw 指纹的相似度。

    Chromaprint 每帧是一个 32 位子指纹，码率/容器变了只会翻转部分比特，
    所以按「整帧是否相等」比会很离谱（实测同曲 0.6~0.8），必须按位比。
    实现上把整段指纹打包成一个大整数，一次异或 + popcount 即可。
    实测：同曲不同码率 0.983~1.000，不同曲 0.54 左右。
    """
    n, m = len(a) // 4, len(b) // 4
    if n < 8 or m < 8:
        return 0.0
    X = int.from_bytes(a[:n * 4], 'little')
    Y = int.from_bytes(b[:m * 4], 'little')
    best = 0.0
    for sh in range(-max_shift, max_shift + 1):
        if sh >= 0:
            A, B, L = X, Y >> (32 * sh), min(n, m - sh)
        else:
            A, B, L = X >> (32 * -sh), Y, min(n + sh, m)
        if L < 8:
            continue
        mask = (1 << (32 * L)) - 1
        diff = ((A & mask) ^ (B & mask)).bit_count()
        sim = 1 - diff / (32 * L)
        if sim > best:
            best = sim
    return best


# ───────────────────────────── 分析（子进程执行）─────────────────────────────
def analyze_one(job):
    """解密 + 探测 + 算指纹 + 算哈希。返回值必须可 pickle。"""
    import qqdec
    src = job['path']
    rec = {'src': src, 'enc': job['enc'], 'inter': None, 'md5': None,
           'fp': b'', 'tags': {}, 'info': None, 'dur': 0.0, 'error': None}
    inter = src
    try:
        if job['enc']:
            r = qqdec.decrypt_file(src, job['tmpdir'], ekey=job['ekey'], verbose=False)
            inter = r['path']
        rec['inter'] = inter
        rec['info'] = o2m.probe(job['ffprobe'], inter)
        rec['tags'] = o2m.read_tags(job['ffprobe'], inter)
        rec['dur'] = (rec['info'] or {}).get('duration', 0) or 0
        rec['fp'] = fingerprint(job['ffmpeg'], inter)
        rec['md5'] = md5_of(inter)
    except Exception as e:                       # noqa: BLE001
        rec['error'] = f'{type(e).__name__}: {e}'
    return rec


# ───────────────────────────── 去重 ─────────────────────────────
def quality_score(rec):
    """保留优先级：无损 > Vorbis/Opus > MP3/AAC；同档比码率。"""
    i = rec.get('info') or {}
    codec = (i.get('codec') or '').lower()
    br = i.get('bitrate') or 0
    if codec in LOSSLESS:
        return 2_000_000 + (i.get('rate') or 0) / 1000
    if codec in ('vorbis', 'opus'):
        return 1_000_000 + br / 1000
    return 500_000 + br / 1000


def dedupe(records):
    """返回 (keepers, dup_groups)。dup_groups 里每组是 [keeper, *dropped]。"""
    groups = []                                  # 并查集：列表合并
    owner = {}                                   # md5 -> group index
    for rec in records:
        if rec['error'] or not rec['md5']:
            continue
        g = owner.get(rec['md5'])
        if g is None:
            owner[rec['md5']] = len(groups)
            groups.append([rec])
        else:
            groups[g].append(rec)

    # 指纹聚类（在同一批内两两比，n 通常 <200，代价可忽略）
    changed = True
    while changed:
        changed = False
        for i in range(len(groups)):
            for j in range(i + 1, len(groups)):
                if not groups[i] or not groups[j]:
                    continue
                a, b = groups[i][0], groups[j][0]
                if abs(a['dur'] - b['dur']) > DUR_TOLERANCE:
                    continue
                if fp_sim(a['fp'], b['fp']) < FP_SIM_THRESHOLD:
                    continue
                groups[i].extend(groups[j])
                groups[j] = []
                changed = True

    keepers, dup_groups = [], []
    for g in groups:
        if not g:
            continue
        g.sort(key=quality_score, reverse=True)
        keepers.append(g[0])
        if len(g) > 1:
            dup_groups.append(g)

    failed = [r for r in records if r['error']]
    return keepers, dup_groups, failed


# ───────────────────────────── 命名 ─────────────────────────────
QUALITY_SUFFIX = re.compile(r'_(H|SQ|HQ|MP3|MQ|LG|FLAC|DSD|HIRES|ATMOS|\d+)$', re.I)

# QQ 下载把非法字符替换成了 _，这里还原（顺序有意义：先处理成对出现的）
NAME_RULES = [
    (re.compile(r'\s_\s'), ' & '),      # "A _ B" 原本是 "A / B"
    (re.compile(r'feat_ '), 'feat. '),
    (re.compile(r'ver_\)'), 'ver.)'),
    (re.compile(r'_ \('), ' ('),
]


def out_stem(src, strip=True, title_only=True):
    stem = os.path.splitext(os.path.basename(src))[0]
    if strip:
        stem = QUALITY_SUFFIX.sub('', stem).strip()
    # QQ 下载时把 / 等非法字符换成了 _，还原成人看得懂的写法
    # （播放器只显示文件名，这些占位符会直接暴露出来）
    for _pat, _rep in NAME_RULES:
        stem = _pat.sub(_rep, stem)
    stem = re.sub(r'\s{2,}', ' ', stem).strip()
    # 播放器不读标签、只显示文件名，所以默认只留歌名（"歌手 - 歌名" → "歌名"）
    if title_only and ' - ' in stem:
        stem = stem.split(' - ', 1)[1].strip()
    return stem or '未命名'


# ───────────────────────────── 索引缓存 ─────────────────────────────
def load_index(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            d = json.load(f)
        return d.get('entries') or {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_index(path, entries):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'version': 1, 'updated': time.strftime('%Y-%m-%d %H:%M:%S'),
                   'entries': entries}, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def rec_to_entry(rec, status, dst=None, dup_of=None):
    return {
        'size': os.path.getsize(rec['src']) if os.path.exists(rec['src']) else 0,
        'mtime': int(os.path.getmtime(rec['src'])) if os.path.exists(rec['src']) else 0,
        'dur': round(rec['dur'], 2),
        'codec': (rec['info'] or {}).get('codec'),
        'bitrate': (rec['info'] or {}).get('bitrate'),
        'md5': rec['md5'],
        'fp': base64.b64encode(rec['fp']).decode() if rec['fp'] else '',
        'tags': rec['tags'],
        'status': status,
        'dst': dst,
        'dup_of': dup_of,
    }


def entry_to_rec(path, e):
    return {
        'src': path, 'enc': os.path.splitext(path)[1].lower() in ENC_EXTS,
        'inter': None, 'md5': e.get('md5'),
        'fp': base64.b64decode(e['fp']) if e.get('fp') else b'',
        'tags': e.get('tags') or {},
        'info': {'codec': e.get('codec'), 'bitrate': e.get('bitrate') or 0,
                 'duration': e.get('dur') or 0, 'rate': 0, 'channels': 0},
        'dur': e.get('dur') or 0, 'error': None,
    }


def same_file(path, e):
    try:
        st = os.stat(path)
    except OSError:
        return False
    return e.get('size') == st.st_size and e.get('mtime') == int(st.st_mtime)


# ───────────────────────────── 主流程 ─────────────────────────────
def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description='QQ 音乐库一键整理：解密 → 去重 → 转 MP3',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='示例:\n'
               '  python music2mp3.py\n'
               '  python music2mp3.py "D:/Music" -o "D:/Music/mp3" -j 8\n'
               '  python music2mp3.py --dry-run\n')
    ap.add_argument('root', nargs='?', default=r'C:\Users\Administrator\Music',
                    help='音乐库根目录（默认 C:/Users/Administrator/Music）')
    ap.add_argument('-o', '--out-dir', help='MP3 输出目录（默认 <root>/mp3）')
    ap.add_argument('-b', '--bitrate', type=int, default=320,
                    choices=[128, 160, 192, 224, 256, 320], help='CBR 码率，默认 320')
    ap.add_argument('-j', '--jobs', type=int, default=min(8, (os.cpu_count() or 4)),
                    help='并行度，默认 CPU 数（上限 8）')
    ap.add_argument('--exclude', action='append', default=['work'],
                    help='排除的子目录名（可多次指定，默认排除 work）')
    ap.add_argument('--min-age', type=float, default=20,
                    help='文件最后修改时间在这个秒数内则跳过（认为正在下载），默认 20')
    ap.add_argument('--dry-run', action='store_true', help='只扫描 + 去重，不转码')
    ap.add_argument('--force', action='store_true', help='输出已存在也重新转码')
    ap.add_argument('--recheck', action='store_true', help='忽略索引缓存，全部重算')
    ap.add_argument('--keep-suffix', action='store_true',
                    help='保留文件名里的 _H/_SQ 等音质标记（默认去掉）')
    ap.add_argument('--keep-artist', action='store_true',
                    help='文件名保留「歌手 - 」前缀（默认只留歌名，因为播放器只显示文件名）')
    ap.add_argument('--keep-intermediate', action='store_true',
                    help='保留解密出的中间文件（默认转完就删）')
    a = ap.parse_args()

    root = os.path.abspath(a.root)
    out_dir = os.path.abspath(a.out_dir or os.path.join(root, 'mp3'))
    os.makedirs(out_dir, exist_ok=True)
    index_path = os.path.join(out_dir, INDEX_NAME)
    stage_tmp = os.path.join(out_dir, '.stage')

    t_start = time.time()
    print(f'音乐库 : {root}')
    print(f'输出   : {out_dir}')

    files, young = scan(root, out_dir, a.exclude, a.min_age)
    if not files:
        print('没有找到可处理的音频文件')
        return 0
    n_enc = sum(1 for _p, k in files if k == 'enc')
    print(f'扫描   : {len(files)} 个音频（加密 {n_enc} / 普通 {len(files) - n_enc}）'
          f'{"，跳过 " + str(len(young)) + " 个疑似下载中" if young else ""}')
    for p in young[:5]:
        print(f'         跳过（刚修改过）: {os.path.basename(p)}')

    index = {} if a.recheck else load_index(index_path)

    # ── 阶段 1：解密 + 探测 + 指纹 ──
    ffmpeg, ffprobe = o2m.require_ffmpeg()
    os.makedirs(stage_tmp, exist_ok=True)

    records, cached = [], 0
    todo = []
    for path, kind in files:
        e = index.get(path)
        if e and not a.recheck and same_file(path, e) and e.get('fp') and e.get('md5'):
            records.append(entry_to_rec(path, e))
            cached += 1
        else:
            todo.append((path, kind))

    print(f'缓存命中 {cached} 个，需要处理 {len(todo)} 个\n')

    # ekey 在主进程里预先取好（子进程就不用各自扫一遍客户端内存）
    ekeys = {}
    enc_todo = [p for p, k in todo if k == 'enc']
    if enc_todo:
        import qqdec
        cred = None
        try:
            cred = qqdec.get_credentials()
            print(f'登录态 : uin={cred["uin"]}（从 QQ 音乐进程读取）')
        except Exception as ex:                  # noqa: BLE001
            print(f'登录态 : 读取失败 —— {ex}')
        bad = 0
        tty = sys.stdout.isatty()
        for i, p in enumerate(enc_todo, 1):
            if tty:
                sys.stdout.write(f'\rekey   : {i}/{len(enc_todo)}')
                sys.stdout.flush()
            try:
                meta = qqdec.parse_musicex_footer(p)
                ekeys[p] = qqdec.get_ekey(meta, cred)
            except Exception as ex:              # noqa: BLE001
                ekeys[p] = None
                bad += 1
                if bad <= 3:
                    print(f'\n         {os.path.basename(p)}: {ex}')
        if tty:
            sys.stdout.write(f'\rekey   : {len(enc_todo) - bad} 个就绪，{bad} 个失败\n\n')
        else:
            print(f'rekey   : {len(enc_todo) - bad} 个就绪，{bad} 个失败\n')

    jobs = []
    for path, kind in todo:
        h = hashlib.md5(os.path.abspath(path).encode('utf-8')).hexdigest()[:10]
        jobs.append({'path': path, 'enc': kind == 'enc', 'ekey': ekeys.get(path),
                     'ffmpeg': ffmpeg, 'ffprobe': ffprobe,
                     'tmpdir': os.path.join(stage_tmp, h)})

    if len(jobs) > 1 and any(j['enc'] for j in jobs):
        # 解密是纯 Python 的 RC4，多线程会被 GIL 卡住，必须用多进程
        with ProcessPoolExecutor(max_workers=max(1, a.jobs)) as ex:
            futs = {ex.submit(analyze_one, j): j for j in jobs}
            for n, fut in enumerate(as_completed(futs), 1):
                j = futs[fut]
                try:
                    rec = fut.result()
                except Exception as e:           # noqa: BLE001
                    rec = {'src': j['path'], 'enc': j['enc'], 'inter': None, 'md5': None,
                           'fp': b'', 'tags': {}, 'info': None, 'dur': 0.0,
                           'error': f'worker 崩溃: {e}'}
                records.append(rec)
                tag = 'DEC' if j['enc'] else 'READ'
                name = short(os.path.basename(j['path']))
                if rec['error']:
                    print(f'[{n}/{len(jobs)}] {tag} {name}\n        ✗ {short(rec["error"], 110)}')
                else:
                    i = rec['info'] or {}
                    print(f'[{n}/{len(jobs)}] {tag} {name}\n'
                          f'        {i.get("codec", "?"):<7} {(i.get("bitrate") or 0) // 1000:>3}k '
                          f'{fmt_dur(rec["dur"])}  指纹 {len(rec["fp"]) // 4} 帧')
    else:
        for n, j in enumerate(jobs, 1):
            rec = analyze_one(j)
            records.append(rec)
            print(f'[{n}/{len(jobs)}] {"DEC" if j["enc"] else "READ"} '
                  f'{short(os.path.basename(j["path"]), 60)}'
                  f'{"  ✗ " + short(rec["error"], 90) if rec["error"] else ""}')

    # ── 阶段 2：去重 ──
    print(f'\n{"─" * 66}\n去重   : 计算中…')
    keepers, dup_groups, failed = dedupe(records)
    n_dropped = sum(len(g) - 1 for g in dup_groups)
    print(f'去重   : {len(records)} 个 → 保留 {len(keepers)}，'
          f'重复 {len(dup_groups)} 组 / 丢弃 {n_dropped}')

    if dup_groups:
        print()
        for g in dup_groups:
            k = g[0]
            print(f'  重复组（保留 {os.path.basename(k["src"])}）')
            for d in g[1:]:
                sim = fp_sim(k['fp'], d['fp'])
                print(f'    ✗ {os.path.basename(d["src"])}'
                      f'   指纹 {sim * 100:.1f}%  时长 {fmt_dur(d["dur"])}')

    if failed:
        print(f'\n出错   : {len(failed)} 个')
        for r in failed[:10]:
            print(f'    {os.path.basename(r["src"])}: {short(r["error"], 100)}')
        if len(failed) > 10:
            print(f'    … 另有 {len(failed) - 10} 个')

    # ── 阶段 3：转码 ──
    claimed = set()
    plan = []
    skipped_exist = 0
    for rec in keepers:
        stem = out_stem(rec['src'], strip=not a.keep_suffix,
                        title_only=not a.keep_artist)
        dst = os.path.join(out_dir, stem + '.mp3')
        if dst.lower() in claimed:
            # 本批次内重名（不同歌曲同名）：避开已占用的名字，也避开磁盘上的旧文件
            dst = o2m.unique_path(dst, claimed, ignore_disk=False)
        claimed.add(dst.lower())
        if os.path.exists(dst) and not a.force:
            skipped_exist += 1
            rec['_dst'] = dst
            rec['_status'] = 'skipped'
            continue
        plan.append((rec, dst))

    print(f'\n转码   : {len(plan)} 个待转，{skipped_exist} 个已存在跳过')
    if a.dry_run:
        for rec, dst in plan[:20]:
            print(f'  {short(os.path.basename(rec["src"]), 46):<48} → {os.path.basename(dst)}')
        if len(plan) > 20:
            print(f'  … 另有 {len(plan) - 20} 个')
        return 0

    ns = argparse.Namespace(bitrate=a.bitrate, vbr=False, vbr_quality=2, sample_rate=None,
                            mono=False, no_cover=False, guess_tags=True, force=a.force)

    def transcode(item):
        rec, dst = item
        src_for_conv = rec['inter'] or rec['src']
        if src_for_conv.lower().endswith('.mp3'):
            # 源本来就是 mp3，重编码只会二次损失，直接复制
            import shutil
            tmp = dst + '.part'
            shutil.copyfile(src_for_conv, tmp)
            os.replace(tmp, dst)
            return {'dst': dst, 'size': os.path.getsize(dst), 'seconds': 0.0,
                    'copied': True, 'cover': False,
                    'src_info': rec['info'], 'out_info': rec['info']}
        return o2m.convert(ffmpeg, ffprobe, src_for_conv, dst, ns)

    ok = fail = 0
    total_out = 0
    t0 = time.time()
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, a.jobs)) as ex:
        futs = {ex.submit(transcode, it): it for it in plan}
        for fut in as_completed(futs):
            rec, dst = futs[fut]
            done += 1
            print(f'[{done}/{len(plan)}] {short(os.path.basename(rec["src"]), 54)}')
            try:
                r = fut.result()
            except Exception as e:               # noqa: BLE001
                fail += 1
                rec['_status'] = 'failed'
                rec['_error'] = str(e)
                print(f'        FAIL {short(str(e), 110)}')
                continue
            ok += 1
            total_out += r['size']
            rec['_dst'] = dst
            rec['_status'] = 'converted'
            how = '复制' if r.get('copied') else '转码'
            print(f'        OK {how} → {os.path.basename(dst)}'
                  f'  {human(r["size"])}'
                  f'{"  [封面]" if r.get("cover") else ""}'
                  f'  {r["seconds"]:.1f}s')

    el = time.time() - t0

    # ── 索引与报告 ──
    keeper_ids = {id(r) for r in keepers}
    for rec in records:
        status = rec.get('_status')
        if status is None:
            if rec['error']:
                status = 'failed'
            elif id(rec) in keeper_ids:
                status = 'kept'
            else:
                status = 'dup'
        dup_of = None
        for g in dup_groups:
            if rec in g[1:]:
                dup_of = g[0]['src']
        index[rec['src']] = rec_to_entry(rec, status, rec.get('_dst'), dup_of)
    save_index(index_path, index)

    lib = {}
    for e in index.values():
        s = e.get('status') or 'unknown'
        lib[s] = lib.get(s, 0) + 1
    report = {
        'time': time.strftime('%Y-%m-%d %H:%M:%S'),
        'root': root, 'out_dir': out_dir,
        'scanned': len(files), 'encrypted': n_enc, 'cached': cached,
        'converted': ok, 'failed': fail, 'duplicates': n_dropped,
        'skipped_existing': skipped_exist, 'seconds': round(el, 1),
        'library': lib,
        'dup_groups': [[r['src'] for r in g] for g in dup_groups],
        'failures': [{'src': r['src'], 'error': r['error']} for r in failed],
    }
    with open(os.path.join(out_dir, REPORT_NAME), 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    print(f'\n{"═" * 66}')
    print(f'完成   : 转码 {ok}，失败 {fail}，重复丢弃 {n_dropped}，'
          f'已存在跳过 {skipped_exist}，耗时 {el:.1f}s')
    if ok:
        print(f'输出   : {human(total_out)}  →  {out_dir}')
    print(f'报告   : {os.path.join(out_dir, REPORT_NAME)}')
    print(f'总耗时 : {time.time() - t_start:.1f}s')

    if not a.keep_intermediate and os.path.isdir(stage_tmp):
        import shutil
        shutil.rmtree(stage_tmp, ignore_errors=True)

    return 0 if fail == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
