# QQ 音乐 → MP3 工具箱

把 QQ 音乐下载的加密歌曲（`.mgg` / `.mflac` / `.mmp4`）和普通 `.ogg` / `.flac`，统一整理成
**标准 MP3**（320kbps CBR、44.1kHz、带完整 ID3 标签），并可直接拷进 U 盘 / MP3 播放器。

附带指纹去重、断点续传、逐字节校验。

> 仅用于个人已购买 / 已开通会员内容的本地格式转换，方便在自己拥有的设备上播放。
> 请勿分发转换后的文件。

---

## 一、为什么需要它

QQ 音乐新版下载的 VIP 歌曲使用 **musicex** 封装（文件尾部署名 `musicex`）。
和老版 QMC 不同，**解密密钥不存在于文件里**，所以 unlock-music 那类"拖进去就解"的工具会直接失败。

本工具走的是客户端自己的链路：

```
运行中的 QQMusic.exe 内存 → 取登录态(uin + authst)
        ↓ 调 music.vkey.GetEVkey
      ekey（约 22 小时有效）
        ↓ 双层 TC-TEA 剥壳 + EncV1 密钥推导
   512 字节密钥 → 分段 RC4 变体解密 → 原始 OGG/FLAC
```

解密结果可以逐页校验 Ogg CRC，确保是**逐字节正确**，而不是"看起来能播"。

---

## 二、环境要求

| 项目 | 要求 |
|---|---|
| 系统 | Windows 10 / 11（64 位） |
| Python | 3.8 及以上，**无需 pip install**（全部标准库） |
| QQ 音乐客户端 | 已安装、**保持登录状态并正在运行**（ekey 只能从它的登录态换） |
| ffmpeg | 已内置在 `bin/`（静态构建，含 libmp3lame / libvorbis / chromaprint），**由 Git LFS 托管** |

> `bin\*.exe` 单文件 160 MB+，走 Git LFS。克隆前先 `git lfs install`；
> 如果 `bin/` 里是几行 `version https://git-lfs.github.com/spec/v1` 文本，执行 `git lfs pull` 补齐。
> 如果哪天系统里装了 ffmpeg 并加入 PATH，`bin/` 目录可以整个删掉，工具会自己找到。


---

## 三、快速开始

最常见的一条龙（默认源目录是 `C:\Users\Administrator\Music`，输出到 `Music\mp3`）：

```bash
# 1) 一次性整理整个音乐库：解密 → 去重 → 转码 → 写标签
python music2mp3.py

# 2) 拷到播放器（D: 换成你的盘符）
python copy2player.py D: --src "C:/Users/Administrator/Music/mp3"
```

跑完输出目录里就是 MP3，文件名默认**只保留歌名**（因为大部分播放器只显示文件名）。

---

## 四、目录结构

```
qqmusic-to-mp3/
├── bin/
│   ├── ffmpeg.exe          # 编码 / 解码 / 指纹 / 封面提取
│   └── ffprobe.exe         # 读标签、时长、码率
├── music2mp3.py            # ★ 主流程：扫描 → 解密 → 去重 → 转码
├── ogg2mp3.py              # 转码核心（也可单独当 ogg→mp3 工具用）
├── fix_id3v1.py            # 把 ID3v1 改写成 GBK（中文播放器必须）
├── qqdec.py                # musicex 解密：取 ekey + 流式解密
├── qmc2.py                 # QMC2 算法：TEA / 密钥推导 / Map-XOR / RC4
├── copy2player.py          # 拷到播放器，绕缓存逐字节校验
└── README.md
```

依赖关系很简单：

```
music2mp3.py ──> ogg2mp3.py ──> fix_id3v1.py
      └────────> qqdec.py ───> qmc2.py
copy2player.py（独立）
```

---

## 五、主流程 music2mp3.py

```bash
python music2mp3.py [源目录] [-o 输出目录] [选项]
```

