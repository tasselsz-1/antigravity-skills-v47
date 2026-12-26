"""Native AI Studio web-page chunked assist adapter (no Playwright/automation)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import quote

from ext_collab.adapters.base import (
    AdapterErrorCode as Code,
    AdapterRequest,
    AdapterResponse,
    AdapterStopError,
    BaseAdapter,
    SessionHandle,
    extract_json_blocks,
    new_run_id,
)
from ext_collab.common import write_text_atomic

DEFAULT_AISTUDIO_MODEL = "gemini-4-neon"
DEFAULT_AISTUDIO_URL = "https://aistudio.google.com/prompts/new_chat"
RECOMMENDED_VIDEO_FPS_NOTE = (
    "常规叙事，FPS 建议 2 帧（纯文戏 1，武戏/枪战 3–4，勿设 24；关闭 Agentic video understanding）"
)


def _resolve_video_fps_advice(req: AdapterRequest, has_video: bool) -> dict[str, object] | None:
    if not has_video:
        return None
    raw = (req.metadata or {}).get("video_fps_advice") if isinstance(req.metadata, dict) else None
    if isinstance(raw, dict) and isinstance(raw.get("label"), str) and isinstance(raw.get("fps"), int):
        return dict(raw)
    scene_type = "文戏/常规叙事" if str(req.stage).lower() == "w3" else "常规叙事"
    return {
        "scene_type": scene_type,
        "fps": 2,
        "label": f"{scene_type}，FPS 建议 2 帧",
        "detail": "视频设置填 2（纯文戏可设 1，武戏/枪战可设 3–4，勿设 24）；关闭 Agentic video understanding",
    }


def build_new_chat_url(model_hint: str | None) -> str:
    model = (model_hint or DEFAULT_AISTUDIO_MODEL).strip()
    if not model:
        return DEFAULT_AISTUDIO_URL
    return f"{DEFAULT_AISTUDIO_URL}?model={quote(model, safe='-._')}"



_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


def sync_attachment_box(task_dir: Path, attachments: list[Path]) -> tuple[Path | None, list[dict[str, object]]]:
    """Rebuild a flat attachment box without ever writing through existing hard links."""
    task_dir = task_dir.resolve()
    box = task_dir / "attachments"
    sources = list(dict.fromkeys(Path(item).resolve(strict=True) for item in attachments))
    for source in sources:
        if box in source.parents or not source.is_file():
            raise AdapterStopError(Code.UPLOAD_FAILED, "附件须为箱外存在的文件")
    if box.is_symlink() or box.resolve() != box:
        raise AdapterStopError(Code.UPLOAD_FAILED, "附件箱不可指向其他目录")
    if box.exists():
        if not box.is_dir():
            raise AdapterStopError(Code.UPLOAD_FAILED, "附件箱路径已被文件占用")
        previous = list(box.iterdir())
        if any(item.is_dir() and not item.is_symlink() for item in previous):
            raise AdapterStopError(Code.UPLOAD_FAILED, "附件箱只允许平铺文件")
        for item in previous:
            item.unlink()
    if not sources:
        if box.exists():
            box.rmdir()
        return None, []

    box.mkdir(parents=True, exist_ok=True)
    reserved = {item.name.casefold() for item in sources}
    used: set[str] = set()
    items: list[dict[str, object]] = []
    for source in sources:
        name = source.name
        if name.casefold() in used:
            for index in range(2, len(sources) + len(reserved) + 2):
                name = f"dup{index}_{source.name}"
                if name.casefold() not in used | reserved:
                    break
        used.add(name.casefold())
        target = box / name
        try:
            os.link(source, target)
            link_mode = "hardlink"
        except OSError:
            if target.exists() or target.is_symlink():
                raise
            shutil.copy2(source, target)
            link_mode = "copy"
        suffix = source.suffix.lower()
        kind = "image" if suffix in _IMAGE_SUFFIXES else "video" if suffix in _VIDEO_SUFFIXES else "other"
        items.append({"name": name, "path": str(source), "boxed_path": str(target), "size_bytes": source.stat().st_size,
                      "kind": kind, "link_mode": link_mode})
    return box, items


def _attachments_summary(items: list[dict[str, object]]) -> tuple[str, list[str], float]:
    total_mb = round(sum(int(item["size_bytes"]) for item in items) / (1024 * 1024), 2)
    paths = [str(item["path"]) for item in items]
    if not items:
        return "NONE（纯文本任务，无需上传任何附件）\n", [], 0.0
    lines = [f"# 共 {len(items)} 个附件，合计 {total_mb:.2f} MB（从 attachments/ 全选拖入）"]
    for item in items:
        source = Path(str(item["path"]))
        suffix = f"（同名消歧，原名 {source.name}）" if item["name"] != source.name else ""
        lines.append(f"{item['boxed_path']}{suffix}\n  来源：{source}")
    return "\n".join(lines) + "\n", paths, total_mb


def _render_readme(
    req: AdapterRequest,
    *,
    task_dir: Path,
    new_chat_url: str,
    model: str,
    attachment_paths: list[str],
    total_mb: float,
    repair_note: str | None = None,
    video_fps_advice: dict[str, object] | None = None,
) -> str:
    prompt_file = task_dir / "01_PROMPT_COPY.md"
    att_file = task_dir / "02_ATTACHMENTS.txt"
    reply_file = task_dir / "03_PASTE_REPLY.json"
    repair_file = task_dir / "04_REPAIR_PROMPT.md"

    lines = [
        f"# AI Studio 原生网页端分块任务卡 — `{req.task_id}`",
        "",
        f"- **阶段**：`{req.stage}`",
        f"- **建议模型**：`{model}`",
        f"- **直达新窗链接**：{new_chat_url}",
        "- 若直链提示无权限，先用同一原生 Chrome Profile 打开 https://aistudio.google.com/，等主页加载完成后再打开直链。",
    ]
    if repair_note:
        lines.extend([
            "- **会话要求**：⚠️ **同窗最小返修（最多 1 次）** — 请在刚才这一块的 AI Studio 对话窗口直接发送 `04_REPAIR_PROMPT.md`，避免上下文无限膨胀。",
            f"- **返修说明**：{repair_note}",
        ])
    else:
        lines.extend([
            "- **会话要求**：⚠️ **必须新开空白 AI Studio 窗口**（网页端不支持 `/compact`，严禁复用上一块对话）。",
            "- **系统指令（System Instructions）**：**保持空白（不要选旧下拉项）** — 本块全部规则、当前部分介绍、数据与输出契约已自包含在 `01_PROMPT_COPY.md` 中。",
        ])
    has_video = any(Path(p).suffix.lower() in _VIDEO_SUFFIXES for p in attachment_paths)
    fps_advice = video_fps_advice if isinstance(video_fps_advice, dict) else _resolve_video_fps_advice(req, has_video)
    if attachment_paths:
        lines.append(f"- **本块附件**：{len(attachment_paths)} 个文件，共 {total_mb:.2f} MB（清单见 `02_ATTACHMENTS.txt`）")
        if fps_advice:
            lines.append(f"- **视频采样帧率（FPS）建议**：**{fps_advice['label']}**（{fps_advice.get('detail') or RECOMMENDED_VIDEO_FPS_NOTE}）。")
    else:
        lines.append("- **本块附件**：0 个（纯文本投喂，无需上传任何视频或图片）")

    lines.extend([
        "",
        "## 操作步骤（3 步规范交付）",
    ])
    if repair_note:
        lines.extend([
            f"1. 打开返修提示词：`{repair_file}`，全选复制并粘贴回当前 AI Studio 窗口发送；",
            "2. 等待 AI Studio 输出完整 JSON 后，点击回复右上角「复制代码块」；",
            f"3. 打开 `{reply_file}`，全选覆盖粘贴并保存（支持纯 JSON 或单个 ```` ```json ... ``` ```` 块，禁止附带额外说明文字）。",
        ])
    else:
        fps_hint = (
            f"，上传视频后在视频设置中将 FPS 设为 {fps_advice['fps']}（{fps_advice['scene_type']}，勿设 24）"
            if fps_advice
            else ""
        )
        step1 = (
            f"1. 在原生 Chrome 打开上方直达链接，打开 `attachments/` 附件箱，全选一次性拖入本块 {len(attachment_paths)} 个附件（清单见 `{att_file}`）{fps_hint}；"
            if attachment_paths
            else "1. 在原生 Chrome 打开上方直达链接（本块纯文本，无需上传任何附件）；"
        )
        lines.extend([
            step1,
            f"2. 打开 `{prompt_file}`，全选复制并发送到 AI Studio；",
            f"3. 等待输出完毕后，点击代码块右上角「复制」，直接粘贴到空的 `{reply_file}` 并保存（仅 1 个 JSON 对象或单个 ```` ```json ... ``` ```` 块，零多余文字）。",
        ])
    if attachment_paths:
        lines.extend(["", "## 本块精确附件路径"])
        for p in attachment_paths:
            lines.append(f"- `{p}`")
    return "\n".join(lines) + "\n"


class AIStudioAssistAdapter(BaseAdapter):
    """Standardized chunked human-in-the-loop adapter for native AI Studio web."""

    backend_id = "aistudio_assist"

    def __init__(
        self,
        model_hint: str | None = None,
        *,
        assist_mode: str = "wait",
        no_open: bool = False,
        account: str = "main",
        poll_interval: float = 0.3,
        stable_sec: float = 1.0,
    ):
        mode = (assist_mode or "wait").strip().lower()
        if mode not in ("wait", "step"):
            raise AdapterStopError(Code.SELECTOR_BROKEN, f"assist_mode 仅支持 wait 或 step，收到：{assist_mode!r}")
        self.model_hint = (model_hint or DEFAULT_AISTUDIO_MODEL).strip() or DEFAULT_AISTUDIO_MODEL
        self.assist_mode = mode
        self.profile = f"native:{account}"
        self.account = account
        self.no_open = no_open
        self.poll_interval = poll_interval
        self.stable_sec = stable_sec
        self.last_handoff: dict[str, object] | None = None

    def doctor(self) -> dict[str, object]:
        return {
            "passed": True,
            "backend": self.backend_id,
            "manual": True,
            "assist_mode": self.assist_mode,
            "model_hint": self.model_hint,
            "new_chat_url": build_new_chat_url(self.model_hint),
        }

    def _prepare_task_dir(
        self,
        req: AdapterRequest,
        *,
        repair_prompt: str | None = None,
    ) -> tuple[Path, Path, dict[str, object]]:
        if req.expected_output is None:
            raise AdapterStopError(Code.SELECTOR_BROKEN, "aistudio_assist 必须指定收件文件路径 expected_output")
        if not req.prompt_text.strip():
            raise AdapterStopError(Code.SELECTOR_BROKEN, "AI Studio 任务词稿为空")
        reply_file = Path(req.expected_output).resolve()
        task_dir = reply_file.parent
        task_dir.mkdir(parents=True, exist_ok=True)
        model = (req.model_hint or self.model_hint).strip() or DEFAULT_AISTUDIO_MODEL
        new_chat_url = build_new_chat_url(model)

        prompt_file = task_dir / "01_PROMPT_COPY.md"
        prompt = req.prompt_text.rstrip() + "\n"
        if reply_file.is_file() and reply_file.stat().st_size and (
                not prompt_file.is_file() or prompt_file.read_text(encoding="utf-8-sig") != prompt):
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "已有回包与当前任务词稿无法绑定")
        attachments_dir, attachment_items = sync_attachment_box(task_dir, req.attachments)
        att_text, att_paths, total_mb = _attachments_summary(attachment_items)
        write_text_atomic(prompt_file, prompt)
        att_file = write_text_atomic(task_dir / "02_ATTACHMENTS.txt", att_text)
        repair_file: Path | None = None
        if repair_prompt is not None:
            repair_body = (
                "# AI Studio 最小返修提示词（仅限当前窗口返修 1 次）\n\n"
                "请在刚才同一 AI Studio 会话中全选复制以下内容发送，并将修正后的完整 JSON 覆盖保存至 `03_PASTE_REPLY.json`：\n\n"
                "---\n\n"
                f"{repair_prompt.strip()}\n"
            )
            repair_file = write_text_atomic(task_dir / "04_REPAIR_PROMPT.md", repair_body)
        has_video = any(isinstance(item, dict) and item.get("kind") == "video" for item in attachment_items)
        video_fps_advice = _resolve_video_fps_advice(req, has_video)
        readme_file = write_text_atomic(
            task_dir / "00_README.md",
            _render_readme(
                req,
                task_dir=task_dir,
                new_chat_url=new_chat_url,
                model=model,
                attachment_paths=att_paths,
                total_mb=total_mb,
                repair_note="上一份回包未通过本地门禁，请按 04_REPAIR_PROMPT.md 同窗补修 1 次" if repair_prompt else None,
                video_fps_advice=video_fps_advice,
            ) + f"\n账号槽：{self.account}。请使用该槽对应的独立 AI Studio Profile。\n",
        )
        if not reply_file.exists():
            write_text_atomic(reply_file, "")

        handoff = {
            "task_id": req.task_id,
            "stage": req.stage,
            "model": model,
            "new_chat_url": new_chat_url,
            "must_open_new_chat": repair_prompt is None,
            "task_dir": str(task_dir),
            "readme_file": str(readme_file),
            "prompt_file": str(prompt_file),
            "attachments_file": str(att_file),
            "attachments_count": len(att_paths),
            "attachments_mb": total_mb,
            "attachments": att_paths,
            "reply_file": str(reply_file),
            "repair_file": str(repair_file) if repair_file else None,
            "attachments_dir": str(attachments_dir) if attachments_dir else None,
            "attachment_items": attachment_items,
            "account": self.account,
            "is_repair": repair_prompt is not None,
            "prompt_chars": len(prompt),
            "repair_chars": len(repair_prompt.strip()) if repair_prompt is not None else None,
            "copy_prompt_text": repair_prompt.strip() if repair_prompt is not None else prompt,
            "expected_json_blocks": req.expected_json_blocks,
            **({"video_fps_advice": video_fps_advice} if video_fps_advice else {}),
        }
        self.last_handoff = handoff
        return task_dir, reply_file, handoff

    def _print_banner(self, handoff: dict[str, object], *, is_repair: bool) -> None:
        tag = "同窗返修(最多1次)" if is_repair else "必须新开空白窗口"
        advice = handoff.get("video_fps_advice") if isinstance(handoff.get("video_fps_advice"), dict) else None
        has_video = any(
            isinstance(item, dict) and item.get("kind") == "video"
            for item in (handoff.get("attachment_items") or [])
        )
        if advice and not is_repair:
            fps_line = f"  视频帧率：{advice['label']}（{advice.get('detail') or RECOMMENDED_VIDEO_FPS_NOTE}）\n"
        elif has_video and not is_repair:
            fps_line = f"  视频帧率：{RECOMMENDED_VIDEO_FPS_NOTE}\n"
        else:
            fps_line = ""
        print(
            f"\n[aistudio_assist] 任务 {handoff['task_id']} ({tag})\n"
            f"  任务目录：{handoff['task_dir']}\n"
            f"  新窗链接：{handoff['new_chat_url']}\n"
            f"  附件清单：{handoff['attachments_file']} ({handoff['attachments_count']} 个, {handoff['attachments_mb']} MB)\n"
            f"{fps_line}"
            f"  复制词稿：{handoff['repair_file'] if is_repair else handoff['prompt_file']}\n"
            f"  粘贴回包：{handoff['reply_file']}\n",
            file=sys.stderr,
            flush=True,
        )

    def _parse_reply(self, req: AdapterRequest, task_dir: Path, reply_file: Path, raw: bytes) -> AdapterResponse:
        model = (req.model_hint or self.model_hint).strip() or DEFAULT_AISTUDIO_MODEL
        session = SessionHandle(backend_id=self.backend_id, url=str(task_dir), model=model)
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise AdapterStopError(
                Code.JSON_EXTRACT_FAILED,
                "回包文件须为 UTF-8 编码文本",
                retryable_candidate=True,
                session=session,
            ) from exc
        try:
            blocks = extract_json_blocks(text, req.expected_json_blocks)
        except AdapterStopError as exc:
            raise AdapterStopError(
                exc.code,
                exc.message,
                retryable_candidate=True,
                session=session,
            ) from exc
        raw_archive = write_text_atomic(task_dir / "05_ACCEPTED_RAW.txt", text)
        norm_payload = blocks[0] if len(blocks) == 1 else blocks
        norm_archive = write_text_atomic(
            task_dir / "05_ACCEPTED_NORMALIZED.json",
            json.dumps(norm_payload, ensure_ascii=False, indent=2) + "\n",
        )
        return AdapterResponse(
            raw_text=text,
            json_blocks=blocks,
            agent_name=self.backend_id,
            run_id=new_run_id(),
            artifacts={
                "reply_file": str(reply_file),
                "accepted_raw": str(raw_archive),
                "accepted_normalized": str(norm_archive),
                "task_dir": str(task_dir),
            },
            session=session,
            model=model,
        )

    def _collect(self, req: AdapterRequest, task_dir: Path, reply_file: Path, handoff: dict[str, object], *, is_repair: bool) -> AdapterResponse:
        self._print_banner(handoff, is_repair=is_repair)
        raw_now = reply_file.read_bytes() if reply_file.is_file() else b""
        if self.assist_mode == "step":
            if not raw_now.decode("utf-8-sig", errors="replace").strip():
                raise AdapterStopError(
                    Code.AWAITING_HUMAN_REPLY,
                    f"已生成分块任务包，请按 {handoff['readme_file']} 在原生 AI Studio 页面运行并把 JSON 保存至 {reply_file} 后重跑同一命令。",
                    details=handoff,
                )
            return self._parse_reply(req, task_dir, reply_file, raw_now)

        if not raw_now.strip() and not self.no_open and hasattr(os, "startfile"):
            try:
                os.startfile(task_dir)
            except OSError:
                pass

        deadline = time.monotonic() + req.timeout_sec
        seen = None
        since = None
        while True:
            try:
                before = reply_file.stat()
                raw = reply_file.read_bytes()
                after = reply_file.stat()
                key = (after.st_size, after.st_mtime_ns, raw) if (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns) and raw.decode("utf-8-sig", errors="replace").strip() else None
            except FileNotFoundError:
                key = None
            now = time.monotonic()
            if key != seen:
                seen, since = key, now
            if seen is not None and now - since >= self.stable_sec:
                return self._parse_reply(req, task_dir, reply_file, seen[2])
            if now >= deadline:
                raise AdapterStopError(
                    Code.GENERATION_TIMEOUT,
                    f"等待人工回包超时：{reply_file}",
                    details=handoff,
                )
            time.sleep(self.poll_interval)

    def run(self, req: AdapterRequest, session: SessionHandle | None = None) -> AdapterResponse:
        task_dir, reply_file, handoff = self._prepare_task_dir(req)
        return self._collect(req, task_dir, reply_file, handoff, is_repair=False)

    def follow_up(self, session: SessionHandle, correction_prompt: str, req: AdapterRequest) -> AdapterResponse:
        if req.expected_output is None:
            raise AdapterStopError(Code.SELECTOR_BROKEN, "aistudio_assist 返修缺少 expected_output")
        reply_file = Path(req.expected_output).resolve()
        task_dir = reply_file.parent
        if session.backend_id != self.backend_id or Path(session.url).resolve() != task_dir or session.corrections:
            raise AdapterStopError(Code.SUBMISSION_UNCERTAIN, "返修回包与原任务卡不一致")
        rejected = task_dir / "04_REJECTED_ATTEMPT_1.txt"
        # Archive attempt 1 and reset reply file only once when entering repair mode.
        if not rejected.exists() and reply_file.is_file() and reply_file.read_bytes().strip():
            write_text_atomic(rejected, reply_file.read_text(encoding="utf-8-sig", errors="replace"))
            reply_file.write_text("", encoding="utf-8")
            for stale in (task_dir / "05_ACCEPTED_RAW.txt", task_dir / "05_ACCEPTED_NORMALIZED.json"):
                if stale.is_file():
                    stale.unlink()
        if rejected.is_file() and reply_file.is_file() and reply_file.read_text(encoding="utf-8-sig", errors="replace") == rejected.read_text(encoding="utf-8"):
            write_text_atomic(reply_file, "")
        task_dir, reply_file, handoff = self._prepare_task_dir(req, repair_prompt=correction_prompt)
        return self._collect(req, task_dir, reply_file, handoff, is_repair=True)
