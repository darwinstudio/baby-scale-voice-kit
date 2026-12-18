# AGENTS.md

本文件写给在此仓库工作的 AI 助手。先读完本文件再动手；面向人的使用说明见 `README.md`，两者冲突时以本文件为准并同步修正 README。

## 项目是什么

婴儿身高体重秤（串口屏 + 3W 喇叭）的离线语音播报素材与工具链。一段连续录音被拆成 20 条中文语音提示词，按音频 ID `1.wav`–`20.wav` 交付，嵌入式端按 ID 拼接播放（如 `4 → 5 → 身高数字 → 19 → 停顿 → 6 → 体重数字 → 20`）。附两个可复用 Python 脚本：切分 `split_audio.py`、响度增强 `enhance_audio.py`。

## 文件角色与真源

| 路径 | 角色 | 规则 |
|---|---|---|
| `tmp7xfsh0ta.wav` | 唯一源录音（24 kHz / 单声道 / 16-bit PCM / 25.600 s） | 只读，不覆盖、不重编码、不重命名 |
| `split_plan.json` | 当前 20 条核心切点 | 改切点只改这里，然后重跑 `--plan` |
| `split_all/` | 中文词条名 + `manifest.*` + `playlist.txt`，命名真源 | 由 `split_audio.py` 生成，不手工编辑 WAV |
| `audio_id/` | 固件交付版 `1.wav`–`20.wav` + `mapping.*` | 由 `split_all/` 复制重命名；不要手工改音频 |
| `audio_id_loud/` | 3W 喇叭增强版 `1.wav`–`20.wav` + `mapping.*` | 由 `enhance_audio.py` 生成；与 `audio_id/` 编号一一对应 |
| `split_all/试听核对.html`、`audio_id_loud/增强对比.html` | 自包含试听/QA 页（内嵌 base64 音频） | 生成物，随素材更新；生成器未入库 |
| `README.md` | 面向人：结构、ID 表、用法、处理链 | 映射或流程变化时同步更新 |

## 必须遵守的约束

1. **音频格式固定**：`24000 Hz / 单声道 / 16-bit PCM / WAV`。禁止重采样、改位深、改声道数；增强只做幅度/频谱处理，输出采样点数与输入一致。
2. **ID 语义固定**：`1`–`20` 与 `audio_id/mapping.csv` 绑定，固件依赖。只允许在旧 ID 尾部追加新 ID，不得重排或改号；改映射必须同步 `README.md` 的 ID 表。
3. **切分无损**：`split_audio.py` 输出的每段 PCM 必须与源文件对应采样区间逐字节相同，且无重叠。禁止用 ffmpeg 重编码或加淡入淡出替代。
4. **音色统一**：所有片段必须出自同一源录音。换录音时整体重切并替换全部派生目录，不混用不同录音的片段。
5. **不提交本地状态**：`.workbuddy/`、`__pycache__/`、`*.pyc`、临时脚本、截图不入库。
6. **Git LFS**：`*.wav` 和 `*.html` 走 LFS。提交前用 `git lfs status` 确认无待推送对象；不要移除 `.gitattributes` 或用普通 add 绕过 LFS。
7. **不要删除**源录音、`audio_id/` 原版或 `manifest.json`；用户要对比 A/B 或回退时会用到。
8. **不要声称听过音频**。验收靠数据（字节比对、峰值、LUFS、时长）加试听页，而非主观描述。

## 常用任务

依赖：Python 3 + `numpy`、`scipy`、`pyloudnorm`。

### 换新录音重切（自动停顿检测）

```bash
python split_audio.py 新录音.wav split_all \
  --labels "请先选择婴儿的性别,请选择婴儿的月龄,开始测量，请让婴儿平躺于秤盘，头部贴紧挡板,测量完成,婴儿的身高,婴儿的体重,零,一,二,三,四,五,六,七,八,九,十,点,厘米,千克" \
  --sweep
```

- 默认 `threshold=-65 dBFS`、`frame=1 ms`、`min_gap=15 ms`、`min_speech=60 ms`、`pre=40 ms`、`post=50 ms`。
- `--sweep` 会打印各阈值片段数与对齐情况；稳定区间通常需覆盖至少 5 档。片段数不符时脚本以非零退出并列出候选区间，不会错名输出。
- **长句含句内停顿或浅呼吸时自动检测会多切**（当前第 3 条即如此，自动得到 24 块而非 20 块）。此时必须按能量包络手工确定核心区间写入 `split_plan.json`，再用 `--plan` 切片。不要为了凑数盲目调低 `min_gap` 把句内停顿合并掉。

