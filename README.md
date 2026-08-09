# Project2One

## 高吞吐彩色视频模式

对于不会裁剪、旋转或缩放画面的数字视频链路，可以使用彩色色块模式。它不再执行二维码检测，也不使用 Base45；每帧采用固定网格直接携带二进制 FEC symbol。每种颜色在帧首出现三次用于校准，帧内 CRC32 负责把误码帧转成丢帧，外层 GF(2) FEC 和最终 SHA-256 负责恢复及完整性验证。

默认彩色模式是 1080p、30 FPS、8 像素色块、8 色（每格 3 bit）和 30% 冗余：

```bash
p2o encode project.p2o project-color.mp4 --mode color --video-bitrate 25M
p2o decode project-color.mp4 recovered.p2o
```

解码默认使用 `--mode auto`，会自动区分 QR 和彩色网格。也可以显式指定 `p2o decode ... --mode color`。

高吞吐 4K 配置：

```bash
p2o encode project.p2o project-color-4k.mp4 \
  --mode color --size 3840x2160 --fps 30 \
  --cell-size 8 --color-bits 3 --redundancy 0.3 \
  --video-bitrate 80M
```

在本项目的 H.264 High/yuv420p 往返测试中，以上配置用 9.87 秒视频传输了 10,887,664 字节，296/296 个彩色帧通过 CRC，恢复文件 SHA-256 一致；有效载荷通量约 1.10 MB/s。按稳定态估算，1 GiB 对应约 16.2 分钟视频。实际结果取决于编码器、硬件、视频平台和是否发生二次转码。

同一测试机上验证过的 4K60 高带宽配置为：

```bash
p2o encode project.p2o project-color-4k60.mp4 \
  --mode color --size 3840x2160 --fps 60 \
  --cell-size 8 --color-bits 3 --redundancy 0.3 \
  --video-bitrate 160M
```

该配置用 4.93 秒视频传输相同的 10,887,664 字节，296/296 帧通过，恢复 SHA-256 一致，有效载荷通量约 2.21 MB/s；1 GiB 稳定态约 8.1 分钟。输出是 H.264 High Level 5.2、yuv420p，实测文件码率约 164 Mbps。编码和解码的墙钟时间仍取决于 CPU/GPU，且播放设备必须支持 4K60 H.264。

不建议在有损 H.264 下把色块直接缩到 6 像素：本机 4K60/160 Mbps 压力测试虽然生成了 2.73 MB/s 的逻辑载荷，但仅 6/239 帧通过 CRC。若要使用更小色块，应改用 FFV1 等无损格式，或显著提高编码质量后重新做端到端验证。

可以同时施加信息速率和视频码率约束：

```bash
p2o encode project.p2o project-limited.mp4 \
  --mode color --size 3840x2160 --fps 30 \
  --target-throughput 500K --video-bitrate 60M
```

- `--target-throughput`：期望的源数据字节/秒，程序据此选择 symbol 大小；超过当前网格容量时会拒绝并报告上限。
- `--video-bitrate`：FFmpeg H.264 峰值码率，例如 `25M`、`80M`。码率过低会增加颜色误判，应在目标链路上做完整往返测试。
- `--color-bits 2`：四色，每格 2 bit，容量较低但更抗有损压缩。
- `--color-bits 3`：八色，每格 3 bit，容量提高 50%，适合高质量数字视频。
- `--cell-size`：色块边长。减小边长会近似按面积提高容量，同时显著提高所需视频码率和对缩放的敏感度。
- `--redundancy`：外层修复比例。稳定数字视频建议从 `0.3` 开始，经过不确定转码链路时应提高。

彩色模式当前假定接收视频保持原始分辨率、完整画面和方向，适合文件传递、无缩放录屏或受控数字视频管线。摄像头拍屏、透视畸变、自动对焦、平台缩放或裁剪场景仍应使用 QR 模式；这些场景若要达到彩色模式的通量，需要后续增加定位标记、单应性校正和时钟同步。

