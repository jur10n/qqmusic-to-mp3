# bin/ —— ffmpeg 与 ffprobe

这两个可执行文件由 **Git LFS** 托管（见仓库根目录 `.gitattributes`）：

```
bin/*.exe filter=lfs diff=lfs merge=lfs -text
```

- `ffmpeg.exe`  ≈ 162 MB（静态构建，含 libmp3lame / libvorbis / chromaprint）
- `ffprobe.exe` ≈ 162 MB

普通 git 单文件上限 100 MB，所以必须走 LFS。**克隆前先装 git-lfs**：

```bash
# Windows: https://git-lfs.com 或 winget install GitHub.GitLFS
git lfs install
git clone https://github.com/jur10n/qqmusic-to-mp3-toolkit.git
```

## 克隆后如果 bin/ 里是几行文本

说明 LFS 对象没拉下来（克隆时没装 git-lfs，或网络中断）。文件内容长得像：

```
version https://git-lfs.github.com/spec/v1
oid sha256:3d65ab9c...
size 170067968
```

补齐：

```bash
git lfs install
git lfs pull
```

## 不想用 LFS 的替代方案

只要 `ffmpeg` / `ffprobe` 在系统 PATH 里，`bin/` 目录可以整个删掉，脚本会自己找到：

- gyan.dev（full 版）：<https://www.gyan.dev/ffmpeg/builds/>
- BtbN（win64-gpl）：<https://github.com/BtbN/FFmpeg-Builds/releases>

## 自检

```bash
bin\ffmpeg.exe -version
bin\ffmpeg.exe -hide_banner -encoders | findstr mp3
bin\ffprobe.exe -version
```

第二条能列到 `libmp3lame` 就说明编码器可用；`--guess-tags`、指纹去重还分别需要
`libvorbis`（读 ogg 标签）与 `chromaprint`（指纹），full 构建默认都带。
