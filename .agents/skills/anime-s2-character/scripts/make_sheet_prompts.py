# -*- coding: utf-8 -*-
"""第二步设定图提示词生成器（支持 --only-missing 单集增量模式，保护已封板老资产）。

用法：
  # 仅给 refs/ 中尚未出图的新角色/新场景输出提示词（推荐跨集增量使用）
  python make_sheet_prompts.py "<SERIES目录>" --only-missing

  # 定向给指定 id 输出提示词
  python make_sheet_prompts.py "<SERIES目录>" --ids hero_a,new_park

  # 输出全量设定图提示词
  python make_sheet_prompts.py "<SERIES目录>" --all
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8")

CUT = "———————— 以下整段复制 ————————"
IMAGE_CLEAN = (
    "画面干净通透，色块与渐变平滑，轮廓清晰自然，材质细节有序且符合真实尺度；"
    "保留必要的自然纹理，避免脏点、随机颗粒、彩色噪声、暗部噪点、斑驳污渍、压缩伪影、"
    "过度锐化光晕及涂抹感；背景与纯色区域洁净，不额外添加胶片颗粒或砂砾纹理。\n"
    "不出现任何水印、AI 生成字样、平台或工具标识、品牌 Logo、作者签名、角标、二维码"
    "或其他非用户明确要求的标识性元素。"
)


def image_style(s: dict) -> str:
    return re.sub(r"(?i)\b[248]k\b", "1K", s.get("sheet_style", ""))


def write_prompt(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    print(f"写好了：{path}")


def should_emit(series_dir: Path, item: dict, only_missing: bool, filter_ids: set[str]) -> bool:
    iid = item.get("id", "")
    if filter_ids and iid not in filter_ids:
        return False
    ref = (item.get("ref") or "").strip()
    if only_missing and ref and (series_dir / ref).is_file():
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="生成角色/群体/场景设定图提示词（默认支持增量仅缺口模式）")
    parser.add_argument("series", help="SERIES 目录（含 series.json）")
    parser.add_argument("--only-missing", action="store_true", help="跳过 refs/ 中已存在的封板资产（增量模式）")
    parser.add_argument("--all", action="store_true", help="输出 series.json 中所有资产提示词")
    parser.add_argument("--ids", default="", help="仅输出指定 ID（逗号分隔）")
    args = parser.parse_args()

    series_dir = Path(args.series).expanduser().resolve()
    sj = series_dir / "series.json"
    if not sj.is_file():
        sys.exit(f"❌ 未找到 series.json: {sj}")
    s = json.loads(sj.read_text(encoding="utf-8"))
    out_dir = series_dir / "prompts"
    filter_ids = {x.strip() for x in args.ids.split(",") if x.strip()}
    only_missing = args.only_missing or (not args.all and not filter_ids)

    emitted = 0
    skipped = 0

    for c in s.get("characters", []):
        if not should_emit(series_dir, c, only_missing, filter_ids):
            skipped += 1
            continue
        exp = "、".join(c.get("expressions") or ["开心", "惊吓", "生气", "委屈", "得意", "思考"])
        pos = "、".join(c.get("poses") or ["站着", "奔跑", "抱东西", "挥手"])
        ne, npos = len(c.get("expressions") or [1] * 6), len(c.get("poses") or [1] * 4)
        body = (
            f"角色设定图，同一个角色的全身三视图（正面、侧面、背面）、{ne} 个不同表情（{exp}）、"
            f"{npos} 个动作姿势（{pos}）和剪影，纯白无底背景，排版干净。\n"
            f"角色：{c['look']}。\n{image_style(s)}\n{IMAGE_CLEAN}"
        )
        ratio = s.get("sheet_ratio") or s.get("ratio", "16:9")
        head = f"【角色设定生图｜Codex ImageGen 1K / AGY 本地生图 / Google Flow 1K｜比例 {ratio}｜落盘存为 {c['ref']}】"
        write_prompt(out_dir / f"设定_{c['name']}.txt", f"{head}\n{CUT}\n\n{body}")
        emitted += 1

    for g in s.get("groups", []):
        if not g.get("ref"):
            continue
        if not should_emit(series_dir, g, only_missing, filter_ids):
            skipped += 1
            continue
        body = (
            f"群体角色设定图：{g['look']}。画出 5 个不同动态姿势，纯白无底背景，外形统一，排版干净。\n"
            f"{image_style(s)}\n{IMAGE_CLEAN}"
        )
        ratio = s.get("sheet_ratio") or s.get("ratio", "16:9")
        head = f"【群体设定生图｜Codex ImageGen 1K / AGY 本地生图 / Google Flow 1K｜比例 {ratio}｜落盘存为 {g['ref']}】"
        write_prompt(out_dir / f"设定_{g['name']}.txt", f"{head}\n{CUT}\n\n{body}")
        emitted += 1

    for sc in s.get("scenes", []):
        if not sc.get("ref"):
            continue
        if not should_emit(series_dir, sc, only_missing, filter_ids):
            skipped += 1
            continue
        body = (
            f"场景设定图，画面中没有任何角色：{sc['name']}，{sc['look']}。温馨真实、富有生活烟火气的全景构图"
            f"（符合现实户型与家具尺寸比例，严禁画成空旷毛坯大展厅），"
            f"遵循表演区与锚点区生态位分离并留出顺畅站位通道，{s.get('style', '')}"
            f"画面完全干净无任何文字、标签或水印。\n{IMAGE_CLEAN}"
        )
        head = f"【场景母图生图｜Codex ImageGen 1K / AGY 本地生图 / Google Flow 1K｜比例 {s.get('ratio', '16:9')}｜落盘存为 {sc['ref']}】"
        write_prompt(out_dir / f"场景_{sc['name']}.txt", f"{head}\n{CUT}\n\n{body}")
        emitted += 1

    print(f"\n完成：输出 {emitted} 份提示词，跳过已封板可复用资产 {skipped} 项。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
