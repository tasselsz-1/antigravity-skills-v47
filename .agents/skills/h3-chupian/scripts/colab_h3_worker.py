# -*- coding: utf-8 -*-
"""h3出片 Colab 云端执行引擎（支持 G4 96GB / H200 141GB / H100 80GB）。

核心能力：
  1) 打印硬件与磁盘状态，防爆盘硬检查；
  2) 自动安装/更新 ComfyUI + sageattention + hf_transfer；
  3) 按 manifest.json 精确拉取所需权重（零双份占盘）：
     - 优先命中 Google Drive rclone 精确单文件缓存（Google 内网极速直拉原位）；
     - 未命中则免密（或可选 HF_TOKEN）走 hf_transfer 直连 Comfy-Org/MiniMax-H3 下载，下完顺手回写 G 盘缓存复用；
     - 若传入本地挂载目录 --model-cache-dir，同盘自动软链、异盘单文件拷贝；
  4) 启动 ComfyUI（默认动态卸载管理，G4 96GB + 176GB RAM 稳跑无损 BF16；自动启用 --use-sage-attention）；
  5) batch 模式：逐段加载参考图/音频/故事板 -> 采样 -> 音画联合解码 -> ffprobe 校验 -> 写入 epNN/clips/；
  6) webui 模式：开启 Cloudflare Tunnel 输出 ComfyUI 网页地址供手动精调。
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

COMFY_DIR = Path("/content/ComfyUI")
REPO_ID = "Comfy-Org/MiniMax-H3"


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess:
    print(f"$ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None)
    if check and proc.returncode != 0:
        raise RuntimeError(f"命令失败 (rc={proc.returncode}): {' '.join(cmd)}")
    return proc


def print_system_banner() -> None:
    print("=== Colab 云端硬件与磁盘状态 ===", flush=True)
    subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader"],
        check=False,
    )
    subprocess.run(["free", "-h"], check=False)
    subprocess.run(["df", "-h", "/content"], check=False)
    print("================================", flush=True)


def free_gb(path: Path = Path("/content")) -> float:
    return shutil.disk_usage(str(path)).free / (1024**3)


def ensure_comfyui(install_tunnel: bool = False, install_sage: bool = False) -> None:
    if not COMFY_DIR.exists():
        run_cmd(["git", "clone", "--depth", "1", "https://github.com/comfyanonymous/ComfyUI", str(COMFY_DIR)])
    else:
        run_cmd(["git", "-C", str(COMFY_DIR), "pull", "--ff-only"], check=False)

    run_cmd([sys.executable, "-m", "pip", "install", "-q", "-r", str(COMFY_DIR / "requirements.txt")])
    run_cmd([sys.executable, "-m", "pip", "install", "-q", "-U", "huggingface_hub", "hf_xet"])
    # 默认禁用全局 sageattention（ComfyUI#15263：Blackwell sm_120 / 超长序列下全局 --use-sage-attention 会静默崩坏为纯噪点）
    if install_sage:
        sage = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "sageattention"])
        if sage.returncode != 0:
            print("⚠️ sageattention 安装失败，将回退至 PyTorch 原生 Flash/SDPA 注意力。", flush=True)

    if install_tunnel and not Path("/usr/local/bin/cloudflared").exists():
        run_cmd([
            "wget", "-q",
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64",
            "-O", "/usr/local/bin/cloudflared",
        ])
        run_cmd(["chmod", "+x", "/usr/local/bin/cloudflared"])


def rclone_remote_exists(rclone_conf: str, remote_file: str) -> bool:
    proc = subprocess.run(
        ["rclone", "--config", rclone_conf, "lsf", remote_file],
        capture_output=True, text=True,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _dir_bytes(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for p in root.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _copy_file_fast(src: Path, dst: Path) -> None:
    tmp_dst = dst.with_suffix(dst.suffix + ".part")
    with src.open("rb") as f_in, tmp_dst.open("wb") as f_out:
        while True:
            buf = f_in.read(16 * 1024 * 1024)
            if not buf:
                break
            f_out.write(buf)
    tmp_dst.replace(dst)


def _fetch_one_model(
    sub: str,
    fname: str,
    models_root: Path,
    tok: str | bool,
    model_cache_dir: Path | None,
    rclone_model_cache: str | None,
    rclone_conf: str | None,
    fetch_mode: str,
    no_cache_push: bool,
) -> tuple[str, float, str]:
    """拉取单个权重文件（支持并发调用，自动多源加速与回退）。"""
    from huggingface_hub import hf_hub_download

    label = f"{sub}/{fname}"
    dst = models_root / sub / fname
    dst.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.time()

    has_rclone = bool(rclone_model_cache and rclone_conf and Path(rclone_conf).exists())
    remote_file = f"{rclone_model_cache.rstrip('/')}/{label}" if has_rclone else ""
    cached_fuse = (model_cache_dir / sub / fname) if model_cache_dir is not None else None
    has_fuse = bool(cached_fuse is not None and cached_fuse.exists() and cached_fuse.stat().st_size > 1_000_000)

    # 同盘直接零拷贝软链（0 秒完成）
    if has_fuse and cached_fuse is not None:
        if os.stat(cached_fuse.parent).st_dev == os.stat(dst.parent).st_dev:
            os.symlink(cached_fuse, dst)
            return label, dst.stat().st_size / 1e9, f"同盘软链 (0s)"

    def _pull_rclone() -> bool:
        if not has_rclone or not rclone_remote_exists(rclone_conf, remote_file):
            return False
        proc = subprocess.run([
            "rclone", "--config", rclone_conf, "copyto",
            remote_file, str(dst),
            "--multi-thread-streams", "6",
            "--multi-thread-cutoff", "64M",
            "--buffer-size", "64M",
            "--drive-chunk-size", "128M",
        ], capture_output=True, text=True)
        return proc.returncode == 0 and dst.exists() and dst.stat().st_size > 1_000_000

    def _pull_hf() -> bool:
        hf_hub_download(
            repo_id=REPO_ID,
            filename=label,
            local_dir=str(models_root),
            token=tok,
        )
        return dst.exists() and dst.stat().st_size > 1_000_000

    def _pull_fuse() -> bool:
        if not has_fuse or cached_fuse is None:
            return False
        _copy_file_fast(cached_fuse, dst)
        return dst.exists() and dst.stat().st_size > 1_000_000

    # 根据模式决定优先通道与自动回退顺序：
    # - auto: CLI 有 rclone 时优先多线程内网直拉；网页端仅挂 FUSE 时优先并发 HF Xet 直拉（比单线程 FUSE 快 4-8x），失败自动回退 Drive 缓存
    # - hf-parallel: 强制优先并发 HF Xet 直拉，失败自动回退 rclone / Drive FUSE
    # - drive-parallel: 强制优先并发 rclone / Drive FUSE，缺失则回退 HF
    if fetch_mode == "hf-parallel":
        order = [("HF-Xet并发", _pull_hf), ("Drive-rclone多流", _pull_rclone), ("Drive-FUSE并发", _pull_fuse)]
    elif fetch_mode == "drive-parallel":
        order = [("Drive-rclone多流", _pull_rclone), ("Drive-FUSE并发", _pull_fuse), ("HF-Xet并发", _pull_hf)]
    else:  # auto
        if has_rclone:
            order = [("Drive-rclone多流", _pull_rclone), ("HF-Xet并发", _pull_hf), ("Drive-FUSE并发", _pull_fuse)]
        else:
            order = [("HF-Xet并发", _pull_hf), ("Drive-FUSE并发", _pull_fuse)]

    last_err: Exception | None = None
    used_src = ""
    for src_name, fn in order:
        try:
            if fn():
                used_src = src_name
                break
        except Exception as exc:
            last_err = exc
            print(f"⚠️ [{label}] 通道 {src_name} 异常 ({exc})，自动切换备用通道...", flush=True)

    if not used_src or not dst.exists() or dst.stat().st_size < 1_000_000:
        raise RuntimeError(f"模型拉取失败 [{label}]: {last_err or '所有通道均未命中'}")

    elapsed = max(1, int(time.time() - t0))
    gb = dst.stat().st_size / 1e9
    spd = dst.stat().st_size / elapsed / 1e6

    # 若走 HF 下载了云盘里还没有的新文件，按需回写缓存
    if used_src.startswith("HF") and not no_cache_push:
        if has_rclone and not rclone_remote_exists(rclone_conf, remote_file):
            subprocess.run([
                "rclone", "--config", rclone_conf, "copyto",
                str(dst), remote_file, "--drive-chunk-size", "128M",
            ], check=False)
        elif cached_fuse is not None and not has_fuse and os.stat(cached_fuse.parent).st_dev != os.stat(dst.parent).st_dev:
            cached_fuse.parent.mkdir(parents=True, exist_ok=True)
            _copy_file_fast(dst, cached_fuse)

    return label, gb, f"{used_src} ({elapsed}s, ~{spd:.0f} MB/s)"


def ensure_models(
    manifest: dict[str, Any],
    hf_token: str | None,
    model_cache_dir: Path | None,
    rclone_model_cache: str | None,
    rclone_conf: str | None,
    no_cache_push: bool = False,
    fetch_mode: str = "auto",
) -> None:
    os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"

    prof = manifest["profile"]
    needed: list[tuple[str, str]] = [
        ("diffusion_models", prof["unet"]),
        ("text_encoders", prof["clip"]),
        ("vae", prof["video_vae"]),
        ("vae", prof["audio_vae"]),
    ]
    if manifest.get("use_turbo") and manifest.get("turbo_lora"):
        needed.append(("loras", manifest["turbo_lora"]))

    models_root = COMFY_DIR / "models"
    models_root.mkdir(parents=True, exist_ok=True)

    pending: list[tuple[str, str]] = []
    for sub, fname in needed:
        dst = models_root / sub / fname
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and dst.stat().st_size > 1_000_000:
            print(f"✅ 已有本地权重: {sub}/{fname} ({dst.stat().st_size / 1e9:.2f} GB)", flush=True)
        else:
            pending.append((sub, fname))

    if not pending:
        print("✅ 全部所需权重均已在本地高速盘就绪（0 秒拷贝跳过）！", flush=True)
        return

    avail = free_gb(Path("/content"))
    if avail < 20.0:
        raise RuntimeError(f"容器 /content 可用磁盘仅剩 {avail:.1f} GB，空间不足以拉取权重！")

    tok: str | bool = (hf_token or os.environ.get("HF_TOKEN") or "").strip() or False
    approx_gb = float(prof.get("approx_gb", 98))
    workers = min(4, len(pending))
    print(
        f"🚀 启动 {workers} 路并发极速拉取共 {len(pending)} 个权重 (模式={fetch_mode}, 预计 ~{approx_gb:.0f} GB, 当前余盘 {avail:.1f} GB) ...",
        flush=True,
    )

    stop_evt = threading.Event()
    t0 = time.time()
    base_bytes = _dir_bytes(models_root)
    last_bytes = [base_bytes]
    last_ts = [t0]

    def _agg_beat() -> None:
        while not stop_evt.wait(15.0):
            now = time.time()
            cur = _dir_bytes(models_root)
            total_delta = max(0, cur - base_bytes)
            step_delta = max(0, cur - last_bytes[0])
            dt = max(0.1, now - last_ts[0])
            inst_spd = step_delta / dt / 1e6
            avg_spd = total_delta / max(0.1, now - t0) / 1e6
            pct = min(99.9, (total_delta / (approx_gb * 1e9) * 100.0)) if approx_gb > 0 else 0.0
            print(
                f"   ⏳ 并发拉取总进度: +{total_delta / 1e9:.2f}/~{approx_gb:.0f} GB ({pct:.1f}%) | "
                f"瞬时 ~{inst_spd:.0f} MB/s | 均速 ~{avg_spd:.0f} MB/s | 已耗时 {int(now - t0)}s",
                flush=True,
            )
            last_bytes[0] = cur
            last_ts[0] = now

    beat_th = threading.Thread(target=_agg_beat, daemon=True)
    beat_th.start()
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [
                ex.submit(
                    _fetch_one_model,
                    sub, fname, models_root, tok,
                    model_cache_dir, rclone_model_cache, rclone_conf,
                    fetch_mode, no_cache_push,
                )
                for sub, fname in pending
            ]
            for fut in as_completed(futs):
                label, gb, detail = fut.result()
                print(f"✅ 就绪 [{label}] ({gb:.2f} GB) — {detail}", flush=True)
    finally:
        stop_evt.set()
        beat_th.join(timeout=2.0)
        # 所有并发线程结束后再统一清理 .cache，防止互删锁文件
        dl_cache = models_root / ".cache"
        if dl_cache.exists():
            shutil.rmtree(dl_cache, ignore_errors=True)

    total_sec = max(1, int(time.time() - t0))
    total_gb = max(0, _dir_bytes(models_root) - base_bytes) / 1e9
    print(
        f"🎉 全部 {len(pending)} 个权重并发拉取完成！总耗时 {total_sec}s (~{total_gb * 1000 / total_sec:.0f} MB/s, 当前余盘 {free_gb():.1f} GB)",
        flush=True,
    )


def http_json(url: str, payload: dict[str, Any] | None = None, timeout: int = 30) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def has_sageattention() -> bool:
    try:
        import sageattention  # noqa: F401
        return True
    except Exception:
        return False


def tail_log(log_path: Path, lines: int = 80) -> str:
    if not log_path.exists():
        return "(无日志文件)"
    content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def latest_comfy_progress(log_path: Path) -> str:
    """从 ComfyUI 日志末尾抓取最新一步 tqdm 采样进度或节点状态。"""
    if not log_path.exists():
        return ""
    try:
        with log_path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 8192))
            chunk = f.read().decode("utf-8", errors="replace")
        parts = [p.strip() for p in re.split(r"[\r\n]+", chunk) if p.strip()]
        for line in reversed(parts):
            if any(k in line for k in ("%|", "it/s", "s/it", "Loading", "Requested to load", "ERROR", "Error", "Traceback", "OOM")):
                return line[:140]
        return parts[-1][:140] if parts else ""
    except Exception:
        return ""


def start_comfy_server(port: int = 8188, listen: str = "127.0.0.1", use_sage: bool = False) -> tuple[subprocess.Popen, Path]:
    cmd = [sys.executable, str(COMFY_DIR / "main.py"), "--listen", listen, "--port", str(port)]
    if use_sage and has_sageattention():
        cmd.append("--use-sage-attention")
        print("⚠️ 已手动启用 --use-sage-attention（注意：Blackwell sm_120 超 160k token 可能出现纯噪点）", flush=True)
    else:
        print("🛡️ 使用 PyTorch 原生 SDPA / FlashAttention（已禁用全局 --use-sage-attention，免疫 Blackwell 长序列纯噪点 Bug）", flush=True)
    log_path = Path("/tmp/comfyui_h3.log")
    log_f = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, cwd=str(COMFY_DIR), stdout=log_f, stderr=subprocess.STDOUT)

    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"ComfyUI 启动失败 (rc={proc.returncode}):\n{tail_log(log_path)}")
        try:
            info = http_json(f"{base}/object_info/MiniMaxH3ReferenceToVideo", timeout=5)
            if "MiniMaxH3ReferenceToVideo" in info:
                print("✅ ComfyUI 服务就绪，已确认原生节点 MiniMaxH3ReferenceToVideo", flush=True)
                return proc, log_path
        except Exception:
            time.sleep(2)
    proc.terminate()
    raise RuntimeError(f"ComfyUI 启动超时或缺少 MiniMaxH3ReferenceToVideo 节点:\n{tail_log(log_path)}")


def patch_save_video_node(graph: dict[str, Any], base_url: str) -> None:
    """根据当前 ComfyUI 的 SaveVideo schema 自动适配 format/codec 入参。"""
    try:
        schema = http_json(f"{base_url}/object_info/SaveVideo", timeout=10)
        req_inputs = schema.get("SaveVideo", {}).get("input", {}).get("required", {})
        fmt_spec = req_inputs.get("format")
        if isinstance(fmt_spec, list) and fmt_spec and isinstance(fmt_spec[0], list):
            allowed_fmt = fmt_spec[0]
            if graph["39"]["inputs"].get("format") not in allowed_fmt:
                graph["39"]["inputs"]["format"] = "mp4" if "mp4" in allowed_fmt else ("auto" if "auto" in allowed_fmt else allowed_fmt[0])
        if "codec" in req_inputs:
            codec_spec = req_inputs["codec"]
            if isinstance(codec_spec, list) and codec_spec and isinstance(codec_spec[0], list):
                allowed_codec = codec_spec[0]
                graph["39"]["inputs"]["codec"] = "auto" if "auto" in allowed_codec else allowed_codec[0]
            else:
                graph["39"]["inputs"]["codec"] = "auto"
    except Exception:
        pass


def stage_job_assets(series_dir: Path, job: dict[str, Any]) -> None:
    input_dir = COMFY_DIR / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    for item in job["ref_images"]:
        src_rel = item["src_rel"].replace("\\", "/")
        src = series_dir / src_rel
        if not src.exists():
            raise FileNotFoundError(f"缺少参考图 ({item['tag']} {item['name']}): {src}")
        shutil.copy2(src, input_dir / item["staged_name"])
    for item in job["ref_audios"]:
        src_rel = item["src_rel"].replace("\\", "/")
        src = series_dir / src_rel
        if not src.exists():
            raise FileNotFoundError(f"缺少参考音频 ({item['tag']} {item['name']}): {src}")
        shutil.copy2(src, input_dir / item["staged_name"])


def probe_video(path: Path) -> dict[str, Any]:
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe 失败 ({path}): {r.stderr}")
    info = json.loads(r.stdout or "{}")
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
    dur = float(info.get("format", {}).get("duration", 0.0))
    if not v or dur <= 0.5:
        raise RuntimeError(f"输出视频校验异常: {path} (duration={dur}, video={v})")
    return {
        "duration": round(dur, 2),
        "width": v.get("width"),
        "height": v.get("height"),
        "fps": v.get("r_frame_rate"),
        "vcodec": v.get("codec_name"),
        "has_audio": a is not None,
        "acodec": a.get("codec_name") if a else None,
        "sample_rate": a.get("sample_rate") if a else None,
        "channels": a.get("channels") if a else None,
    }


def run_batch(
    series_dir: Path,
    episode: str,
    manifest: dict[str, Any],
    base_url: str,
    server: subprocess.Popen,
    log_path: Path,
    skip_existing: bool = False,
    only_parts: set[str] | None = None,
    rclone_clips_dest: str | None = None,
    rclone_conf: str | None = None,
    local_clips_dest: Path | None = None,
) -> list[Path]:
    ep_dir = series_dir / episode
    jobs_dir = ep_dir / "h3_jobs"
    output_dir = COMFY_DIR / "output"
    produced: list[Path] = []

    selected_jobs = [j for j in manifest["jobs"] if (not only_parts or j["part"] in only_parts)]
    if only_parts:
        missing_parts = sorted(only_parts - {j["part"] for j in selected_jobs})
        if missing_parts:
            raise ValueError(f"--only-parts 指定了 manifest 中不存在的段号: {missing_parts}")
        print(f"🎯 按 --only-parts 筛选执行 {len(selected_jobs)}/{len(manifest['jobs'])} 段: {[j['part'] for j in selected_jobs]}", flush=True)

    for job in selected_jobs:
        part = job["part"]
        target = series_dir / job["target_clip_rel"].replace("\\", "/")
        if skip_existing and target.exists() and target.stat().st_size > 100_000:
            print(f"⏭️ 跳过已有成片段 {part}: {target}", flush=True)
            produced.append(target)
            continue

        print(
            f"\n🎬 开始生成 {episode} 段 {part} ({job['width']}x{job['height']}, "
            f"{job['frame_length']}帧 ~{job['actual_duration_sec']}s, ref_size={job['ref_image_size']}, seed={job['seed']}) ...",
            flush=True,
        )
        stage_job_assets(series_dir, job)

        graph = json.loads((jobs_dir / job["api_file"]).read_text(encoding="utf-8"))
        patch_save_video_node(graph, base_url)

        t0 = time.time()
        try:
            resp = http_json(f"{base_url}/prompt", payload={"prompt": graph}, timeout=30)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"提交 ComfyUI 任务被拒 (HTTP {exc.code}): {body}\n--- ComfyUI 日志 ---\n{tail_log(log_path)}")
        prompt_id = resp.get("prompt_id")
        if not prompt_id:
            raise RuntimeError(f"提交 ComfyUI 任务失败: {resp}")
        print(f"   prompt_id={prompt_id}，等待 Qwen3-VL 编码、DiT 采样与音画解码...", flush=True)

        out_video: Path | None = None
        last_beat = time.time()
        while True:
            time.sleep(5)
            if server.poll() is not None:
                raise RuntimeError(f"ComfyUI 进程异常退出 (rc={server.returncode}):\n{tail_log(log_path)}")
            hist = http_json(f"{base_url}/history/{prompt_id}", timeout=15)
            if prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status", {})
                if status.get("status_str") == "error":
                    raise RuntimeError(
                        f"ComfyUI 执行报错 ({prompt_id}): {json.dumps(status, ensure_ascii=False)}\n"
                        f"--- ComfyUI 日志 ---\n{tail_log(log_path)}"
                    )
                outputs = entry.get("outputs", {})
                for node_out in outputs.values():
                    for key in ("videos", "images", "gifs"):
                        for item in node_out.get(key, []):
                            fname = item.get("filename", "")
                            if fname.lower().endswith((".mp4", ".webm", ".mkv", ".mov")):
                                sub = item.get("subfolder", "")
                                cand = output_dir / sub / fname if sub else output_dir / fname
                                if cand.exists():
                                    out_video = cand
                                    break
                break
            if time.time() - last_beat >= 20:
                prog = latest_comfy_progress(log_path)
                suffix = f" | {prog}" if prog else ""
                print(f"   ⏳ 段 {part} 运行中 ({int(time.time() - t0)}s){suffix}", flush=True)
                last_beat = time.time()

        if out_video is None:
            cands = sorted(output_dir.rglob(f"{job['output_prefix']}*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not cands:
                raise RuntimeError(f"未在 {output_dir} 找到前缀 {job['output_prefix']} 的输出视频\n{tail_log(log_path)}")
            out_video = cands[0]

        meta = probe_video(out_video)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_video, target)
        elapsed = int(time.time() - t0)
        aud_info = f"{meta['acodec']} {meta['sample_rate']}Hz {meta['channels']}ch" if meta["has_audio"] else "无音轨!"
        print(
            f"✅ 段 {part} 完成 ({elapsed}s): {target} | "
            f"{meta['width']}x{meta['height']} {meta['fps']}fps ({meta['vcodec']}), {meta['duration']}s, 音频={aud_info}",
            flush=True,
        )
        if not meta["has_audio"]:
            print("⚠️ 警告：输出视频未检测到音轨，请检查 ComfyUI 日志与音频 VAE 配置！", flush=True)
        if rclone_clips_dest and rclone_conf and Path(rclone_conf).exists():
            remote_clip = f"{rclone_clips_dest.rstrip('/')}/{target.name}"
            print(f"☁️ 实时备份成片至 Google Drive: {remote_clip}", flush=True)
            run_cmd([
                "rclone", "--config", rclone_conf, "copyto",
                str(target), remote_clip,
                "--drive-chunk-size", "64M",
            ], check=False)
        if local_clips_dest is not None:
            local_clips_dest.mkdir(parents=True, exist_ok=True)
            dst_mp4 = local_clips_dest / target.name
            shutil.copy2(target, dst_mp4)
            if hasattr(os, "sync"):
                os.sync()
            print(f"💾 实时落盘挂载云盘: {dst_mp4}", flush=True)
        produced.append(target)

    return produced


def run_webui(port: int = 8188) -> None:
    def _tunnel():
        p = subprocess.Popen(
            ["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        assert p.stdout is not None
        for line in p.stdout:
            m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", line)
            if m:
                print(f"\n🚀 ComfyUI 公网链接: {m.group(0)}\n", flush=True)

    threading.Thread(target=_tunnel, daemon=True).start()
    print("🌐 WebUI 模式运行中（在 Colab 中点击停止按钮即可结束）...", flush=True)
    while True:
        time.sleep(30)


def main() -> None:
    parser = argparse.ArgumentParser(description="h3出片 Colab MiniMax-H3 云端执行引擎")
    parser.add_argument("--series-dir", required=True, help="系列目录（容器内路径）")
    parser.add_argument("--episode", required=True, help="集目录名（如 ep01）")
    parser.add_argument("--mode", choices=["batch", "webui"], default="batch")
    parser.add_argument("--hf-token", default=None, help="可选 Hugging Face Token（公开仓库可不传）")
    parser.add_argument("--model-cache-dir", default=None, help="可选本地/挂载模型缓存目录")
    parser.add_argument("--rclone-model-cache", default=None, help="可选 rclone 远程缓存路径（如 gdrive:models/minimax_h3）")
    parser.add_argument("--rclone-config", default="/tmp/rclone.conf", help="rclone 配置文件路径")
    parser.add_argument("--no-cache-push", action="store_true", help="下载新权重后不回传至远程缓存")
    parser.add_argument(
        "--model-fetch-mode",
        choices=["auto", "hf-parallel", "drive-parallel"],
        default="auto",
        help="模型并发拉取策略：auto（CLI优先多流rclone、网页端优先4路HF-Xet并发+Drive回退）、hf-parallel、drive-parallel",
    )
    parser.add_argument("--skip-existing", action="store_true", help="跳过目标 clips 目录中已存在的成片")
    parser.add_argument("--only-parts", default="", help="仅运行指定段号（逗号分隔，如 S01 或 S02,S03,S04）")
    parser.add_argument("--rclone-clips-dest", default=None, help="每完成一段即刻回传至 Google Drive 远端 clips 目录")
    parser.add_argument("--local-clips-dest", default=None, help="每完成一段即刻拷贝至本地/挂载云盘 clips 目录并刷盘")
    parser.add_argument("--enable-sage-attention", action="store_true", help="显式启用全局 --use-sage-attention（默认关闭，规避 Blackwell sm_120 长序列纯噪点 Bug ComfyUI#15263）")
    parser.add_argument("--port", type=int, default=8188)
    args = parser.parse_args()

    print_system_banner()

    series_dir = Path(args.series_dir).resolve()
    manifest_path = series_dir / args.episode / "h3_jobs" / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"未找到任务清单，请先运行 pack_direct_job.py 或 make_h3_jobs.py: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    print(f"📋 加载任务清单: {manifest.get('series_title')} / {args.episode} | profile={manifest.get('profile_name')} | 共 {len(manifest.get('jobs', []))} 段", flush=True)

    ensure_comfyui(install_tunnel=(args.mode == "webui"), install_sage=args.enable_sage_attention)
    cache_dir = Path(args.model_cache_dir) if args.model_cache_dir else None
    ensure_models(
        manifest=manifest,
        hf_token=args.hf_token,
        model_cache_dir=cache_dir,
        rclone_model_cache=args.rclone_model_cache,
        rclone_conf=args.rclone_config,
        no_cache_push=args.no_cache_push,
        fetch_mode=args.model_fetch_mode,
    )

    listen = "0.0.0.0" if args.mode == "webui" else "127.0.0.1"
    server, log_path = start_comfy_server(port=args.port, listen=listen, use_sage=args.enable_sage_attention)
    try:
        if args.mode == "webui":
            if manifest["jobs"]:
                try:
                    stage_job_assets(series_dir, manifest["jobs"][0])
                    print(f"📂 已将参考素材预置到 {COMFY_DIR / 'input'}", flush=True)
                except FileNotFoundError as exc:
                    print(f"⚠️ 预置参考素材提醒: {exc}", flush=True)
            run_webui(port=args.port)
        else:
            only_set = {p.strip() for p in args.only_parts.split(",") if p.strip()} or None
            local_dest = Path(args.local_clips_dest) if args.local_clips_dest else None
            produced = run_batch(
                series_dir=series_dir,
                episode=args.episode,
                manifest=manifest,
                base_url=f"http://127.0.0.1:{args.port}",
                server=server,
                log_path=log_path,
                skip_existing=args.skip_existing,
                only_parts=only_set,
                rclone_clips_dest=args.rclone_clips_dest,
                rclone_conf=args.rclone_config,
                local_clips_dest=local_dest,
            )
            print(f"\n🎉 全部 {len(produced)} 个片段生成并校验完成！", flush=True)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except Exception:
            server.kill()


if __name__ == "__main__":
    main()
