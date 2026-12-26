"""新增 Skill 引导器：解析 SKILL.md 生成 registry.yaml 草稿条目并当场执行冲突检查。"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sop_lint as lint  # noqa: E402
import sop_registry as reg  # noqa: E402

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_QUOTED_TRIGGER_RE = re.compile(r"[「“]([^「」“”\n]{2,24})[」”]")


def parse_skill_md(skill_dir: Path) -> dict[str, Any]:
    """解析 SKILL.md 的 YAML frontmatter 与触发词清单。"""
    md_path = skill_dir / "SKILL.md"
    if not md_path.is_file():
        raise FileNotFoundError(f"缺少 SKILL.md: {md_path}")
    raw = md_path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    m = _FRONTMATTER_RE.match(raw)
    if m:
        parsed = yaml.safe_load(m.group(1))
        if isinstance(parsed, dict):
            meta = parsed
    skill_id = str(meta.get("name") or skill_dir.name).strip()
    desc = str(meta.get("description") or "").strip()

    # 从 description 中“当用户说...”片段优先提取引号触发词，兜底扫全文 description
    trig_zone = desc.split("当用户说", 1)[1] if "当用户说" in desc else desc
    triggers: list[str] = []
    for t in _QUOTED_TRIGGER_RE.findall(trig_zone):
        t_clean = t.strip()
        if t_clean and t_clean not in triggers:
            triggers.append(t_clean)
    # 摘要：取第一句干净描述
    first_sent = re.split(r"[。！？\n]", desc, maxsplit=1)[0].strip()
    if len(first_sent) > 72:
        first_sent = first_sent[:72].rstrip("，、；： ") + "…"
    return {"id": skill_id, "description": desc, "summary": first_sent or skill_id, "triggers": triggers, "raw": raw}


def infer_model_roles(raw_text: str, models_data: dict[str, Any]) -> list[str]:
    """根据 SKILL.md 正文提及的已知模型名推断建议的 uses_models 角色。"""
    models = models_data.get("models") or {}
    roles = models_data.get("roles") or {}
    matched_models: set[str] = set()
    low = raw_text.lower()
    for mid, cfg in models.items():
        cands = [str(mid)]
        if isinstance(cfg, dict):
            if cfg.get("label"):
                cands.append(str(cfg["label"]))
            for al in cfg.get("aliases") or []:
                cands.append(str(al))
        if any(c.lower() in low for c in cands if len(c) >= 4):
            matched_models.add(str(mid))
    inferred: list[str] = []
    for rname, rspec in roles.items():
        if isinstance(rspec, dict) and str(rspec.get("use") or "") in matched_models:
            inferred.append(str(rname))
    return inferred


def build_draft_entry(
    skill_dir: Path,
    ws_root: Path,
    models_data: dict[str, Any],
    *,
    role: str = "extension",
    scope: str = "sop",
    stage: str | None = None,
    after: str | None = None,
    before: str | None = None,
    optional: bool = True,
    parallel_with: str | None = None,
    done_when: list[str] | None = None,
    consumes: list[str] | None = None,
    produces: list[str] | None = None,
    uses_models: list[str] | None = None,
    allow_global_duplicate: bool = False,
) -> dict[str, Any]:
    info = parse_skill_md(skill_dir)
    try:
        rel_path = skill_dir.resolve().relative_to(ws_root.resolve()).as_posix()
    except ValueError:
        rel_path = f"global:{info['id']}"

    entry: dict[str, Any] = {
        "id": info["id"],
        "path": rel_path,
        "role": role,
        "scope": scope,
        "status": "active",
        "summary": info["summary"],
        "triggers": info["triggers"],
    }
    if stage:
        entry["stage"] = stage
    if allow_global_duplicate:
        entry["allow_global_duplicate"] = True
    if role == "extension":
        ins: dict[str, Any] = {
            "after": after or "P3_DELIVERY_VERIFY",
            "before": before or "P4B_MASTER_VERIFY",
            "optional": bool(optional),
        }
        if parallel_with:
            ins["parallel_with"] = parallel_with
        entry["insert"] = ins
        entry["done_when"] = list(done_when or [])
    if consumes is not None:
        entry["consumes"] = list(consumes)
    if produces is not None:
        entry["produces"] = list(produces)
    entry["uses_models"] = list(uses_models) if uses_models is not None else infer_model_roles(info["raw"], models_data)
    return entry


def preview_conflicts(
    entry: dict[str, Any],
    ws_root: Path,
    sop_dir: Path,
    global_skills_dir: Path | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    """将草稿条目写入临时 sop 副本，当场跑 sop_lint 找出全部涉及该 Skill 的新增冲突与语义豁免。"""
    reg_data = reg.load_registry(sop_dir=sop_dir)
    existing_ids = {str(s.get("id")) for s in (reg_data.get("skills") or [])}
    exemption_notes: list[dict[str, Any]] = []
    for ex in reg_data.get("trigger_exemptions") or []:
        if entry["id"] in (ex.get("skills") or []):
            exemption_notes.append(ex)

    with tempfile.TemporaryDirectory(prefix="sop_add_skill_") as td:
        tmp_sop = Path(td)
        for p in sop_dir.iterdir():
            if p.is_file():
                shutil.copy2(p, tmp_sop / p.name)
        tmp_reg = yaml.safe_load((tmp_sop / "registry.yaml").read_text(encoding="utf-8"))
        skills = [s for s in (tmp_reg.get("skills") or []) if s.get("id") != entry["id"]]
        skills.append(entry)
        tmp_reg["skills"] = skills
        (tmp_sop / "registry.yaml").write_text(
            yaml.safe_dump(tmp_reg, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        rep = lint.run_lint(
            workspace_root=ws_root, sop_dir=tmp_sop, global_skills_dir=global_skills_dir,
            release_dir="", as_of_date=as_of, include_baseline=False,
        )

    sid = entry["id"]
    rel_skill = str(entry.get("path") or "")
    relevant = [
        f for f in rep["findings"]
        if sid in f.get("message", "") or (rel_skill and f.get("file", "").startswith(rel_skill))
        or f.get("code") in ("C01", "C02", "C03", "C04", "C05", "C06")
    ]
    return {
        "already_registered": sid in existing_ids,
        "findings": relevant,
        "errors": sum(1 for f in relevant if f["severity"] == "error"),
        "warnings": sum(1 for f in relevant if f["severity"] == "warning"),
        "matched_trigger_exemptions": exemption_notes,
    }


def append_entry_to_registry(entry: dict[str, Any], sop_dir: Path) -> None:
    reg_path = sop_dir / "registry.yaml"
    raw = reg_path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw) or {}
    if any(s.get("id") == entry["id"] for s in (data.get("skills") or [])):
        raise ValueError(f"Skill '{entry['id']}' 已在 registry.yaml 中登记，拒绝重复写入")
    snippet = yaml.safe_dump([entry], allow_unicode=True, sort_keys=False)
    indented = "\n".join(("  " + ln if ln.strip() else "") for ln in snippet.splitlines())
    sep = "\n\n" if not raw.endswith("\n\n") else ""
    reg_path.write_text(raw.rstrip("\n") + sep + indented + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="解析 SKILL.md 生成 registry.yaml 草稿条目并当场冲突检查")
    ap.add_argument("skill_path", type=str, help="新 Skill 目录路径（相对工作区或绝对路径）")
    ap.add_argument("--role", default="extension", choices=["extension", "runner", "library", "stage_owner", "auxiliary", "entry"])
    ap.add_argument("--scope", default="sop", choices=["sop", "external"])
    ap.add_argument("--stage", default=None)
    ap.add_argument("--after", default=None)
    ap.add_argument("--before", default=None)
    ap.add_argument("--required", action="store_true", help="将 extension 标为 optional: false")
    ap.add_argument("--parallel-with", default=None)
    ap.add_argument("--done-when", nargs="*", default=[])
    ap.add_argument("--consumes", nargs="*", default=None)
    ap.add_argument("--produces", nargs="*", default=None)
    ap.add_argument("--uses-models", nargs="*", default=None)
    ap.add_argument("--allow-global-duplicate", action="store_true")
    ap.add_argument("--apply", action="store_true", help="将草稿追加写入 sop/registry.yaml")
    ap.add_argument("--workspace", default=None)
    ap.add_argument("--sop-dir", default=None)
    ap.add_argument("--global-skills-dir", default=None)
    ap.add_argument("--as-of", default=None)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    s_dir = reg.get_sop_dir(args.sop_dir)
    ws = reg.get_workspace_root(sop_dir=s_dir, workspace_root=args.workspace)
    g_dir = Path(args.global_skills_dir).resolve() if args.global_skills_dir else None
    sp = Path(args.skill_path)
    if not sp.is_absolute():
        sp = (ws / sp).resolve()

    entry = build_draft_entry(
        sp, ws, reg.load_models(sop_dir=s_dir),
        role=args.role, scope=args.scope, stage=args.stage,
        after=args.after, before=args.before, optional=not args.required,
        parallel_with=args.parallel_with, done_when=args.done_when,
        consumes=args.consumes, produces=args.produces,
        uses_models=args.uses_models, allow_global_duplicate=args.allow_global_duplicate,
    )
    check = preview_conflicts(entry, ws, s_dir, global_skills_dir=g_dir, as_of=args.as_of)

    applied = False
    if args.apply:
        append_entry_to_registry(entry, s_dir)
        applied = True

    if args.json:
        print(json.dumps({"draft": entry, "check": check, "applied": applied}, ensure_ascii=False, indent=2))
    else:
        print("=== 生成的 registry.yaml 条目草稿 ===")
        print(yaml.safe_dump([entry], allow_unicode=True, sort_keys=False))
        print(f"=== 当场冲突检查（error={check['errors']}, warning={check['warnings']}）===")
        if not check["findings"]:
            print("（无冲突，检查通过）")
        for idx, f in enumerate(check["findings"], 1):
            loc = f"{f['file']}:{f['line']}" if f.get("line") else (f.get("file") or "-")
            print(f"{idx}. [{f['code']}][{f['severity'].upper()}] {loc} {f['message']} -> {f.get('suggestion', '')}")
        if check["matched_trigger_exemptions"]:
            print("=== 命中的已有触发词豁免（trigger_exemptions）===")
            for ex in check["matched_trigger_exemptions"]:
                print(f"- {ex.get('skills')} ({ex.get('triggers')}): {ex.get('resolution')} — {ex.get('reason')}")
        if applied:
            print(f"[sop_add_skill] 已追加写入 {s_dir / 'registry.yaml'}")
    return 1 if check["errors"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