Project2One 将一个项目目录打包成可验证的单文件快照，并把该文件编码成可经摄像头、录屏或视频文件传输的动态二维码。接收端能够从乱序、重复和部分丢失的二维码帧中恢复原始文件，再安全还原目录。

当前版本是可运行的 MVP，重点是端到端正确性和清晰的分层边界：

```text
目录 -> .p2o 快照 -> 纠删编码 -> QR 视频
目录 <- 安全还原 <- SHA-256 验证 <- 视频识别
```

## 已实现

- 确定性的 `.p2o` 单文件容器；
- JSON Manifest 和按 SHA-256 寻址的内容块；
- 相同内容块自动去重；
- `source`、`exact` 两种打包模式和额外排除规则；
- 全量对象、文件、Manifest 校验；
- 防目录穿越、大小写/Unicode 冲突和危险符号链接；
- 临时目录构建完成后原子发布，不覆盖已有目标；
- 每个 QR 都携带完整会话和源块参数，不依赖第一帧；
- Base45/QR 字母数字模式，避免 Base64 在 QR 中的明显容量浪费；
- 系统帧加 GF(2) 随机线性修复帧，可处理丢帧、乱序和重复；
- 大文件分成至多 64 个 symbol 的独立源块，限制解码内存；
- AVI/MKV 的 FFV1 无损视频和 FFmpeg/libx264 MP4；
- 解码断点文件，已完成的源块无需重新扫描；
- Windows、Linux、macOS 可用的 Python CLI。

## 环境

- Python 3.10 或更高版本；
- `numpy`；
- `opencv-python`；
- FFmpeg：建议安装。生成 MP4 时优先使用 libx264；没有 FFmpeg 时会回退到 OpenCV `mp4v`，可靠性通常较差。

安装：

```bash
python -m venv .venv
python -m pip install -e .
p2o --help
```

不安装也可以在仓库根目录运行：

```bash
python -m project2one --help
```

## 完整流程

### 1. 打包项目

```bash
p2o pack ./my-project my-project.p2o
```

默认 `source` 模式会跳过 `.git`、`node_modules`、`.venv`、`target` 和常见缓存目录。需要逐项保存整个工作目录时使用：

```bash
p2o pack ./my-project my-project.p2o --profile exact
```

可以追加排除模式：

```bash
p2o pack ./my-project my-project.p2o \
  --exclude "*.log" \
  --exclude "assets/raw/**"
```

### 2. 检查和验证

`inspect` 只读取清单；`verify` 会解压并校验每一个内容对象和文件：

```bash
p2o inspect my-project.p2o
p2o verify my-project.p2o
```

### 3. 生成二维码视频

```bash
p2o encode my-project.p2o my-project.mp4
```

默认参数比较保守：QR Version 15、每个 symbol 192 字节、Q 级 QR 纠错、8 FPS、150% 外层修复帧。默认 MP4 在可用时使用 FFmpeg/libx264 的高质量兼容模式：CRF 4、H.264 High Profile、Level 4.0、`yuv420p`、`avc1` 和全关键帧。这组默认值经过多组随机二进制 payload 的实际 MP4 往返验证，也可由 Windows 自带播放器解码。

如果视频不会经过有损转码且优先考虑逐像素无损，使用 FFV1 格式。FFV1 通常需要 VLC、FFmpeg 等播放器，不保证 Windows 自带播放器支持：

```bash
p2o encode my-project.p2o my-project.avi --codec FFV1
```

高分辨率摄像头和稳定环境可尝试提高密度：

```bash
p2o encode my-project.p2o my-project.mp4 \
  --size 1920x1080 \
  --qr-version 20 \
  --symbol-size 512 \
  --fps 12 \
  --redundancy 0.6
```

高版本 QR 对解码器和视频质量非常敏感。应通过实际目标设备及目标视频平台完成往返测试，不能只确认视频可以播放。

