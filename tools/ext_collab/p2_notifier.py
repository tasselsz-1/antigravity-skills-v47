"""Review contact sheets and optional local QQ delivery for the P2 desk."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path

from ext_collab import agent_board
from ext_collab.autopilot_state import file_lock
from ext_collab.common import read_json, utc_now_iso, write_json_atomic


_ENV_FILE = Path(__file__).resolve().parents[2] / "qq_bot" / ".env"
_HISTORY_LOCK = threading.RLock()
_STATUSES = {"review": "waiting", "breaker": "error", "error": "error", "complete": "done"}


def _label_font(size):
    from PIL import ImageFont

    for filename in ("msyh.ttc", "simhei.ttf", "NotoSansCJK-Regular.ttc",
                     "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(filename, size)
        except OSError:
            continue
    return ImageFont.load_default()


def build_review_compare_sheet(ref_paths, candidate_paths, out_path, title="") -> Path:
    """Create a PNG with one reference on the left and four untrimmed numbered previews."""
    from PIL import Image, ImageDraw, ImageOps

    refs = list(ref_paths)
    choices = list(candidate_paths)
    if not refs or len(choices) != 4:
        raise ValueError("需要原片净参考和四张候选图")
    cell = 1024
    gap = 16
    header = 74 if title else 0
    canvas = Image.new("RGB", (3 * cell + 4 * gap, 2 * cell + 3 * gap + header), "#182027")
    draw = ImageDraw.Draw(canvas)
    font = _label_font(36)
    if title:
        draw.text((gap, gap), agent_board.sanitize_text(title, 100), font=font, fill="white")
    for index, source in enumerate([refs[0], *choices]):
        column = 0 if index == 0 else 1 + (index - 1) % 2
        row = 0 if index == 0 else (index - 1) // 2
        x = gap + column * (cell + gap)
        y = header + gap + row * (cell + gap)
        height = 2 * cell + gap if index == 0 else cell
        label = "REF 原片净参考" if index == 0 else f"#{index}"
        draw.rectangle((x, y, x + cell - 1, y + height - 1), fill="#080b0d")
        with Image.open(source) as image:
            photo = ImageOps.exif_transpose(image).convert("RGB")
            fitted = ImageOps.contain(photo, (cell, height - 64), Image.Resampling.LANCZOS)
        offset_y = y + 64 if index == 0 else y + 64 + (height - 64 - fitted.height) // 2
        canvas.paste(fitted, (x + (cell - fitted.width) // 2, offset_y))
        width = int(draw.textlength(label, font=font)) + 36
        draw.rectangle((x, y, x + width, y + 58), fill="#ffd740")
        draw.text((x + 16, y + 3), label, font=font, fill="black")
    destination = Path(out_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=destination.parent, prefix=".compare-")
    try:
        with os.fdopen(fd, "wb") as stream:
            canvas.save(stream, format="PNG")
        os.replace(temp_name, destination)
    finally:
        Path(temp_name).unlink(missing_ok=True)
    return destination


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_bot_config(path):
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return {}
    config = {}
    for line in lines:
        key, sep, val = line.strip().partition("=")
        key = key.strip()
        if sep and key in {"NOTIFY_TOKEN", "NOTIFY_PORT", "NOTIFY_HOST"}:
            config[key] = val.strip().strip("'\"")
    return config


class P2Notifier:
    def __init__(self, paths, *, board_path=None, env_path=None, dedup_seconds=120, opener=None):
        self.paths = paths
        self.history_path = paths.handoff_dir / "p2_notification_history.json"
        self.board_path = board_path
        self.env_path = Path(env_path) if env_path is not None else _ENV_FILE
        self.dedup_seconds = dedup_seconds
        # Keep a local bot token off proxies and redirect targets.
        self.opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        ).open

    def _post_qq(self, config, text, image_path):
        token = config.get("NOTIFY_TOKEN", "")
        if not token:
            return
        host = config.get("NOTIFY_HOST") or "127.0.0.1"
        try:
            if host.lower() != "localhost":
                addr = ipaddress.ip_address(host.strip("[]"))
                if not addr.is_loopback:
                    return
                host = f"[{addr}]" if addr.version == 6 else str(addr)
            port = int(config.get("NOTIFY_PORT") or "18765")
            if not 1 <= port <= 65535:
                return
            payload = {"text": text}
            if image_path:
                payload["image_path"] = image_path
            request = urllib.request.Request(
                f"http://{host}:{port}/notify",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json; charset=utf-8", "X-Notify-Token": token},
            )
            with self.opener(request, timeout=5):
                pass
        except (OSError, ValueError, HTTPException, urllib.error.URLError):
            return

    def notify(self, kind, text, *, image_path=None, unit_id="", dedup_key=None) -> bool:
        config = _read_bot_config(self.env_path)
        token = config.get("NOTIFY_TOKEN")

        def clean(value, limit=2000):
            value = str(value)
            if token:
                value = value.replace(token, "[REDACTED]")
            return agent_board.sanitize_text(value, limit)

        kind, unit_id, text = clean(kind, 80), clean(unit_id, 180), clean(text, 6000)
        image_path = clean(Path(image_path).resolve()) if image_path else None
        identity = dedup_key if dedup_key is not None else (text, image_path)
        key = hashlib.sha256(repr((kind, unit_id, identity)).encode("utf-8")).hexdigest()
        with _HISTORY_LOCK, file_lock(self.history_path.with_suffix(".lock")):
            history = read_json(self.history_path, [])
            now = time.time()
            if any(row["key"] == key and now - row["unix_time"] < self.dedup_seconds for row in reversed(history)):
                return False
            event = agent_board.append_board_event(
                worker="local_script", stage="P2", episode=self.paths.episode,
                status=_STATUSES.get(kind, "info"), title=text.splitlines()[0][:160] if text else kind,
                task=unit_id, output_preview=text, artifacts=[image_path] if image_path else [],
                path=self.board_path,
            )
            history.append({"key": key, "event_id": event["id"], "unix_time": now, "ts": utc_now_iso(),
                            "kind": kind, "unit_id": unit_id, "text": text, "image_path": image_path})
            write_json_atomic(self.history_path, history)
        self._post_qq(config, text, image_path)
        return True

    def notify_review(self, unit_id, candidates, *, image_path, recommended_index=None) -> bool:
        choices = sorted(candidates, key=lambda item: item["index"])
        if [item["index"] for item in choices] != [1, 2, 3, 4]:
            raise ValueError("待审通知必须包含四张候选图的独立理由")
        lines = [f"{self.paths.episode} · {unit_id} 需要人工复核"]
        if recommended_index is not None:
            lines.append(f"审图推荐 #{recommended_index}")
        for choice in choices:
            reason = agent_board.sanitize_text(str(choice["reason"]), 900)
            lines.append(f"#{choice['index']}　{choice['score']}/30　{reason}")
        return self.notify("review", "\n".join(lines), unit_id=unit_id, image_path=image_path)
