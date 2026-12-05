"""QQ 音乐 musicex (.mgg/.mflac) 本地解密工具

流程：解析 musicex footer → 从 QQMusic.exe 进程取登录态 → GetEVkey 换 ekey
     → 推导 QMC2 key → 流式解密 → 输出原始音频（ogg/flac/m4a/mp3）

仅供个人已购内容的本地格式转换使用。
"""
import base64
import ctypes
import json
import os
import re
import struct
import sys
import time
import urllib.request
from ctypes import wintypes as wt

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qmc2 import derive_key, map_decrypt, RC4, detect_fmt  # noqa: E402

# ────────────────────────── musicex footer ──────────────────────────
FOOTER_MIN = 192
MAGIC = b'musicex\x00'


def parse_musicex_footer(path):
    size = os.path.getsize(path)
    with open(path, 'rb') as f:
        f.seek(size - 16)
        trailer = f.read(16)
        if trailer[8:16] != MAGIC:
            raise ValueError('不是 musicex 格式（尾部缺少 musicex 标识）')
        footer_len = struct.unpack('<I', trailer[0:4])[0]
        version = struct.unpack('<I', trailer[4:8])[0]
        if footer_len < FOOTER_MIN or footer_len > size:
            raise ValueError(f'footer 长度异常: {footer_len}')
        f.seek(size - footer_len)
        footer = f.read(footer_len)

    def u16str(off, n):
        raw = footer[off:off + n]
        return raw.decode('utf-16-le', 'ignore').split('\x00')[0].strip()

    return {
        'path': path,
        'file_size': size,
        'footer_len': footer_len,
        'version': version,
        'song_id': struct.unpack('<I', footer[0:4])[0],
        'mid': u16str(0x0c, 60),
        'filename': u16str(0x48, 68),
        'audio_len': size - footer_len,
    }


# ────────────────────────── 进程内存取登录态 ──────────────────────────
k32 = ctypes.WinDLL('kernel32', use_last_error=True)


class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD), ("__a1", wt.DWORD),
        ("RegionSize", ctypes.c_size_t), ("State", wt.DWORD),
        ("Protect", wt.DWORD), ("Type", wt.DWORD), ("__a2", wt.DWORD),
    ]


k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
k32.ReadProcessMemory.restype = wt.BOOL
k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.CloseHandle.argtypes = [wt.HANDLE]

MEM_COMMIT, PAGE_NOACCESS, PAGE_GUARD, MEM_PRIVATE = 0x1000, 0x01, 0x100, 0x20000


def find_qqmusic_pid():
    out = os.popen('tasklist /FI "IMAGENAME eq QQMusic.exe" /FO CSV /NH').read()
    for line in out.splitlines():
        m = re.match(r'"QQMusic\.exe","(\d+)"', line.strip())
        if m:
            return int(m.group(1))
    return None


def read_private_memory(pid):
    h = k32.OpenProcess(0x0410, False, pid)   # QUERY_INFORMATION | VM_READ
    if not h:
        raise RuntimeError(f'无法打开 QQMusic.exe (pid={pid})，错误码 {ctypes.get_last_error()}')
    chunks, addr, limit = [], 0, 0x7FFFFFFFFFFF
    mbi = MBI()
    while addr < limit:
        if k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
            break
        base, size = (mbi.BaseAddress or 0), mbi.RegionSize
        if (mbi.State == MEM_COMMIT and mbi.Type == MEM_PRIVATE
                and not (mbi.Protect & PAGE_NOACCESS) and not (mbi.Protect & PAGE_GUARD)
                and 0 < size <= 256 * 1024 * 1024):
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t(0)
            if k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size, ctypes.byref(got)):
                chunks.append(buf.raw[:got.value])
        if size == 0:
            break
        addr = base + size
    k32.CloseHandle(h)
    return b''.join(chunks)


def get_credentials(pid=None):
    """从运行中的 QQ 音乐客户端内存里取 uin / authst / loginType。"""
    pid = pid or find_qqmusic_pid()
    if not pid:
        raise RuntimeError('QQ 音乐客户端未运行，请先登录并保持运行')
    blob = read_private_memory(pid)
    auth = re.findall(rb'"authst"\s*:\s*"([A-Za-z0-9_\-+/=]{40,})"', blob)
    if not auth:
        raise RuntimeError('未能从客户端内存中读取登录态（可能未登录）')
    # 出现次数最多且最长的那个通常是当前有效登录态
    authst = max(set(auth), key=lambda x: (auth.count(x), len(x))).decode()
    uins = re.findall(rb'qqmusic_uin=(\d{5,12})', blob)
    uin = max(set(uins), key=lambda x: uins.count(x)).decode() if uins else None
    if not uin:
        m = re.findall(rb'"uin"\s*:\s*(\d{6,12})', blob)
        uin = max(set(m), key=lambda x: m.count(x)).decode() if m else None
    if not uin:
        raise RuntimeError('未能读取到 QQ 号 (uin)')
    return {'uin': int(uin), 'authst': authst, 'loginType': 3}


# ────────────────────────── ekey ──────────────────────────
API_URL = 'https://u.y.qq.com/cgi-bin/musicu.fcg'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) QQMusic/22'


