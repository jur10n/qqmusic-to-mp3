# bin/ —— ffmpeg 与 ffprobe

仓库里**不包含**这两个可执行文件：带 libmp3lame / libvorbis / chromaprint 的静态构建
单个就有 160 MB 以上，超过 GitHub 的单文件 100 MB 硬上限。

需要时按下面任一种方式补齐，放到本目录即可（文件名必须是 `ffmpeg.exe` / `ffprobe.exe`）：

## 方式一：复用自己的静态构建

把原来 `bin/` 里的 `ffmpeg.exe`、`ffprobe.exe` 直接拷回本目录。

## 方式二：下载预编译静态包（Windows 64 位）

推荐带 `libmp3lame`、`libvorbis`、`chromaprint` 的 full/full-shared 构建：

- gyan.dev（full 版）：<https://www.gyan.dev/ffmpeg/builds/>
- BtbN（win64-gpl）：<https://github.com/BtbN/FFmpeg-Builds/releases>

解压后在 `bin/` 子目录里找到 `ffmpeg.exe`、`ffprobe.exe`，拷进本项目 `bin/`。

## 方式三：放进 PATH

只要 `ffmpeg` / `ffprobe` 在系统 PATH 里，`bin/` 目录可以整个删掉，脚本会自己找到。

## 自检

```bash
bin\ffmpeg.exe -version
bin\ffmpeg.exe -hide_banner -encoders | findstr mp3
bin\ffprobe.exe -version
```

第二条能列到 `libmp3lame` 就说明编码器可用；`--guess-tags`、指纹去重还分别需要
`libvorbis`（读 ogg 标签）与 `chromaprint`（指纹），full 构建默认都带。
