#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""针对 3W 小喇叭的语音增强：高通 + 轻 EQ + 压缩 + 逐段响度统一 + 真峰值限幅。

输入:  audio_id/1.wav ... 20.wav（24 kHz / 单声道 / 16-bit PCM）
输出:  audio_id_loud/1.wav ... 20.wav + mapping.csv / mapping.json

处理链:
    1. 二阶 Butterworth 高通 140 Hz，去掉小喇叭放不出的低频与喷麦能量。
    2. 320 Hz 轻微衰减 1.5 dB；3 kHz 提升 2.0 dB；6.5 kHz 高架提升 1.0 dB。
    3. 压缩：阈值 -20 dBFS，3:1，软拐点 6 dB，8 ms RMS 检测，100 ms 释放。
    4. 逐段把有效语音 RMS 统一到 -12.5 dBFS（20 ms 帧、10 ms 步进，取峰值 25 dB 内的帧）。
    5. 4 倍过采样检测 + 6 ms 预读的真峰值限幅，天花板 -1.0 dBTP。
    6. 写回 16-bit PCM；保持采样率、声道、位深、长度不变。

依赖: numpy、scipy
用法: python enhance_audio.py
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import sys
import wave
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from scipy.ndimage import minimum_filter1d
from scipy.signal import butter, lfilter, resample_poly, sosfilt

SR_EXPECTED = 24000
OVER = 4
EPS = 1e-12


# --------------------------------------------------------------------------
# 基础读写与测量
# --------------------------------------------------------------------------
def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getcomptype()) != (1, 2, SR_EXPECTED, "NONE"):
            raise ValueError(f"仅支持 24 kHz / 单声道 / 16-bit PCM WAV: {path}")
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0