| 选项 | 作用 |
|---|---|
| `-o, --out` | 输出目录，默认 `源目录/mp3` |
| `-j, --jobs` | 并行度，默认 8（解密走多进程，转码走线程池） |
| `--dry-run` | 只扫描 + 去重，不转码，先看计划 |
| `--force` | 输出已存在也重新转 |
| `--recheck` | 忽略索引缓存，全部重算指纹 |
| `--keep-artist` | 文件名保留「歌手 - 」前缀（默认只留歌名） |
| `--keep-suffix` | 保留 `_H` / `_SQ` 等音质后缀（默认去掉） |
| `--keep-intermediate` | 保留解密出的中间文件（默认转完删掉） |

它是**增量**的：处理过的文件记在 `<输出目录>/_index.json`（含指纹），下次再跑只处理新增的，
已完成的 0.1 秒跳过。所以下载新歌后直接再跑一次就行。

行为细节：

- **跳过正在下载的文件**：修改时间在 20 秒内的文件会被忽略，避免拿到半截文件
- **去重**：同一首歌的不同格式 / 不同码率只留一份（见下节）
- **命名**：`歌手 - 歌名_H.mgg` → `歌名.mp3`，`_` 等占位符自动还原成 `&`、`feat.`
- **标签**：ID3v2.3（UTF-16，带封面）+ ID3v1（GBK）
- **不重编码**：源文件本来就是 MP3 的，直接复制，不做二次有损

### 去重是怎么判定的

不是比文件名，而是比**音频指纹**（Chromaprint）。

实测校准：整帧比较不行（同曲换码率只剩 0.6~0.8），必须按**比特级汉明相似度**比，
并把整段指纹打包成大整数一次 `xor + bit_count()`，再对 ±12 帧做移位对齐。

| 对比 | 相似度 |
|---|---|
| 同一个文件 | 1.000 |
| 同曲 320k ogg ↔ 128k ogg | 0.984 |
| 同曲 ogg ↔ 192k mp3 | 0.993 |
| 完全不同的歌 | 0.54 |

阈值取 **0.90**，落在明显的空档里。撞上时保留码率最高的那个。

---

## 六、转码器 ogg2mp3.py（可单独用）

```bash
python ogg2mp3.py song.ogg                        # 单个
python ogg2mp3.py "D:/music" -o "D:/out"          # 目录
python ogg2mp3.py ./music -r -j 4 --bitrate 192   # 递归 + 4 路并行
python ogg2mp3.py ./music --vbr --vbr-quality 2   # VBR ≈190k
python ogg2mp3.py ./music --dry-run               # 只看计划
```

| 选项 | 默认 | 说明 |
|---|---|---|
| `-o, --out` | 同源目录 | 输出目录 |
| `-b, --bitrate` | 320 | CBR 码率（kbps） |
| `--vbr` / `--vbr-quality` | 关 / 2 | 改用 VBR |
| `--sample-rate` / `--mono` | 跟随源 | 重采样 / 混单声道 |
| `--ext` | ogg,oga,flac,opus | 识别哪些扩展名 |
| `-r, --recursive` | 关 | 递归子目录 |
| `-j, --jobs` | 1 | 并行数 |
| `--no-cover` | 关 | 不提取内嵌封面 |
| `--guess-tags` | 关 | 缺标签时用文件名补（**只补空缺，绝不覆盖已有准确信息**） |
| `--force` | 关 | 已存在也重转 |

工程上做了几件容易被忽略的事：

- **原子写入**：先写 `.part`，成功后 rename，失败清理，绝不留下半成品
- **转完复核**：用 ffprobe 读回时长，与源相差超过 1% 就丢弃并报错
- **同名不覆盖**：`x.ogg` 和 `x.flac` 都产出 `x.mp3` 时，拆成 `x_ogg.mp3`，且重复运行不叠加 `(1)(2)`
- **元数据**：不用 `-map_metadata`（会把 ogg 解复用器的内部字段 `end` / `endgran` / `endserial`
  当标签写进 ID3），改成 ffprobe 读出干净标签后逐条写入
