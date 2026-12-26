"""peek_json: 只取需要的字段，避免 read_file 整读大 JSON / JSONL 撑爆上下文。

用法:
  # 1) 看结构（只列键名/类型/长度，不输出值）
  python tools/peek_json.py keys  <file.json> [--depth 3]
  # 2) 按点路径取值（支持 * 通配与数字下标）
  python tools/peek_json.py get   <file.json> steps.w2.status steps.*.status
  # 3) JSONL 按字段筛选（只出指定列，可过滤、取尾部）
  python tools/peek_json.py jsonl <file.jsonl> --fields id,status,title --where status=failed --tail 10
  # 4) JSONL 统计某字段分布
  python tools/peek_json.py count <file.jsonl> status

所有输出单值截断到 --max 字符（默认 200），保证返回体积可控。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterator

sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]


def short(v: Any, n: int) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + f"...(+{len(s) - n})"


def outline(v: Any, depth: int, ind: int = 0, key: str = "$") -> Iterator[str]:
    pad = "  " * ind
    if isinstance(v, dict):
        yield f"{pad}{key}: dict[{len(v)}]"
        if depth > 0:
            for k, sub in v.items():
                yield from outline(sub, depth - 1, ind + 1, k)
    elif isinstance(v, list):
        yield f"{pad}{key}: list[{len(v)}]"
        if depth > 0 and v:
            yield from outline(v[0], depth - 1, ind + 1, "[0]")
    else:
        yield f"{pad}{key}: {type(v).__name__} = {short(v, 60)}"


def resolve(v: Any, parts: list[str], prefix: str = "") -> Iterator[tuple[str, Any]]:
    if not parts:
        yield prefix or "$", v
        return
    head, rest = parts[0], parts[1:]
    if head == "*":
        items = v.items() if isinstance(v, dict) else enumerate(v) if isinstance(v, list) else []
        for k, sub in items:
            yield from resolve(sub, rest, f"{prefix}.{k}" if prefix else str(k))
    elif isinstance(v, dict) and any(".".join(parts[:i]) in v for i in range(len(parts), 0, -1)):
        # 键名本身可能含点（如 "w2.p01of07"），优先匹配最长键
        i = next(i for i in range(len(parts), 0, -1) if ".".join(parts[:i]) in v)
        k = ".".join(parts[:i])
        yield from resolve(v[k], parts[i:], f"{prefix}.{k}" if prefix else k)
    elif isinstance(v, list) and head.lstrip("-").isdigit() and -len(v) <= int(head) < len(v):
        yield from resolve(v[int(head)], rest, f"{prefix}.{head}" if prefix else head)


def iter_jsonl(p: Path) -> Iterator[dict]:
    with p.open(encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["keys", "get", "jsonl", "count"])
    ap.add_argument("file")
    ap.add_argument("paths", nargs="*")
    ap.add_argument("--depth", type=int, default=2)
    ap.add_argument("--fields", default="")
    ap.add_argument("--where", action="append", default=[], help="key=value，可多次")
    ap.add_argument("--tail", type=int, default=0)
    ap.add_argument("--max", type=int, default=200)
    a = ap.parse_args()
    p = Path(a.file)

    if a.cmd in ("keys", "get"):
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        if a.cmd == "keys":
            print("\n".join(outline(data, a.depth)))
        else:
            for path in a.paths:
                for k, v in resolve(data, path.split(".")):
                    print(f"{k} = {short(v, a.max)}")
        return 0

    rows = list(iter_jsonl(p))
    conds = [w.split("=", 1) for w in a.where]
    rows = [r for r in rows if all(str(r.get(k)) == val for k, val in conds)]
    if a.cmd == "count":
        for val, n in Counter(str(r.get(a.paths[0])) for r in rows).most_common():
            print(f"{n:>5}  {val}")
        return 0
    if a.tail:
        rows = rows[-a.tail:]
    fields = [f for f in a.fields.split(",") if f]
    print(f"# {len(rows)} rows")
    for r in rows:
        sel = {f: r.get(f) for f in fields} if fields else r
        print(short(sel, a.max * max(1, len(fields))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
