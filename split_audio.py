#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按语音停顿拆分词表 WAV，保持原始 PCM 采样率、声道数与位深不变。

示例:
    python split_audio.py tmpruasxi2b.wav split_words
    python split_audio.py tmp7xfsh0ta.wav split_all --plan split_plan.json
    python split_audio.py tmpruasxi2b.wav split_words --threshold-db -62 --pre-ms 40 --post-ms 50

检测流程:
    1. 按 frame_ms 分帧计算 RMS（dBFS）。
    2. 高于 threshold_db 的帧记为有声帧；短于 min_gap_ms 的无声间隙合并。
    3. 滤除短于 min_speech_ms 的孤立噪声。
    4. 每个核心区间前扩 pre_ms、后扩 post_ms，按原始字节切片写出 WAV。

手工计划模式（--plan）:
    当词条内含较长停顿或句间存在浅底噪时，用 JSON 指定各条 core_start_s / core_end_s，
    跳过自动检测，仍沿用 pre_ms / post_ms 扩展与全部格式、字节级校验。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

DEFAULT_LABELS = [
    "零", "一", "二", "三", "四", "五", "六", "七",
    "八", "九", "十", "点", "厘米", "千克",
]
EPS = 1e-12


@dataclass
class WavInfo:
    channels: int
    sampwidth: int
    sample_rate: int
    nframes: int
    comptype: str
    compname: str
    raw: bytes


@dataclass
class Region:
    start_frame: int
    end_frame: int  # exclusive


def read_wav(path: Path) -> WavInfo:
    with wave.open(str(path), "rb") as w:
        info = WavInfo(
            channels=w.getnchannels(),
            sampwidth=w.getsampwidth(),
            sample_rate=w.getframerate(),
            nframes=w.getnframes(),
            comptype=w.getcomptype(),
            compname=w.getcompname(),
            raw=w.readframes(w.getnframes()),
        )
    if info.comptype != "NONE":
        raise ValueError(f"仅支持未压缩 PCM WAV，当前压缩类型: {info.comptype}")
    if info.sampwidth not in (1, 2, 3, 4):
        raise ValueError(f"不支持的采样位深: {info.sampwidth * 8} bit")
    expected = info.nframes * info.channels * info.sampwidth
    if len(info.raw) != expected:
        raise ValueError("WAV 数据长度与帧数不一致，文件可能已损坏")
    return info


def decode_pcm(raw: bytes, info: WavInfo) -> np.ndarray:
    """返回形状为 (nframes, channels)、范围约 [-1, 1] 的浮点数组。"""
    width = info.sampwidth
    if width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0) / 128.0
    elif width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    elif width == 3:
        a = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        v = a[:, 0] | (a[:, 1] << 8) | (a[:, 2] << 16)
        v = np.where(v & 0x800000, v - 0x1000000, v)
        data = v.astype(np.float64) / 8388608.0
    else:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
    return data.reshape(-1, info.channels)


def find_regions(active: np.ndarray, min_gap_frames: int, min_speech_frames: int) -> list[Region]:
    """从有声布尔序列提取区间；短于 min_gap_frames 的间隙被合并。"""
    regions: list[Region] = []
    n = len(active)
    i = 0
    while i < n:
        if not active[i]:
            i += 1
            continue
        start = i
        end = i
        while end + 1 < n:
            if active[end + 1]:
                end += 1
                continue
            gap_end = end + 1
            while gap_end < n and not active[gap_end]:
                gap_end += 1
            gap_len = gap_end - end - 1
            if gap_end < n and gap_len < min_gap_frames:
                end = gap_end  # 合并短间隙
            else:
                break
        if end - start + 1 >= min_speech_frames:
            regions.append(Region(start, end + 1))
        i = end + 1
    return regions


def detect_regions(
    db: np.ndarray,
    threshold_db: float,
    min_gap_ms: float,
    min_speech_ms: float,
    frame_ms: float,
) -> list[Region]:
    min_gap_frames = max(1, int(math.ceil(min_gap_ms / frame_ms)))
    min_speech_frames = max(1, int(math.ceil(min_speech_ms / frame_ms)))
    return find_regions(db > threshold_db, min_gap_frames, min_speech_frames)


def threshold_sweep(
    db: np.ndarray,
    reference: list[Region],
    min_gap_ms: float,
    min_speech_ms: float,
    frame_ms: float,
    align_tol_ms: float = 60.0,
) -> list[tuple[int, int, bool]]:
    """扫描阈值；仅当片段数与参考一致且每条边界偏移不超过容差时记为对齐。"""
    tol_frames = max(1, int(round(align_tol_ms / frame_ms)))
    result: list[tuple[int, int, bool]] = []
    for threshold in range(-35, -91, -1):
        regions = detect_regions(db, threshold, min_gap_ms, min_speech_ms, frame_ms)
        aligned = len(regions) == len(reference) and all(
            abs(a.start_frame - b.start_frame) <= tol_frames
            and abs(a.end_frame - b.end_frame) <= tol_frames
            for a, b in zip(regions, reference)
        )
        result.append((threshold, len(regions), aligned))
    return result


