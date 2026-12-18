# baby-scale-voice-kit

婴儿身高体重秤（串口屏 + 3W 喇叭）离线语音播报素材工具包。

把一段连续录制的语音提示词，按停顿拆分成独立词条，统一编号、响度增强并打包，供嵌入式端按名称/ID 拼接播放。

当前素材内容（同一录音、同一音色）：

```text
请先选择婴儿的性别 / 请选择婴儿的月龄 / 开始测量，请让婴儿平躺于秤盘，头部贴紧挡板
测量完成 / 婴儿的身高 / 婴儿的体重 / 零 一 二 三 四 五 六 七 八 九 十 / 点 / 厘米 / 千克
```

## 目录结构

| 路径 | 说明 |
|---|---|
| `tmp7xfsh0ta.wav` | 源录音（24 kHz / 单声道 / 16-bit PCM / WAV，25.600 s，20 条词条） |
| `split_all/` | 按词条中文名命名的 20 个 WAV + `manifest.csv/json`、`playlist.txt` |
| `split_all/试听核对.html` | 自包含试听核对页：整段波形、逐段试听、连续播放、WAV 下载、拼接顺序 |
| `audio_id/` | 按音频 ID 命名的 `1.wav`～`20.wav`（原版亮度）+ `mapping.csv/json` |
| `audio_id_loud/` | 按音频 ID 命名的增强版 `1.wav`～`20.wav` + `mapping.csv/json` |
| `audio_id_loud/增强对比.html` | 原版/增强版并排 A/B 试听与逐段指标 |
| `split_plan.json` | 20 条核心切点（手工复核），供 `split_audio.py --plan` 复用 |
| `split_audio.py` | 通用切分脚本：停顿检测或按计划切片，可复用任意词表 |
| `enhance_audio.py` | 通用响度增强脚本：高通 + EQ + 压缩 + 真峰值限幅 + 逐段响度统一 |

## 音频规格（全部片段一致）

- `24000 Hz / 单声道 / 16-bit PCM / WAV`，与源文件一致，未重采样
- 每段采样点与起止时间见 `manifest.json`，切片与源文件对应字节逐一相同
- 每段在核心语音前保留 `40 ms`、后保留 `50 ms`，无截断、无重叠
- 增强版保持相同采样点数与格式，仅做幅度/频谱处理

## 音频 ID 映射

| ID | 内容 | ID | 内容 |
|---:|---|---:|---|
| 1 | 请先选择婴儿的性别 | 11 | 四 |
| 2 | 请选择婴儿的月龄 | 12 | 五 |
| 3 | 开始测量，请让婴儿平躺于秤盘，头部贴紧挡板 | 13 | 六 |
| 4 | 测量完成 | 14 | 七 |
| 5 | 婴儿的身高 | 15 | 八 |
| 6 | 婴儿的体重 | 16 | 九 |
| 7 | 零 | 17 | 十 |
| 8 | 一 | 18 | 点 |
| 9 | 二 | 19 | 厘米 |
| 10 | 三 | 20 | 千克 |

## 拼接播放

```text
引导阶段：
1.wav →〔性别选择〕→ 2.wav →〔月龄选择〕→ 3.wav

播报阶段：
4.wav → 5.wav → 身高数值片段 → 19.wav →〔停顿〕
→ 6.wav → 体重数值片段 → 20.wav
```

数值按位拼接：`零～十` 为 `7.wav`～`17.wav`，`点` 为 `18.wav`；小数不足两位补 `零`，如 `56.3` → `五 十 六 点 三 零`。

两个目录（`audio_id/` 与 `audio_id_loud/`）编号完全一致，切换只需换目录。

## 处理链（enhance_audio.py）

```text
二阶高通 140 Hz
→ EQ：320 Hz −1.5 dB，3 kHz +2.0 dB，6.5 kHz +1.0 dB
→ 压缩：−20 dBFS，3:1，软拐点 6 dB，8 ms RMS 检测，100 ms 释放
→ 逐段有效语音 RMS 统一到 −12.5 dBFS
→ 4 倍过采样真峰值限幅，上限 −1.0 dBTP，6 ms 预读
```

增强效果：平均语音提升约 `+6.2 dB`（逐段 `+2.1 ～ +11.1 dB`），输出真峰值 ≤ `−1.0 dBTP`，0 处削波，平均峰值因数 `12.0 → 10.7 dB`。

## 用法

依赖：Python 3 + `numpy`、`scipy`（`enhance_audio.py` 另需 `pyloudnorm`）。

### 1. 切分新录音

```bash
# 自动检测停顿并切分（按给定词条顺序命名）
python split_audio.py 新录音.wav split_all \
  --labels "请先选择婴儿的性别,请选择婴儿的月龄,开始测量，请让婴儿平躺于秤盘，头部贴紧挡板,测量完成,婴儿的身高,婴儿的体重,零,一,二,三,四,五,六,七,八,九,十,点,厘米,千克" \
  --sweep

# 长句含句内停顿时，改用手工切点计划
python split_audio.py tmp7xfsh0ta.wav split_all --plan split_plan.json
```

可调参数：`--threshold-db`（默认 −65）、`--frame-ms`、`--min-gap-ms`、`--min-speech-ms`、`--pre-ms`、`--post-ms`、`--expected-count`。`--sweep` 打印各阈值下的片段数及稳定区间；片段数不符时脚本退出并列出候选区间，不会错名输出。

### 2. 生成 ID 命名目录

```bash
python enhance_audio.py --input audio_id --output audio_id_loud
```

增强版脚本会同时写出 `mapping.csv`、`mapping.json` 与校验信息；原版 `audio_id/` 由 `split_all/` 复制重命名，映射见 `audio_id/mapping.csv`。

### 3. 响度/音色微调

```bash
python enhance_audio.py --target-speech-rms -12.5 --true-peak -1.0 \
  --hpf 140 --cut-db 1.5 --presence-db 2.0 --shelf-db 1.0 --ratio 3.0
```

如 3W 喇叭开最大音量破音，先把播放音量回调 1–2 档，或下调 `--target-speech-rms` 至 `-13.5` 重新生成。

## Git LFS

`*.wav` 与自包含 HTML（内嵌 base64 音频）由 Git LFS 管理，克隆后需拉取实际文件：

```bash
git lfs install
git clone https://github.com/darwinstudio/baby-scale-voice-kit.git
```

仅克隆指向文件、未取回实体时执行 `git lfs pull`。
