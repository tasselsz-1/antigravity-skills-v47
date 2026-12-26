from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from ext_collab.adapters.base import (
    AdapterErrorCode as Code, AdapterResponse, AdapterStopError,
    BaseAdapter, extract_json_blocks, new_run_id,
)


class DesktopAssistAdapter(BaseAdapter):
    backend_id = "desktop_assist"

    def __init__(self, *, no_open=False, poll_interval=0.25, stable_sec=1.0):
        self.no_open = no_open
        self.poll_interval = poll_interval
        self.stable_sec = stable_sec

    def doctor(self):
        return {"passed": True, "backend": self.backend_id, "manual": True}

    def run(self, req, session=None):
        if req.expected_output is None or not req.attachments:
            raise AdapterStopError(Code.SELECTOR_BROKEN, "桌面辅助需要附件和明确的回包路径")
        target = Path(req.expected_output)
        directory = Path(req.attachments[0]).parent
        print(f"桌面辅助 {req.task_id}\n附件目录：{directory}\n"
              f"回包路径：{target}\n{req.prompt_text}", file=sys.stderr, flush=True)
        if not self.no_open and hasattr(os, "startfile"):
            try:
                os.startfile(directory)
            except OSError as exc:
                print(f"请手工打开附件目录：{exc}", file=sys.stderr, flush=True)
        deadline = time.monotonic() + req.timeout_sec
        seen = None
        since = None
        while True:
            try:
                before = target.stat()
                raw = target.read_bytes()
                after = target.stat()
                initial = (before.st_size, before.st_mtime_ns)
                final = (after.st_size, after.st_mtime_ns)
                key = (final, raw) if initial == final and raw else None
            except (FileNotFoundError, PermissionError):
                key = None
            now = time.monotonic()
            if key != seen:
                seen, since = key, now
            if seen is not None and now - since >= self.stable_sec:
                try:
                    text = raw.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise AdapterStopError(Code.JSON_EXTRACT_FAILED, "回包文件须为 UTF-8") from exc
                blocks = extract_json_blocks(text, req.expected_json_blocks)
                return AdapterResponse(text, blocks, self.backend_id, new_run_id(),
                                       {"assisted_reply": str(target)})
            if now >= deadline:
                raise AdapterStopError(Code.GENERATION_TIMEOUT, f"尚未收到稳定回包：{target}")
            time.sleep(self.poll_interval)