def db_rms(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(samples))))
    return 20.0 * math.log10(max(rms, EPS))


def db_peak(samples: np.ndarray) -> float:
    if samples.size == 0:
        return -120.0
    peak = float(np.max(np.abs(samples)))
    return 20.0 * math.log10(max(peak, EPS))


def write_pcm_wav(path: Path, info: WavInfo, raw_slice: bytes) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(info.channels)
        out.setsampwidth(info.sampwidth)
        out.setframerate(info.sample_rate)
        out.setcomptype("NONE", "not compressed")
        out.writeframes(raw_slice)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="按语音停顿拆分词表 WAV，并在独立目录输出带词条名的片段。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("input", type=Path, help="输入 PCM WAV 文件")
    parser.add_argument("output", type=Path, help="输出目录")
    parser.add_argument("--threshold-db", type=float, default=-65.0, help="静音阈值（dBFS），高于该值视为有声")
    parser.add_argument("--frame-ms", type=float, default=1.0, help="能量检测帧长（毫秒）")
    parser.add_argument("--min-gap-ms", type=float, default=15.0, help="短于该值的无声间隙视为词内停顿并合并")
    parser.add_argument("--min-speech-ms", type=float, default=60.0, help="短于该值的孤立有声段视为噪声并丢弃")
    parser.add_argument("--pre-ms", type=float, default=40.0, help="在核心语音起点前保留的余量（毫秒）")
    parser.add_argument("--post-ms", type=float, default=50.0, help="在核心语音终点后保留的余量（毫秒）")
    parser.add_argument("--expected-count", type=int, default=None, help="期望片段数；缺省等于词条数")
    parser.add_argument("--labels", default=",".join(DEFAULT_LABELS), help="逗号分隔的词条列表，顺序与音频一致")
    parser.add_argument("--sweep", action="store_true", help="打印阈值扫描结果，便于判断切分稳定性")
    parser.add_argument("--plan", type=Path, default=None, help="手工核心区间 JSON；提供后跳过自动停顿检测")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    plan_segments = None
    plan_path = args.plan
    if plan_path is not None:
        if not plan_path.is_file():
            print(f"错误: 找不到手工计划文件 {plan_path}", file=sys.stderr)
            return 1
        try:
            plan_data = json.loads(plan_path.read_text(encoding="utf-8"))
            plan_segments = plan_data["core_segments"]
            labels = [str(p["label"]).strip() for p in plan_segments]
            for p in plan_segments:
                float(p["core_start_s"])
                float(p["core_end_s"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            print(f"错误: 手工计划格式无效: {exc}", file=sys.stderr)
            return 1
        if not plan_segments:
            print("错误: 手工计划中没有 core_segments。", file=sys.stderr)
            return 1
        if len(labels) != len(set(labels)):
            print("错误: 手工计划中存在重复词条名称。", file=sys.stderr)
            return 1
        expected_count = args.expected_count if args.expected_count is not None else len(labels)
        if len(labels) != expected_count:
            print(f"错误: 手工计划词条数 {len(labels)} 与 --expected-count {expected_count} 不一致。", file=sys.stderr)
            return 1
    else:
        labels = [s.strip() for s in args.labels.split(",") if s.strip()]
        if len(labels) != len(set(labels)):
            print("错误: 词条列表存在重复名称，无法作为唯一文件名。", file=sys.stderr)
            return 1
        expected_count = args.expected_count if args.expected_count is not None else len(labels)
        if len(labels) != expected_count:
            print(f"错误: 词条数 {len(labels)} 与 --expected-count {expected_count} 不一致。", file=sys.stderr)
            return 1
    if not (0 < args.frame_ms <= 50):
        print("错误: --frame-ms 需在 (0, 50] 毫秒内。", file=sys.stderr)
        return 1

    input_path: Path = args.input
    output_dir: Path = args.output
    if not input_path.is_file():
        print(f"错误: 找不到输入文件 {input_path}", file=sys.stderr)
        return 1

    info = read_wav(input_path)
    data = decode_pcm(info.raw, info)
    sr = info.sample_rate
    frame_samples = max(1, int(round(sr * args.frame_ms / 1000.0)))
    frame_ms = frame_samples * 1000.0 / sr
    usable_frames = info.nframes // frame_samples
    if usable_frames == 0:
        print("错误: 音频过短，无法分帧。", file=sys.stderr)
        return 1

    usable = data[: usable_frames * frame_samples].reshape(usable_frames, frame_samples, info.channels)
    rms = np.sqrt(np.mean(np.square(usable), axis=(1, 2)))
    db = 20.0 * np.log10(rms + EPS)

    if plan_segments is not None:
        # 手工核心区间模式：适用于词条内含较长停顿、或句间存在浅底噪/呼吸声的录音
        if args.sweep:
            print("手工核心区间模式（--plan）：不执行阈值扫描。")
        core_pairs: list[tuple[int, int]] = []
        for idx, item in enumerate(plan_segments, 1):
            core_start = int(round(float(item["core_start_s"]) * sr))
            core_end = int(round(float(item["core_end_s"]) * sr))
            if not (0 <= core_start < core_end <= info.nframes):
                print(
                    f"错误: 手工计划第 {idx} 段范围无效: {item['core_start_s']}s - {item['core_end_s']}s。",
                    file=sys.stderr,
                )
                return 1
            core_pairs.append((core_start, core_end))
    else:
        regions = detect_regions(db, args.threshold_db, args.min_gap_ms, args.min_speech_ms, frame_ms)

        if args.sweep:
            sweep = threshold_sweep(db, regions, args.min_gap_ms, args.min_speech_ms, frame_ms)
            ok = [t for t, _, aligned in sweep if aligned]
            print("阈值扫描（阈值 dBFS -> 片段数；* 表示与当前切分逐段对齐，边界偏移 <= 60 ms）:")
            print("  " + " ".join(f"{t}:{c}{'*' if aligned else ''}" for t, c, aligned in sweep))
            if ok:
                print(f"  稳定区间: {min(ok)} ~ {max(ok)} dBFS（共 {len(ok)} 个阈值保持 {len(regions)} 段且边界对齐）")
            else:
                print("  当前参数下未找到稳定阈值区间。")
        if len(regions) != expected_count:
            print(
                f"错误: 检测到 {len(regions)} 个片段，期望 {expected_count} 个。\n"
                f"当前参数: threshold={args.threshold_db} dBFS, frame={frame_ms:.3f} ms, "
                f"min_gap={args.min_gap_ms} ms, min_speech={args.min_speech_ms} ms。\n"
                "请用 --sweep 查看各阈值片段数，并调整 --threshold-db / --min-gap-ms / --min-speech-ms；"
                "若词条内含较长停顿，可改用 --plan 指定手工核心区间。",
                file=sys.stderr,
            )
            for idx, r in enumerate(regions, 1):
                s = r.start_frame * frame_samples / sr
                e = r.end_frame * frame_samples / sr
                print(f"  候选 {idx:02d}: {s:.3f}s - {e:.3f}s ({e - s:.3f}s)", file=sys.stderr)
            return 2
        core_pairs = [
            (min(info.nframes, r.start_frame * frame_samples), min(info.nframes, r.end_frame * frame_samples))
            for r in regions
        ]

    pre_samples = int(round(args.pre_ms * sr / 1000.0))
    post_samples = int(round(args.post_ms * sr / 1000.0))
    block_align = info.channels * info.sampwidth

    segments: list[dict] = []
    for idx, (label, (core_start, core_end)) in enumerate(zip(labels, core_pairs), 1):
        start = max(0, core_start - pre_samples)
        end = min(info.nframes, core_end + post_samples)
        if end <= start:
            print(f"错误: 片段 {label} 的起止范围为空。", file=sys.stderr)
            return 1
        clip = data[start:end]
        segments.append(
            {
                "index": idx,
                "label": label,
                "filename": f"{label}.wav",
                "start_sample": start,
                "end_sample": end,
                "frames": end - start,
                "start_s": start / sr,
                "end_s": end / sr,
                "duration_s": (end - start) / sr,
                "core_start_s": core_start / sr,
                "core_end_s": core_end / sr,
                "peak_dbfs": db_peak(clip),
                "rms_dbfs": db_rms(clip),
            }
        )

    for prev, cur in zip(segments, segments[1:]):
        if prev["end_sample"] > cur["start_sample"]:
            print(
                f"错误: 片段 {prev['label']} 与 {cur['label']} 发生重叠，请减小 --pre-ms 或 --post-ms。",
                file=sys.stderr,
            )
            return 1

    output_dir.mkdir(parents=True, exist_ok=True)
    for seg in segments:
        start, end = seg["start_sample"], seg["end_sample"]
        raw_slice = info.raw[start * block_align : end * block_align]
        out_path = output_dir / seg["filename"]
        write_pcm_wav(out_path, info, raw_slice)
        # 回读校验：格式参数与 PCM 字节必须与源文件切片完全一致
        check = read_wav(out_path)
        if (
            check.channels != info.channels
            or check.sampwidth != info.sampwidth
            or check.sample_rate != info.sample_rate
            or check.raw != raw_slice
        ):
            print(f"错误: 写出校验失败 {out_path}", file=sys.stderr)
            return 1

    manifest = {
        "source": {
            "file": input_path.name,
            "format": "WAV / PCM",
            "sample_rate_hz": info.sample_rate,
            "channels": info.channels,
            "bits_per_sample": info.sampwidth * 8,
            "total_frames": info.nframes,
            "duration_s": round(info.nframes / info.sample_rate, 6),
            "peak_dbfs": round(db_peak(data), 2),
            "rms_dbfs": round(db_rms(data), 2),
        },
        "parameters": {
            "mode": "manual_plan" if plan_segments is not None else "auto_threshold",
            "plan_file": plan_path.name if plan_segments is not None else None,
            "frame_ms": round(frame_ms, 6),
            "threshold_db": args.threshold_db,
            "min_gap_ms": args.min_gap_ms,
            "min_speech_ms": args.min_speech_ms,
            "pre_ms": args.pre_ms,
            "post_ms": args.post_ms,
        },
        "segments": [
            {
                "index": seg["index"],
                "label": seg["label"],
                "filename": seg["filename"],
                "start_s": round(seg["start_s"], 6),
                "end_s": round(seg["end_s"], 6),
                "duration_s": round(seg["duration_s"], 6),
                "start_sample": seg["start_sample"],
                "end_sample": seg["end_sample"],
                "frames": seg["frames"],
                "core_start_s": round(seg["core_start_s"], 6),
                "core_end_s": round(seg["core_end_s"], 6),
                "peak_dbfs": round(seg["peak_dbfs"], 2),
                "rms_dbfs": round(seg["rms_dbfs"], 2),
            }
            for seg in segments
        ],
        "verification": {
            "expected_count": expected_count,
            "detected_count": len(segments),
            "all_labels_in_order": [s["label"] for s in segments] == labels,
            "no_overlap": True,
            "format_unchanged": True,
            "clip_bytes_exact_source_slices": True,
            "total_clip_duration_s": round(sum(s["duration_s"] for s in segments), 6),
        },
    }

    with (output_dir / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    # 按顺序每行一个文件名，便于嵌入式端或脚本直接按名称拼接播放
    (output_dir / "playlist.txt").write_text(
        "\n".join(seg["filename"] for seg in segments) + "\n",
        encoding="utf-8",
    )

    with (output_dir / "manifest.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "序号", "词条", "文件名",
            "起始时间(s)", "结束时间(s)", "时长(s)",
            "起始采样点(含)", "结束采样点(不含)",
            "核心起点(s)", "核心终点(s)",
            "峰值(dBFS)", "RMS(dBFS)",
        ])
        for seg in segments:
            writer.writerow([
                seg["index"], seg["label"], seg["filename"],
                f"{seg['start_s']:.3f}", f"{seg['end_s']:.3f}", f"{seg['duration_s']:.3f}",
                seg["start_sample"], seg["end_sample"],
                f"{seg['core_start_s']:.3f}", f"{seg['core_end_s']:.3f}",
                f"{seg['peak_dbfs']:.2f}", f"{seg['rms_dbfs']:.2f}",
            ])

    print(f"输入: {input_path} | {info.sample_rate} Hz, {info.channels} 声道, {info.sampwidth * 8} bit PCM, {info.nframes / info.sample_rate:.3f} s")
    if plan_segments is not None:
        print(f"核心区间: 手工计划 {plan_path.name}（{len(segments)} 段，前扩 {args.pre_ms} ms，后扩 {args.post_ms} ms）")
    else:
        print(f"检测: {len(segments)} 段（阈值 {args.threshold_db} dBFS，前扩 {args.pre_ms} ms，后扩 {args.post_ms} ms）")
    print("序号  词条    起始(s)    结束(s)    时长(s)   起止采样点(含/不含)   峰值(dBFS)")
    for seg in segments:
        print(
            f"{seg['index']:>2}   {seg['label']:<4}  {seg['start_s']:>8.3f}  {seg['end_s']:>8.3f}  "
            f"{seg['duration_s']:>6.3f}   {seg['start_sample']:>7d}/{seg['end_sample']:<7d}      {seg['peak_dbfs']:>6.2f}"
        )
    print(f"输出目录: {output_dir.resolve()}")
    print(f"校验: {len(segments)}/{expected_count} 词条顺序正确；无重叠；格式参数与 PCM 字节均与源文件对应切片一致。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