### 重新生成编号版 / 增强版

```bash
# 原版编号目录：按 split_all/manifest.json 顺序复制为 1.wav..20.wav
# 增强版（默认 input=audio_id output=audio_id_loud）
python enhance_audio.py --input audio_id --output audio_id_loud
```

增强链：高通 140 Hz → EQ（320 Hz −1.5 dB、3 kHz +2.0 dB、6.5 kHz +1.0 dB）→ 压缩（−20 dBFS、3:1、软拐点 6 dB、8 ms RMS、100 ms 释放）→ 逐段有效语音 RMS 统一 −12.5 dBFS → 4× 过采样真峰值限幅 −1.0 dBTP（6 ms 预读）。当前结果：平均语音 +6.2 dB，最大真峰值 −1.05 dBTP，0 削波，平均峰值因数 12.0 → 10.7 dB。

调参优先级：先调 `--target-speech-rms`（破音/失真就降到 −13.5）；刺耳就降 `--presence-db`、`--shelf-db`；发闷再动 `--cut-db`。每次调参必须重新核对真峰值 ≤ −1.0 dBTP 与 0 削波。

### 改完后的独立验收（不要只信脚本自己的打印）

```python
import wave, json
from pathlib import Path
out = Path("audio_id_loud")                      # 或 audio_id / split_all
raw = Path("tmp7xfsh0ta.wav").read_bytes()       # 仅 split_all 可做字节比对
# 逐项断言：文件数为 20；WAV 头为 (1, 2, 24000, 'NONE')；nframes 与 manifest 一致；
# 无重叠；可选：PCM 等于源文件对应切片 raw[a*2:b*2]；增强版真峰值 <= -1.0 dBTP
```

- `split_all`：字节级相等 + 总时长 + 最小剩余间隔（当前 110 ms）。
- `audio_id` / `audio_id_loud`：`mapping.json` 中 `frames`、`duration_s`、峰值字段与文件一致；`audio_id_loud` 每段长度与原版完全相同。
- 试听页：所有 `<audio>` 加载完成（`readyState === 4`、`duration > 0`），逐段与连续播放可用。改版后用无头 Chrome 截图检查版式（长文件名、表格换行、移动端宽度）。

### 更新 README

涉及以下任一变化时同步 `README.md`：ID 映射、词条列表、文件/目录增删、处理链或默认参数、拼接顺序、Python 依赖。

## 已知坑与历史决策

- **第 3 条不拆**：`开始测量，请让婴儿平躺于秤盘，头部贴紧挡板` 是用户明确要求保持整段的一条，句内两处逗号停顿保留。`9.6–10.2 s` 有浅呼吸/底噪，手动切点已避开。
- **源文件名带 `tmp` 前缀**：是用户上传时的原始文件名，不代表临时文件，保留原名（清单中记录为 `source_audio`）。
- **中文文件名**：仅 `split_all/` 使用；`audio_id` / `audio_id_loud` 全数字名，兼容固件文件系统。第 3 条文件名含全角逗号，若目标文件系统不支持长名/全角字符，用 `audio_id/3.wav`。
- **LFS 去重**：63 个受控文件实际 43 个对象（`audio_id/` 与原版切片字节相同）。修改任何一个 WAV 都会产生新对象。
- **试听页生成器未入库**：两份 HTML 是自包含单文件（内嵌 base64），重生成需重写构建脚本或改为引用外部 WAV；不要提交一次性构建脚本到根目录。
- **数字播报规则**：`零`–`十` 为 `7`–`17`，`点` 为 `18`；小数不足两位补 `零`（`56.3` → `五 十 六 点 三 零`）。
- **音频参数变化需实听验证**：数据指标（TP、LUFS、削波）通过后，仍应让用户用 `增强对比.html` 听 `3.wav`、`11.wav`（齿音多）、`16.wav`（提升最大）。

## 提交规范

- 提交信息说明改了什么音频/脚本及关键指标，例如 `Re-split with new recording; 20 clips, min gap 110 ms`。
- 推送目标：`origin main`（`https://github.com/darwinstudio/baby-scale-voice-kit`）。提交包含 LFS 对象，`git push` 会自动上传。
- 大改素材前先确认用户意图；覆盖已交付的 `audio_id/` 或删除目录需明确同意。
