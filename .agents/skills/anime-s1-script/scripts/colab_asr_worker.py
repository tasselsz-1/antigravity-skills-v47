# -*- coding: utf-8 -*-
"""第一步可选 Colab ASR 工作脚本：使用 faster-whisper 提取原视频逐句时间轴。

建议通过 colab-ssh-rclone 规范在 Colab --gpu T4 运行（算完必 colab stop 归零）：
  colab exec -s <sess> --timeout 0 -f colab_asr_worker.py -- /content/work/audio_16k.wav /content/out --model large-v3-turbo --language zh
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path


def ensure_faster_whisper() -> None:
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "faster-whisper"], check=True)


def fmt_ts(sec: float) -> str:
    s = max(0.0, float(sec))
    m, r = divmod(s, 60.0)
    return f"{int(m):02d}:{r:05.2f}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Colab faster-whisper 原视频语音转文字")
    parser.add_argument("audio_path", help="输入音频/视频路径（如 /content/work/audio_16k.wav）")
    parser.add_argument("out_dir", help="输出目录（写入 asr_transcript.json 与 asr_transcript.txt）")
    parser.add_argument("--model", default="large-v3-turbo", help="Whisper 模型名（默认 large-v3-turbo）")
    parser.add_argument("--language", default="", help="语言码（如 zh/en；留空自动检测）")
    parser.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"))
    args = parser.parse_args()

    ensure_faster_whisper()
    import torch
    from faster_whisper import WhisperModel

    device = args.device
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "cpu"
    compute_type = "float16" if device == "cuda" else "int8"

    print(f"Loading faster-whisper model={args.model} device={device} compute_type={compute_type}...")
    model = WhisperModel(args.model, device=device, compute_type=compute_type)
    segments_iter, info = model.transcribe(
        args.audio_path,
        language=(args.language or None),
        vad_filter=True,
        beam_size=5,
    )

    segments = []
    txt_lines = [f"# ASR 逐句稿（language={info.language}, prob={info.language_probability:.2f}, duration={info.duration:.2f}s）", ""]
    for seg in segments_iter:
        text = seg.text.strip()
        if not text:
            continue
        item = {"start": round(seg.start, 2), "end": round(seg.end, 2), "text": text}
        segments.append(item)
        txt_lines.append(f"[{fmt_ts(seg.start)} - {fmt_ts(seg.end)}] {text}")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "audio": args.audio_path,
        "language": info.language,
        "language_probability": round(float(info.language_probability), 4),
        "duration_sec": round(float(info.duration), 2),
        "device": device,
        "segments": segments,
    }
    (out_dir / "asr_transcript.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "asr_transcript.txt").write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    print(f"DONE | segments={len(segments)} | out={out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
