# -*- coding: utf-8 -*-
"""第二步单集增量资产登记与核验器（Reuse-or-Create）。

用法：
  # 1) 查看当前 series.json 已封板的全部角色/群体/场景/音色资产
  python asset_registry.py audit "<SERIES目录>"

  # 2) 按本集出场名单做增量对比：哪些复用(REUSE)、哪些缺图(MISSING_FILE)、哪些需新建(CREATE_NEW)
  python asset_registry.py plan "<SERIES目录>" --chars "hero_a,doudou,new_kid" --scenes "living_room,park"

  # 3) 校验 series.json 与全部 refs/、voice_ref 文件完整有效
  python asset_registry.py verify "<SERIES目录>" --target h3
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PIL import Image

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")

RATIOS = {"16:9", "9:16", "1:1", "4:3"}


def load_series(series_dir: Path) -> dict:
    sj = series_dir / "series.json"
    if not sj.is_file():
        raise FileNotFoundError(f"未找到 series.json: {sj}（请先运行 setup_check.py）")
    data = json.loads(sj.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("series.json 顶层必须为 JSON 对象")
    return data


def split_csv(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if x.strip()]


def check_file(series_dir: Path, rel: str, verify_image: bool = False) -> tuple[bool, str]:
    if not rel or not isinstance(rel, str):
        return False, "未填写相对路径"
    p = Path(rel)
    if p.is_absolute() or p.drive:
        return False, f"禁止绝对路径: {rel}"
    full = (series_dir / p).resolve()
    try:
        full.relative_to(series_dir.resolve())
    except ValueError:
        return False, f"路径越出 SERIES 目录: {rel}"
    if not full.is_file() or full.stat().st_size <= 0:
        return False, f"文件缺失或为空: {rel}"
    if verify_image:
        try:
            with Image.open(full) as im:
                im.verify()
        except Exception as exc:
            return False, f"图片损坏 ({rel}): {exc}"
    return True, str(full)


def cmd_audit(args) -> int:
    series_dir = Path(args.series).expanduser().resolve()
    s = load_series(series_dir)
    print(f"=== 资产库盘点: {s.get('title', series_dir.name)} ({series_dir}) ===")
    print(f"画幅: {s.get('ratio', '未设')} | 有声: {s.get('dialogue', False)} | scale_rule: {'已锁' if s.get('scale_rule') else '缺失'}")
    for key, label in (("characters", "角色"), ("groups", "群体"), ("scenes", "场景")):
        items = s.get(key) or []
        print(f"\n[{label} · 共 {len(items)} 项]")
        for it in items:
            ref = (it.get("ref") or "").strip()
            ok, msg = check_file(series_dir, ref, verify_image=False) if ref else (False, "无设定图ref")
            mark = "✅ 可复用" if ok else f"⚠️ 缺图({msg})"
            v_str = ""
            if it.get("voice_ref"):
                v_ok, _ = check_file(series_dir, it["voice_ref"])
                v_str = f" | voice_ref={'✅' if v_ok else '❌'}({it['voice_ref']})"
            print(f"  - {it.get('id')} ({it.get('name')}): {ref or '(空)'} -> {mark}{v_str}")

    # 扫描 refs/ 下额外的多人物联图
    refs_dir = series_dir / "refs"
    composites = sorted(p.name for p in refs_dir.glob("*多人物合一*") if p.is_file()) if refs_dir.is_dir() else []
    print(f"\n[多人物身高联图 · 共 {len(composites)} 张]")
    for name in composites:
        print(f"  - refs/{name}")
    return 0


def cmd_plan(args) -> int:
    series_dir = Path(args.series).expanduser().resolve()
    s = load_series(series_dir)
    buckets = {
        "characters": split_csv(args.chars),
        "groups": split_csv(args.groups),
        "scenes": split_csv(args.scenes),
    }
    plan = {"series": str(series_dir), "reuse": [], "missing_file": [], "create_new": []}
    for key, req_ids in buckets.items():
        by_id = {it.get("id"): it for it in (s.get(key) or []) if it.get("id")}
        for rid in req_ids:
            if rid not in by_id:
                plan["create_new"].append({"kind": key, "id": rid})
            else:
                it = by_id[rid]
                ref = (it.get("ref") or "").strip()
                ok, reason = check_file(series_dir, ref, verify_image=False) if ref else (False, "未填ref")
                entry = {"kind": key, "id": rid, "name": it.get("name"), "ref": ref}
                if ok:
                    plan["reuse"].append(entry)
                else:
                    entry["reason"] = reason
                    plan["missing_file"].append(entry)

    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    print("=== 单集增量资产规划（Reuse-or-Create）===")
    print(f"✅ 直接复用（禁止重画）: {len(plan['reuse'])} 项")
    for x in plan["reuse"]:
        print(f"   - [{x['kind']}] {x['id']} ({x['name']}) -> {x['ref']}")
    print(f"🟡 已登记但缺图（需补画）: {len(plan['missing_file'])} 项")
    for x in plan["missing_file"]:
        print(f"   - [{x['kind']}] {x['id']} ({x['name']}) -> {x['reason']}")
    print(f"🆕 本集全新资产（先追加进 series.json 再出图）: {len(plan['create_new'])} 项")
    for x in plan["create_new"]:
        print(f"   - [{x['kind']}] {x['id']}")
    return 0


def cmd_verify(args) -> int:
    series_dir = Path(args.series).expanduser().resolve()
    s = load_series(series_dir)
    errors: list[str] = []

    if s.get("ratio", "16:9") not in RATIOS:
        errors.append(f"ratio 非法: {s.get('ratio')}（须为 {sorted(RATIOS)}）")
    if not isinstance(s.get("style"), str) or not s["style"].strip():
        errors.append("series.json 缺少 style")
    if not isinstance(s.get("dialogue", False), bool):
        errors.append("series.json dialogue 须为布尔值")
    if args.target == "h3":
        if "dialogue" not in s:
            errors.append("H3 目标要求 series.json 显式声明 dialogue")
        if not isinstance(s.get("scale_rule"), str) or not s["scale_rule"].strip():
            errors.append("H3 目标要求 series.json 具备非空 scale_rule")

    for key in ("characters", "groups", "scenes"):
        items = s.get(key) or []
        if not isinstance(items, list):
            errors.append(f"{key} 必须为数组")
            continue
        seen = set()
        for it in items:
            iid = it.get("id")
            if not iid or not isinstance(iid, str):
                errors.append(f"{key} 存在缺少 id 的条目")
                continue
            if iid in seen:
                errors.append(f"{key} 存在重复 id: {iid}")
            seen.add(iid)
            for req in ("name", "look"):
                if not isinstance(it.get(req), str) or not it[req].strip():
                    errors.append(f"{key}.{iid} 缺少 {req}")
            ref = (it.get("ref") or "").strip()
            if key == "characters":
                if not ref:
                    errors.append(f"角色 {iid} 缺少 ref")
                if args.target == "h3" and (not isinstance(it.get("brief"), str) or not it["brief"].strip()):
                    errors.append(f"H3 目标要求角色 {iid} 具备非空 brief")
            if ref:
                ok, msg = check_file(series_dir, ref, verify_image=True)
                if not ok:
                    errors.append(f"{key}.{iid} 参考图异常: {msg}")
            if it.get("voice_ref"):
                ok, msg = check_file(series_dir, it["voice_ref"], verify_image=False)
                if not ok:
                    errors.append(f"{key}.{iid} 音色参考异常: {msg}")

    if not (series_dir / "characters") and not (s.get("characters")):
        errors.append("series.json 至少需要 1 个角色")

    if errors:
        print("❌ 第二步资产核验 FAIL：", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(
        f"✅ PASS | series={series_dir} | target={args.target} | "
        f"characters={len(s.get('characters', []))} | groups={len(s.get('groups', []))} | scenes={len(s.get('scenes', []))}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="第二步单集增量资产管理与硬校验")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_audit = sub.add_parser("audit", help="盘点当前 series.json 与 refs/ 已封板资产")
    p_audit.add_argument("series")
    p_audit.set_defaults(func=cmd_audit)

    p_plan = sub.add_parser("plan", help="对比本集出场名单与现有库，区分复用与新建")
    p_plan.add_argument("series")
    p_plan.add_argument("--chars", default="", help="本集出场角色 ID，逗号分隔")
    p_plan.add_argument("--groups", default="", help="本集出场群体 ID，逗号分隔")
    p_plan.add_argument("--scenes", default="", help="本集使用场景 ID，逗号分隔")
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_plan)

    p_ver = sub.add_parser("verify", help="硬校验 series.json 与全部引用图片/音频")
    p_ver.add_argument("series")
    p_ver.add_argument("--target", choices=("h3", "jimeng"), default="h3")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(f"FAIL | {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