- **封面**：Ogg 的封面藏在 `METADATA_BLOCK_PICTURE` 注释里，ffmpeg 不会自动转成 ID3 APIC，
  需要自己 base64 解开 FLAC PICTURE 结构、当第二路输入挂上去；失败自动回退为不带封面

---

## 七、ID3v1 为什么必须写 GBK

`fix_id3v1.py` 解决一个很隐蔽的问题：

ffmpeg 的 `-write_id3v1 1` 会把 **UTF-8 字节**直接写进 ID3v1 字段，但 ID3v1 规范里
这些字段是 Latin-1。中文播放器按 GBK 解码，结果是乱码，或者干脆整条标签校验失败
→ **退回显示文件名**。

参照物是 QQ 音乐自己下载的文件：它的 ID3v1 里就是 GBK 字节（`黑色森林` 存成 `\xba\xda\xc9\xab...`）。

```bash
python fix_id3v1.py "D:/" --check      # 只看现状
python fix_id3v1.py "D:/" --apply      # 原地改写
```

只动文件**最后 128 字节**，音频数据一个字节不碰（可用 MD5 验证），所以对 U 盘上的文件
修复非常快。转换流水线里已自动调用这一步。

---

## 八、拷到播放器 copy2player.py

```bash
python copy2player.py D: --src "C:/Users/Administrator/Music/mp3"
python copy2player.py D: --verify          # 从设备真实读回，逐字节比对
python copy2player.py D: --src ... --dry-run
```

- 全部**平铺到根目录**（兼容性最好，部分老播放器只扫根目录）
- 每文件边写边算 MD5，记录到 `_copied.json`，**断点续传**
- 结束后刷新写入缓存（`Write-VolumeCache`），可安全拔出
- `--verify` 用 `FILE_FLAG_NO_BUFFERING` 绕过 Windows 页缓存直接从闪存读回
  （普通读取会命中缓存，看着 900MB/s，其实根本没碰设备）

改过文件名的场景也不用担心重传：它按盘上是否存在同名文件判断。

---

## 九、常见问题

**Q：提示找不到 ffmpeg？**
把 `ffmpeg.exe` / `ffprobe.exe` 放进本目录的 `bin/` 即可。工具按 `bin/` → `.tools/bin/`
→ 系统 PATH 的顺序查找。

**Q：解密时报 ekey 获取失败？**
1. QQ 音乐客户端是否在运行且已登录（新登录的账号需要客户端先刷新一次）；
2. 是否在另一台设备登录挤掉了当前登录态；
3. ekey 约 22 小时过期，重跑会自动重新获取。

**Q：播放器只显示文件名，不显示歌名？**
说明该播放器固件**根本不读 ID3 标签**（实测 BR23 主控的机器四种标签写法全部忽略）。
本工具默认已经把文件名精简成「歌名.mp3」，正好适配这类设备。`.mp3` 后缀是固件写法，去不掉。

**Q：转出来的歌没有封面？**
Ogg 源本身可能没有内嵌封面。有封面时会写入 ID3 APIC（仅 ID3v2）。

**Q：U 盘拷贝特别慢？**
USB 2.0 全速（12Mbps）设备的典型速度就是 0.8 MB/s 左右，1GB 约 20 分钟，属正常。

---

## 十、已知限制

- **仅 Windows**：取进程内存、无缓冲读取都用了 Win32 API
- **依赖客户端登录态**：不能离线解密别人发来的文件
- **mmp4 / m4a 源**：转出的是 MP3（本身已有损，会二次编码；能拿到 OGG/FLAC 时不会）
- 播放器兼容性取决于设备，本工具只保证文件本身符合标准

---

*这份工具是在实际整理一个 116 首的库（64 首加密 mgg + 51 首 ogg + 1 首 mp3）时写出来的，
全部流程跑通并逐首校验过。*