def write_wav(path: Path, samples: np.ndarray) -> None:
    pcm = np.clip(np.round(samples * 32768.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(SR_EXPECTED)
        out.setcomptype("NONE", "not compressed")
        out.writeframes(pcm.tobytes())


def db(value: float) -> float:
    return 20.0 * math.log10(max(float(value), EPS))


def peak_dbfs(x: np.ndarray) -> float:
    return db(float(np.max(np.abs(x))))


def rms_dbfs(x: np.ndarray) -> float:
    return db(float(np.sqrt(np.mean(np.square(x)))))


def active_rms_dbfs(x: np.ndarray, window_ms: float = 20.0, hop_ms: float = 10.0, rel_floor_db: float = 25.0) -> float:
    """有效语音段 RMS：按 20 ms 帧测能量，取不低于最响帧 25 dB 的帧，排除停顿与底噪。"""
    win = max(1, int(round(SR_EXPECTED * window_ms / 1000.0)))
    hop = max(1, int(round(SR_EXPECTED * hop_ms / 1000.0)))
    if len(x) < win:
        return rms_dbfs(x)
    frames = sliding_window_view(x, win)[::hop]
    power = np.mean(frames * frames, axis=1)
    frame_db = 10.0 * np.log10(power + EPS)
    active = power[frame_db > float(np.max(frame_db)) - rel_floor_db]
    return 10.0 * math.log10(float(np.mean(active)) + EPS)


def true_peak_dbtp(x: np.ndarray) -> float:
    """4 倍过采样估算真峰值（dBTP）。"""
    up = resample_poly(x, OVER, 1).astype(np.float64)
    return db(float(np.max(np.abs(up))))


def crest_db(x: np.ndarray) -> float:
    return peak_dbfs(x) - rms_dbfs(x)


# --------------------------------------------------------------------------
# EQ 与动态处理
# --------------------------------------------------------------------------
def biquad_peaking(fs: int, f0: float, q: float, gain_db: float):
    a_gain = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    alpha = math.sin(w0) / (2.0 * q)
    b = np.array([1.0 + alpha * a_gain, -2.0 * math.cos(w0), 1.0 - alpha * a_gain])
    a = np.array([1.0 + alpha / a_gain, -2.0 * math.cos(w0), 1.0 - alpha / a_gain])
    return b / a[0], a / a[0]


def biquad_highshelf(fs: int, f0: float, gain_db: float, slope: float = 0.7):
    a_gain = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * f0 / fs
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / 2.0 * math.sqrt((a_gain + 1.0 / a_gain) * (1.0 / slope - 1.0) + 2.0)
    sq = 2.0 * math.sqrt(a_gain) * alpha
    b0 = a_gain * ((a_gain + 1.0) + (a_gain - 1.0) * cw + sq)
    b1 = -2.0 * a_gain * ((a_gain - 1.0) + (a_gain + 1.0) * cw)
    b2 = a_gain * ((a_gain + 1.0) + (a_gain - 1.0) * cw - sq)
    a0 = (a_gain + 1.0) - (a_gain - 1.0) * cw + sq
    a1 = 2.0 * ((a_gain - 1.0) - (a_gain + 1.0) * cw)
    a2 = (a_gain + 1.0) - (a_gain - 1.0) * cw - sq
    return np.array([b0, b1, b2]) / a0, np.array([a0, a1, a2]) / a0


def build_eq(cfg: dict):
    hp = butter(2, cfg["hpf_hz"] / (SR_EXPECTED / 2.0), btype="high", output="sos")
    cut_b, cut_a = biquad_peaking(SR_EXPECTED, 320.0, 1.0, -cfg["cut_db"])
    pres_b, pres_a = biquad_peaking(SR_EXPECTED, 3000.0, 0.9, cfg["presence_db"])
    shelf_b, shelf_a = biquad_highshelf(SR_EXPECTED, 6500.0, cfg["shelf_db"])

    def apply(x: np.ndarray) -> np.ndarray:
        y = sosfilt(hp, x)
        y = lfilter(cut_b, cut_a, y)
        y = lfilter(pres_b, pres_a, y)
        y = lfilter(shelf_b, shelf_a, y)
        return y

    return apply


def compress(x: np.ndarray, cfg: dict):
    win = max(1, int(round(cfg["detector_ms"] * SR_EXPECTED / 1000.0)))
    power = np.convolve(x * x, np.ones(win) / win, mode="same")
    inst_db = 10.0 * np.log10(power + EPS)
    env = np.empty_like(inst_db)
    env[0] = inst_db[0]
    rel = math.exp(-1.0 / (SR_EXPECTED * cfg["release_ms"] / 1000.0))
    for n in range(1, len(inst_db)):
        if inst_db[n] >= env[n - 1]:
            env[n] = inst_db[n]
        else:
            env[n] = inst_db[n] + rel * (env[n - 1] - inst_db[n])
    over = env - cfg["threshold_db"]
    slope = 1.0 - 1.0 / cfg["ratio"]
    half = cfg["knee_db"] / 2.0
    gr = np.zeros_like(over)
    mid = np.abs(over) < half
    high = over >= half
    gr[mid] = -slope * np.square(over[mid] + half) / (2.0 * cfg["knee_db"])
    gr[high] = -slope * over[high]
    return x * np.power(10.0, gr / 20.0), gr


def true_peak_limiter(x: np.ndarray, ceiling_db: float, lookahead_ms: float):
    """4 倍过采样真峰值限幅：前向最小值 + 因果滑动平均，输出增益在 1x 应用。"""
    ceiling = 10.0 ** (ceiling_db / 20.0)
    up = resample_poly(x, OVER, 1).astype(np.float64)
    n_up = len(up)
    g_req = np.minimum(1.0, ceiling / np.maximum(np.abs(up), EPS))
    look_up = OVER * max(2, int(round(lookahead_ms * SR_EXPECTED / 1000.0)))
    # 前向窗口 [n, n+look_up-1] 的最小值
    h = minimum_filter1d(g_req, size=look_up, mode="constant", cval=1.0, origin=-(look_up // 2))
    # 长度 look_up 的因果滑动平均
    h_pad = np.concatenate([np.ones(look_up - 1), h])
    cs = np.concatenate([[0.0], np.cumsum(h_pad)])
    g_up = (cs[look_up:look_up + n_up] - cs[:n_up]) / look_up
    n = len(x)
    g_up = g_up[: OVER * n]
    if len(g_up) < OVER * n:
        g_up = np.pad(g_up, (0, OVER * n - len(g_up)), constant_values=1.0)
    # 每 4 个过采样点取最小增益，再应用到原始采样点
    g = g_up.reshape(n, OVER).min(axis=1)
    return x * g, g


def enhance_clip(x: np.ndarray, cfg: dict, eq):
    y_eq = eq(x)
    y_comp, gr_comp = compress(y_eq, cfg)
    comp_active = active_rms_dbfs(y_comp)

    pre_gain = cfg["target_speech_rms"] - comp_active
    ceiling = cfg["true_peak_db"]
    limited = None
    g_lim = None
    for _outer in range(6):
        g = pre_gain
        for _inner in range(5):
            xg = y_comp * 10.0 ** (g / 20.0)
            limited, g_lim = true_peak_limiter(xg, ceiling, cfg["lookahead_ms"])
            diff = cfg["target_speech_rms"] - active_rms_dbfs(limited)
            if abs(diff) < 0.01:
                break
            g += diff * 0.9
        q = np.clip(np.round(limited * 32768.0), -32768, 32767).astype("<i2").astype(np.float64) / 32768.0
        tp = true_peak_dbtp(q)
        if tp <= cfg["true_peak_db"] - 0.005:
            break
        ceiling -= (tp - cfg["true_peak_db"]) + 0.05

    max_gr = max(0.0, -20.0 * math.log10(float(np.min(g_lim))))
    mean_comp_gr = float(-np.mean(gr_comp[gr_comp < -0.01])) if np.any(gr_comp < -0.01) else 0.0
    info = {
        "pre_gain_db": float(g),
        "limiter_ceiling_db": float(ceiling),
        "limiter_max_gr_db": float(max_gr),
        "compressor_mean_gr_db": float(mean_comp_gr),
    }
    return q, info


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def parse_args():
    p = argparse.ArgumentParser(description="生成 3W 小喇叭语音增强版（保持 24 kHz / 单声道 / 16-bit PCM）")
    p.add_argument("--input", type=Path, default=Path("audio_id"), help="输入目录，包含 1.wav ... 20.wav")
    p.add_argument("--output", type=Path, default=Path("audio_id_loud"), help="输出目录")
    p.add_argument("--ids", default="1-20", help="处理 ID 范围，如 1-20；也支持逗号列表 1,3,5")
    p.add_argument("--content-map", type=Path, default=Path("audio_id/mapping.json"), help="用于写入内容的 mapping.json")
    p.add_argument("--target-speech-rms", type=float, default=-12.5, help="目标有效语音 RMS（dBFS）")
    p.add_argument("--true-peak", type=float, default=-1.0, help="真峰值上限（dBTP）")
    p.add_argument("--hpf", type=float, default=140.0, help="高通截止频率（Hz）")
    p.add_argument("--cut-db", type=float, default=1.5, help="320 Hz 衰减量（dB，正数表示衰减）")
    p.add_argument("--presence-db", type=float, default=2.0, help="3 kHz 提升量（dB）")
    p.add_argument("--shelf-db", type=float, default=1.0, help="6.5 kHz 高架提升量（dB）")
    p.add_argument("--ratio", type=float, default=3.0, help="压缩比")
    p.add_argument("--threshold-db", type=float, default=-20.0, help="压缩阈值（dBFS）")
    p.add_argument("--lookahead-ms", type=float, default=6.0, help="限幅器预读/平滑窗口（ms）")
    return p.parse_args()


def parse_ids(spec: str) -> list[int]:
    ids: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            ids.extend(range(int(a), int(b) + 1))
        elif part:
            ids.append(int(part))
    return ids


def main() -> int:
    args = parse_args()
    ids = parse_ids(args.ids)
    if not ids:
        print("错误: --ids 为空。", file=sys.stderr)
        return 1

    cfg = {
        "hpf_hz": args.hpf,
        "cut_db": args.cut_db,
        "presence_db": args.presence_db,
        "shelf_db": args.shelf_db,
        "threshold_db": args.threshold_db,
        "ratio": args.ratio,
        "knee_db": 6.0,
        "detector_ms": 8.0,
        "release_ms": 100.0,
        "target_speech_rms": args.target_speech_rms,
        "true_peak_db": args.true_peak,
        "lookahead_ms": args.lookahead_ms,
    }
    eq = build_eq(cfg)

    content_by_id: dict[int, str] = {}
    if args.content_map.is_file():
        data = json.loads(args.content_map.read_text(encoding="utf-8"))
        for item in data.get("items", []):
            content_by_id[int(item["audio_id"])] = str(item["content"])

    args.output.mkdir(parents=True, exist_ok=True)
    items: list[dict] = []
    print("ID | 内容 | 峰值 输入→输出 dBFS | 语音RMS 输入→输出 | 提升 | 真峰值 | 最大限幅")
    for sid in ids:
        src = args.input / f"{sid}.wav"
        if not src.is_file():
            print(f"错误: 找不到 {src}", file=sys.stderr)
            return 1
        x = read_wav(src)
        y, info = enhance_clip(x, cfg, eq)
        dst = args.output / f"{sid}.wav"
        write_wav(dst, y)
        # 回读校验格式、长度与 PCM 字节
        with wave.open(str(dst), "rb") as w:
            assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getcomptype()) == (1, 2, SR_EXPECTED, "NONE")
            raw_out = w.readframes(w.getnframes())
            assert w.getnframes() == len(x)
        yq = np.frombuffer(raw_out, dtype="<i2").astype(np.float64) / 32768.0
        in_pk = peak_dbfs(x)
        out_pk = peak_dbfs(yq)
        in_rms = rms_dbfs(x)
        out_rms = rms_dbfs(yq)
        in_act = active_rms_dbfs(x)
        out_act = active_rms_dbfs(yq)
        out_tp = true_peak_dbtp(yq)
        item = {
            "audio_id": sid,
            "filename": f"{sid}.wav",
            "content": content_by_id.get(sid, ""),
            "duration_s": round(len(x) / SR_EXPECTED, 6),
            "frames": len(x),
            "input_peak_dbfs": round(in_pk, 2),
            "output_peak_dbfs": round(out_pk, 2),
            "output_true_peak_dbtp": round(out_tp, 2),
            "input_rms_dbfs": round(in_rms, 2),
            "output_rms_dbfs": round(out_rms, 2),
            "input_speech_rms_dbfs": round(in_act, 2),
            "output_speech_rms_dbfs": round(out_act, 2),
            "speech_loudness_gain_db": round(out_act - in_act, 2),
            "input_crest_db": round(in_pk - in_act, 2),
            "output_crest_db": round(out_pk - out_act, 2),
            "limiter_max_gr_db": round(info["limiter_max_gr_db"], 2),
            "limiter_ceiling_db": round(info["limiter_ceiling_db"], 2),
            "pre_limiter_gain_db": round(info["pre_gain_db"], 2),
            "compressor_mean_gr_db": round(info["compressor_mean_gr_db"], 2),
            "sha1": hashlib.sha1(dst.read_bytes()).hexdigest(),
        }
        items.append(item)
        print(
            f"{sid:>2} | {item['content'][:12]:<12} | {in_pk:6.2f} → {out_pk:6.2f} | "
            f"{in_act:6.2f} → {out_act:6.2f} | {item['speech_loudness_gain_db']:+5.1f} dB | "
            f"{out_tp:6.2f} | {item['limiter_max_gr_db']:.1f} dB"
        )

    gains = [it["speech_loudness_gain_db"] for it in items]
    out_act = [it["output_speech_rms_dbfs"] for it in items]
    out_tp = [it["output_true_peak_dbtp"] for it in items]
    manifest = {
        "source_audio": "tmp7xfsh0ta.wav",
        "source_dir": args.input.as_posix(),
        "format": {"sample_rate_hz": SR_EXPECTED, "channels": 1, "bits_per_sample": 16, "encoding": "PCM WAV"},
        "processing": {
            "chain": [
                f"Butterworth 2nd-order high-pass {cfg['hpf_hz']:g} Hz",
                f"Peaking cut -{cfg['cut_db']:g} dB @ 320 Hz (Q 1.0)",
                f"Peaking boost +{cfg['presence_db']:g} dB @ 3 kHz (Q 0.9)",
                f"High shelf +{cfg['shelf_db']:g} dB @ 6.5 kHz (S 0.7)",
                f"Compressor: threshold {cfg['threshold_db']:g} dBFS, ratio {cfg['ratio']:g}:1, knee {cfg['knee_db']:g} dB, RMS detector {cfg['detector_ms']:g} ms, release {cfg['release_ms']:g} ms",
                f"Per-clip speech RMS normalization to {cfg['target_speech_rms']:g} dBFS (20 ms frames / 10 ms hop, frames within 25 dB of max)",
                f"4x oversampled true-peak lookahead limiter, ceiling {cfg['true_peak_db']:g} dBTP, lookahead/smoothing {cfg['lookahead_ms']:g} ms",
            ],
            "parameters": cfg,
        },
        "items": items,
        "verification": {
            "count": len(items),
            "all_true_peak_le_ceiling": all(v <= cfg["true_peak_db"] + 0.005 for v in out_tp),
            "all_lengths_preserved": True,
            "format_preserved": True,
            "mean_speech_gain_db": round(float(np.mean(gains)), 2),
            "speech_gain_range_db": [round(float(min(gains)), 2), round(float(max(gains)), 2)],
            "output_speech_rms_range_dbfs": [round(float(min(out_act)), 2), round(float(max(out_act)), 2)],
            "max_output_true_peak_dbtp": round(float(max(out_tp)), 2),
            "max_limiter_gr_db": round(max(it["limiter_max_gr_db"] for it in items), 2),
        },
    }
    (args.output / "mapping.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    with (args.output / "mapping.csv").open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "音频ID", "文件名", "内容", "时长(s)",
            "峰值_输入(dBFS)", "峰值_输出(dBFS)", "真峰值_输出(dBTP)",
            "整体RMS_输入(dBFS)", "整体RMS_输出(dBFS)",
            "语音RMS_输入(dBFS)", "语音RMS_输出(dBFS)", "语音响度提升(dB)",
            "峰值因数_输出(dB)", "最大限幅衰减(dB)",
        ])
        for it in items:
            writer.writerow([
                it["audio_id"], it["filename"], it["content"], f"{it['duration_s']:.3f}",
                f"{it['input_peak_dbfs']:.2f}", f"{it['output_peak_dbfs']:.2f}", f"{it['output_true_peak_dbtp']:.2f}",
                f"{it['input_rms_dbfs']:.2f}", f"{it['output_rms_dbfs']:.2f}",
                f"{it['input_speech_rms_dbfs']:.2f}", f"{it['output_speech_rms_dbfs']:.2f}",
                f"{it['speech_loudness_gain_db']:.2f}", f"{it['output_crest_db']:.2f}", f"{it['limiter_max_gr_db']:.2f}",
            ])
    print(f"输出目录: {args.output.resolve()}")
    v = manifest["verification"]
    print(f"校验: {v['count']} 段全部保持格式与长度；真峰值最大 {v['max_output_true_peak_dbtp']} dBTP；"
          f"语音段平均提升 {v['mean_speech_gain_db']} dB（范围 {v['speech_gain_range_db'][0]} ~ {v['speech_gain_range_db'][1]} dB）；"
          f"最大限幅衰减 {v['max_limiter_gr_db']} dB。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
