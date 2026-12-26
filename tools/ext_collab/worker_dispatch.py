"""Streaming worker dispatch for the external collaboration board.

Run directly or with:
    python -m tools.ext_collab.worker_dispatch --help

Library dispatch functions return a JSON-serializable result and do not raise
ordinary operational exceptions. API dependencies are imported lazily.
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Mapping
import uuid

# Support both the repository's Windows installation and relocated checkouts.
if __package__ in (None, ""):
    _root = Path(__file__).resolve().parents[2]
    for _path in (
        str(_root),
        str(_root / "tools"),
        r"<WORKSPACE_ROOT>",
        r"<WORKSPACE_ROOT>\tools",
    ):
        if _path not in sys.path:
            sys.path.insert(0, _path)

from ext_collab.agent_board import append_board_event, sanitize_text


__all__ = ["dispatch_gpt_api", "main"]

Tokens = dict[str, int]
Operation = Callable[[], tuple[str, Tokens]]
_WORKERS = (
    "gpt-api",
    "agy_master",
    "gemini_official",
    "codex_mcp",
    "local_script",
)


class _DispatchError(RuntimeError):
    """An error with a deliberately credential-free public message."""


def _tokens(prompt: Any = 0, completion: Any = 0, total: Any = None) -> Tokens:
    def count(value: Any) -> int:
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    p, c = count(prompt), count(completion)
    return {
        "prompt": p,
        "completion": c,
        "total": p + c if total is None else count(total),
    }


def _safe_text(value: Any) -> str:
    """Redact configured credentials before passing text to the board sanitizer."""
    text = str(value)
    for name in ("OPENAI_API_KEY", "GEMINI_RELAY_API_KEY"):
        secret = os.environ.get(name)
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return str(sanitize_text(text))


def _event(
    *,
    worker: str,
    model: str,
    title: str,
    task: str,
    status: str,
    run_id: str,
    episode: str | None,
    stage: str | None,
    duration_ms: int,
    tokens: Tokens,
    output_preview: str,
    artifacts: Iterable[str],
) -> None:
    append_board_event(
        worker=_safe_text(worker),
        model=_safe_text(model),
        title=_safe_text(title),
        task=_safe_text(task),
        status=status,
        run_id=_safe_text(run_id),
        episode=_safe_text(episode) if episode is not None else None,
        stage=_safe_text(stage) if stage is not None else None,
        duration_ms=duration_ms,
        tokens=dict(tokens),
        output_preview=_safe_text(output_preview[:2000]),
        artifacts=[_safe_text(path) for path in artifacts],
    )


def _write_output(path: str | os.PathLike[str], text: str) -> str:
    """Atomically replace an output file without leaving a partial result."""
    target = Path(path).expanduser().absolute()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = handle.name
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return str(target)


def _dispatch(
    operation: Operation,
    *,
    worker: str,
    model: str,
    title: str,
    task: str,
    episode: str | None,
    stage: str | None,
    run_id: str | None,
    artifacts: Iterable[str] | None,
    out: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    identifier = run_id or uuid.uuid4().hex
    paths = [os.fspath(path) for path in (artifacts or ())]
    started = time.monotonic()
    result: dict[str, Any] = {
        "ok": False,
        "worker": worker,
        "model": model,
        "run_id": identifier,
        "text": "",
        "duration_ms": 0,
        "tokens": _tokens(),
        "artifacts": paths,
    }

    def emit(status: str, preview: str) -> None:
        _event(
            worker=worker,
            model=model,
            title=title,
            task=task,
            status=status,
            run_id=identifier,
            episode=episode,
            stage=stage,
            duration_ms=result["duration_ms"],
            tokens=result["tokens"],
            output_preview=preview,
            artifacts=paths,
        )

    # A missing running event must never be followed by an untracked API call.
    try:
        emit("running", "")
    except Exception:
        result["duration_ms"] = round((time.monotonic() - started) * 1000)
        result["error"] = "Could not record the running board event; API not called."
        return result

    try:
        text, usage = operation()
        result["text"] = text
        result["tokens"] = usage
        if out is not None:
            output_path = _write_output(out, text)
            result["out"] = output_path
            if output_path not in paths:
                paths.append(output_path)
        result["ok"] = True
    except Exception as exc:
        # Never expose SDK exception strings, response bodies, request URLs, or
        # headers: upstream errors can contain credentials.
        result["error"] = (
            str(exc)
            if isinstance(exc, _DispatchError)
            else f"Dispatch failed ({type(exc).__name__})."
        )
    finally:
        result["duration_ms"] = round((time.monotonic() - started) * 1000)
        try:
            emit(
                "done" if result["ok"] else "error",
                result["text"] if result["ok"] else result["error"],
            )
        except Exception:
            result["ok"] = False
            result["board_error"] = "Could not record the terminal board event."

    return result


def _validate(prompt: str, timeout: float) -> None:
    if not isinstance(prompt, str) or not prompt.strip():
        raise _DispatchError("A nonempty prompt is required.")
    if not math.isfinite(timeout) or timeout <= 0:
        raise _DispatchError("Timeout must be a positive, finite number.")


def _sse_data(lines: Iterable[str]) -> Iterable[str]:
    """Decode SSE events, including multiline data fields and EOF flushing."""
    fields: list[str] = []
    for line in lines:
        if not line:
            if fields:
                yield "\n".join(fields)
                fields.clear()
            continue
        if line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if field == "data":
            if separator and value.startswith(" "):
                value = value[1:]
            fields.append(value)
    if fields:
        yield "\n".join(fields)


def dispatch_gpt_api(
    prompt: str,
    *,
    system: str | None = None,
    model: str | None = None,
    timeout: float = 240,
    title: str = "GPT API dispatch",
    task: str = "",
    episode: str | None = None,
    stage: str | None = None,
    run_id: str | None = None,
    artifacts: Iterable[str] | None = None,
    out: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Dispatch an OpenAI-compatible request exclusively through streaming SSE."""
    selected_model = model or "gpt-6.3-astra"

    def operation() -> tuple[str, Tokens]:
        _validate(prompt, timeout)
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise _DispatchError("OPENAI_API_KEY is not configured.")

        from tools.openai_api_guard import make_guarded_httpx_client

        base_url = os.environ.get(
            "OPENAI_BASE_URL", "https://api.openai.com/v1"
        ).strip().rstrip("/")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload = {
            "model": selected_model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        pieces: list[str] = []
        usage = _tokens()
        completed = False

        with make_guarded_httpx_client(timeout=timeout) as hc:
            with hc.stream(
                "POST",
                f"{base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Accept": "text/event-stream",
                },
                json=payload,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise _DispatchError(
                        f"GPT API returned HTTP {response.status_code}."
                    )
                for data in _sse_data(response.iter_lines()):
                    if data.strip() == "[DONE]":
                        completed = True
                        break
                    try:
                        chunk = json.loads(data)
                    except (ValueError, TypeError):
                        raise _DispatchError("Invalid JSON in GPT SSE stream.") from None
                    if not isinstance(chunk, dict):
                        raise _DispatchError("Invalid GPT SSE event.")
                    if chunk.get("error"):
                        raise _DispatchError("GPT API reported a streaming error.")
                    metadata = chunk.get("usage")
                    if isinstance(metadata, dict):
                        usage = _tokens(
                            metadata.get("prompt_tokens"),
                            metadata.get("completion_tokens"),
                            metadata.get("total_tokens"),
                        )
                    for choice in chunk.get("choices") or ():
                        # Return only the first completion if the server sends more.
                        if choice.get("index", 0) != 0:
                            continue
                        delta = choice.get("delta") or {}
                        content = delta.get("content")
                        if isinstance(content, str):
                            pieces.append(content)
                        elif isinstance(content, list):
                            for part in content:
                                if isinstance(part, dict) and isinstance(
                                    part.get("text"), str
                                ):
                                    pieces.append(part["text"])

        if not completed:
            raise _DispatchError("GPT stream ended before its completion marker.")
        return "".join(pieces), usage

    return _dispatch(
        operation,
        worker="gpt_api",
        model=selected_model,
        title=title,
        task=task,
        episode=episode,
        stage=stage,
        run_id=run_id,
        artifacts=artifacts,
        out=out,
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=_WORKERS, required=True)
    parser.add_argument("--title", default="Worker dispatch")
    parser.add_argument("--task", default="")
    prompts = parser.add_mutually_exclusive_group()
    prompts.add_argument("--prompt")
    prompts.add_argument("--prompt-file", type=Path)
    parser.add_argument("--system")
    parser.add_argument("--model")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--episode")
    parser.add_argument("--stage")
    parser.add_argument("--timeout", type=float, default=240)
    parser.add_argument("--artifacts", nargs="*", default=[])
    parser.add_argument("--log-only", action="store_true")
    parser.add_argument("--status", default="done")
    parser.add_argument("--notify-supervisor", action="store_true", help="发包后自动挂单到本机 Supervisor MCP 供网页端审核与监察")
    parser.add_argument("--supervisor-job-id", default="", help="自定义 Supervisor 任务 ID")
    parser.add_argument("--supervisor-test-dir", default="", help="建议网页端运行 run_unittest 验收的测试目录")
    return parser


def _print_summary(result: Mapping[str, Any]) -> None:
    summary = dict(result)
    if summary.get("out"):
        summary["text_chars"] = len(summary.pop("text", ""))
    # Sanitize the entire serialized summary, including model and path strings.
    print(_safe_text(json.dumps(summary, ensure_ascii=True)))


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    identifier = uuid.uuid4().hex
    try:
        if args.log_only:
            _event(
                worker=args.worker.replace("-", "_"),
                model=args.model or "",
                title=args.title,
                task=args.task,
                status=args.status,
                run_id=identifier,
                episode=args.episode,
                stage=args.stage,
                duration_ms=0,
                tokens=_tokens(),
                output_preview=args.prompt or "",
                artifacts=args.artifacts,
            )
            result: dict[str, Any] = {
                "ok": True,
                "worker": args.worker.replace("-", "_"),
                "run_id": identifier,
                "status": args.status,
                "log_only": True,
            }
        else:
            dispatchers = {
                "gpt-api": dispatch_gpt_api,
            }
            if args.worker not in dispatchers:
                raise _DispatchError(
                    "This worker supports --log-only only; no API was called."
                )
            prompt = (
                args.prompt_file.read_text(encoding="utf-8-sig")
                if args.prompt_file is not None
                else args.prompt if args.prompt is not None else args.task
            )
            result = dispatchers[args.worker](
                prompt,
                system=args.system,
                model=args.model,
                timeout=args.timeout,
                title=args.title,
                task=args.task,
                episode=args.episode,
                stage=args.stage,
                run_id=identifier,
                artifacts=args.artifacts,
                out=args.out,
            )
    except Exception as exc:
        result = {
            "ok": False,
            "worker": args.worker.replace("-", "_"),
            "run_id": identifier,
            "error": (
                str(exc)
                if isinstance(exc, _DispatchError)
                else f"Command failed ({type(exc).__name__})."
            ),
        }
    auto_notify = args.notify_supervisor or os.environ.get("SUPERVISOR_AUTO_NOTIFY", "").strip().lower() in {"1", "true", "yes"}
    if auto_notify:
        try:
            from supervisor_mcp.client import notify_supervisor_job

            sup_jid = args.supervisor_job_id or f"wd_{args.worker.replace('-', '_')}_{identifier[:10]}"
            sup_stage = "READY_FOR_QC" if result.get("ok") else "FAILED"
            sup_res = notify_supervisor_job(
                job_id=sup_jid,
                title=f"[{args.worker}] {args.title}",
                job_type="worker_dispatch",
                work_dir=str(args.out.resolve().parent) if args.out else "",
                review_mode="text_only",
                require_review_gate=True,
                stage=sup_stage,
                payload={
                    "task_id": identifier,
                    "worker": args.worker,
                    "episode": args.episode or "",
                    "stage": args.stage or "",
                    "out_file": str(args.out.resolve()) if args.out else "",
                    "artifacts": [str(a) for a in (args.artifacts or [])],
                    "test_dir": args.supervisor_test_dir or "",
                    "dispatch_ok": bool(result.get("ok")),
                },
                best_effort=True,
            )
            result["supervisor"] = sup_res
        except Exception as sup_exc:
            result["supervisor"] = {"skipped": True, "reason": str(sup_exc)}
    _print_summary(result)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