def fetch_ekey(mid, filename, cred, platform='27'):
    payload = {
        'comm': {'authst': cred['authst'], 'ct': '19', 'cv': '2281',
                 'uin': str(cred['uin']), 'tmeLoginType': cred.get('loginType', 3)},
        'req_1': {
            'module': 'music.vkey.GetEVkey',
            'method': 'CgiGetEVkey',
            'param': {'filename': [filename], 'guid': '10000', 'songmid': [mid],
                      'songtype': [1], 'uin': str(cred['uin']), 'loginflag': 1,
                      'platform': platform, 'ctx': 1},
        },
    }
    req = urllib.request.Request(API_URL, data=json.dumps(payload).encode(),
                                 headers={'Content-Type': 'application/json', 'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=25) as r:
        body = json.loads(r.read())
    info = (body.get('req_1', {}).get('data', {}) or {}).get('midurlinfo') or []
    if info and info[0].get('ekey'):
        return info[0]['ekey']
    data = body.get('req_1', {}).get('data', {}) or {}
    raise RuntimeError(f"接口未返回 ekey: retcode={data.get('retcode')} msg={data.get('msg')!r}")


def get_ekey(meta, cred=None, override=None):
    if override:
        return override
    cache_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ekey_cache.json')
    cache = {}
    if os.path.exists(cache_path):
        try:
            cache = json.load(open(cache_path, encoding='utf-8'))
        except Exception:
            cache = {}
    key_id = f"{meta['mid']}|{meta['filename']}"
    hit = cache.get(key_id)
    if hit and hit.get('exp', 0) > time.time() + 60:
        return hit['ekey']
    cred = cred or get_credentials()
    last = None
    for plat in ('27', '20'):
        try:
            ek = fetch_ekey(meta['mid'], meta['filename'], cred, plat)
            cache[key_id] = {'ekey': ek, 'exp': time.time() + 20 * 3600}
            json.dump(cache, open(cache_path, 'w', encoding='utf-8'))
            return ek
        except Exception as e:
            last = e
    raise last


# ────────────────────────── 解密 ──────────────────────────
CHUNK = 256 * 1024
EXT = {'ogg': '.ogg', 'flac': '.flac', 'm4a': '.m4a', 'mp3': '.mp3'}


def decrypt_file(path, out_dir=None, ekey=None, cred=None, verbose=True):
    meta = parse_musicex_footer(path)
    if verbose:
        print(f"[解析] {os.path.basename(path)}")
        print(f"       song_id={meta['song_id']} mid={meta['mid']} file={meta['filename']}")
        print(f"       音频区 {meta['audio_len'] / 1e6:.2f} MB / 总 {meta['file_size'] / 1e6:.2f} MB")

    ek = get_ekey(meta, cred, ekey)
    rk = derive_key(ek)
    if verbose:
        print(f"[密钥] ekey {len(ek)} 字符 → QMC2 key {len(rk)} 字节，算法={'RC4分段' if len(rk) > 300 else 'Map-XOR'}")

    out_dir = out_dir or os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]

    rc4 = RC4(rk) if len(rk) > 300 else None
    offset = 0
    ext = None
    tmp = None
    fo = None
    t0 = time.time()
    try:
        with open(path, 'rb') as fh:
            total = meta['audio_len']
            while offset < total:
                n = min(CHUNK, total - offset)
                fh.seek(offset)
                buf = bytearray(fh.read(n))
                if rc4:
                    rc4.decrypt_into(buf, offset)
                else:
                    map_decrypt(buf, rk, offset)
                if ext is None:
                    fmt = detect_fmt(bytes(buf[:16]))
                    if fmt == 'bin':
                        raise RuntimeError('解密后无法识别音频头：ekey 与该文件不匹配？')
                    ext = EXT[fmt]
                    tmp = os.path.join(out_dir, stem + ext + '.part')
                    fo = open(tmp, 'wb')
                    if verbose:
                        print(f"[输出] 识别为 {fmt.upper()} → {stem}{ext}")
                fo.write(buf)
                offset += n
                if verbose:
                    pct = offset / total * 100
                    sys.stdout.write(f"\r[解密] {pct:5.1f}%  {offset/1e6:6.2f}/{total/1e6:.2f} MB")
                    sys.stdout.flush()
    finally:
        if fo:
            fo.close()
    if verbose:
        print(f"\n[完成] {time.time()-t0:.1f}s")

    final = os.path.join(out_dir, stem + ext)
    i = 1
    while os.path.exists(final):
        final = os.path.join(out_dir, f"{stem} ({i}){ext}")
        i += 1
    os.replace(tmp, final)
    return {'path': final, 'format': ext.lstrip('.'), 'bytes': os.path.getsize(final), 'meta': meta}


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('-')]
    opts = {a.split('=', 1)[0]: a.split('=', 1)[1] for a in sys.argv[1:] if '=' in a and a.startswith('-')}
    if not args:
        print('用法: python qqdec.py <文件或目录> [-o=输出目录] [--ekey=...]')
        return 1
    targets = []
    for a in args:
        if os.path.isdir(a):
            targets += [os.path.join(a, f) for f in sorted(os.listdir(a))
                        if f.lower().endswith(('.mgg', '.mflac', '.mmp4'))]
        else:
            targets.append(a)
    cred = None
    ok = fail = 0
    for t in targets:
        try:
            r = decrypt_file(t, opts.get('-o'), opts.get('--ekey'), cred)
            ok += 1
            print(f"  → {r['path']}\n")
        except Exception as e:
            fail += 1
            print(f"  ✗ {os.path.basename(t)}: {e}\n")
    print(f"成功 {ok}，失败 {fail}")
    return 0 if fail == 0 else 2


if __name__ == '__main__':
    sys.exit(main())