一帧也可以放置多个二维码：

```bash
p2o encode my-project.p2o my-project.mkv \
  --size 1920x1080 --grid 2x1 --codec FFV1
```

### 4. 从视频恢复文件

```bash
p2o decode my-project.mp4 recovered.p2o
p2o verify recovered.p2o
```

若视频没有提供足够的独立帧，程序会保留：

```text
recovered.p2o.part
recovered.p2o.state.json
```

再次对同一输出路径运行 `decode`，可以从另一段录像继续补齐。已完成源块不会重新处理。完整 SHA-256 通过后，`.part` 才会原子改名为最终文件。

### 5. 还原项目

```bash
p2o restore recovered.p2o ./restored-project
```

目标目录必须不存在。程序会先验证完整 bundle，在目标目录同级创建临时目录，完成全部文件和哈希校验后再原子发布。

`decode` 和 `restore` 默认拒绝产生超过 16 GiB 的输出，可对可信的大型传输显式提高限制：

```bash
p2o decode project.mp4 recovered.p2o --max-output-size 64G
p2o restore recovered.p2o ./restored --max-output-size 64G
```

## 打包格式

`.p2o` 是一个 ZIP64 容器：

```text
manifest.json
objects/sha256/ab/cdef...
objects/sha256/12/3456...
```

Manifest 记录相对路径、类型、权限、时间、文件 SHA-256 以及内容块引用。内容默认按 1 MiB 固定块切分并单独 Deflate，因此重复文件和重复块只存储一次。ZIP 成员使用固定时间戳，未变化的项目会生成相同的 bundle 字节。

当前跨平台策略有意严格：拒绝绝对路径、`..`、Windows 保留名、结尾空格/句点、大小写冲突、Unicode NFC 冲突，以及逃出恢复根目录的符号链接。

## 传输协议

每个 QR 都包含：协议版本、bundle SHA-256、总长度、源块编号、symbol 大小、GF(2) 系数向量、symbol 编号、CRC32 和 payload。详细字段见 [docs/protocol.md](docs/protocol.md)。

当前外层编码是小源块上的随机线性码，而不是完整 RFC 6330 RaptorQ。它已经支持有限视频、乱序、丢帧和恢复进度，且实现没有原生依赖。协议层独立封装，后续可以增加 `encoding_id=RaptorQ`，不需要修改 `.p2o`、QR 渲染或视频读取层。

## 安全边界

- Project2One 保证意外损坏检测，不默认提供身份认证或保密性；
- 光学传输不等于加密，任何能看到屏幕的摄像头都可能读取内容；
- 对敏感项目，应在 `encode` 前使用成熟工具加密 `.p2o`，例如 `age`，恢复后先解密再执行 `verify`/`restore`；
- SHA-256 能发现内容变化，但不能证明发送者身份；需要真实性时应对 bundle 或其哈希做外部签名；
- 不要在未审查的目录中执行刚恢复的代码；
- `exact` 模式可能包含 Git 凭据、配置、密钥、缓存和构建产物，使用前应先检查清单。

## 测试

快速测试：

```bash
python -m unittest discover -v
```

包含真实 QR/视频编码和解码的集成测试：

```bash
# PowerShell
$env:P2O_RUN_VIDEO_TESTS = "1"
python -m unittest tests.test_video -v
```

发布前建议额外测试目标平台的重编码、降分辨率、裁剪、丢帧、重复帧和视频截断。

## 当前限制

- 尚未内置 RaptorQ、加密或数字签名；
- 未保留 ACL、扩展属性、稀疏文件和硬链接语义；硬链接内容仍会通过内容块去重；
- Windows 创建符号链接可能需要开发者模式或管理员权限；
- OpenCV 对高版本、高密度 QR 的识别能力有限；默认参数因此偏保守；
- 这是低带宽光学通道，不适合直接传输未清理的 GB 级依赖和构建缓存。
