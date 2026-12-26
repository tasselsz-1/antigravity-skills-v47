"""SOP 一键发布流水线：版本号更新 -> --fix -> lint(0 error) -> 单测 -> 原子镜像 release + SHA 清单 -> 23 条 parity 硬检 -> 43 条回归 -> CHANGELOG -> 可选同步全局 -> git 提交。

任一步骤失败立即中止并回滚，绝不留下半成品 release 目录。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import sop_autofix as autofix  # noqa: E402
import sop_lint as lint  # noqa: E402
import sop_registry as reg  # noqa: E402

DEFAULT_43_SCRIPT = Path(os.environ.get("SOP_LEGACY_RELEASE_SCRIPT", "run_remaining_v44_v47.py"))
_SKIP_PARTS = {"__pycache__", ".git", ".pytest_cache", ".mypy_cache"}
_TEMPLATE_FILES = ("LICENSE", "README.md", "install.ps1", ".gitignore")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _replace_yaml_sop_version(yaml_path: Path, new_version: str) -> None:
    raw = yaml_path.read_bytes().decode("utf-8")
    updated, count = re.subn(
        r'^(sop_version:\s*)(["\']?)[^"\'\r\n]+(\2)',
        lambda m: f'{m.group(1)}"{new_version}"',
        raw,
        count=1,
        flags=re.MULTILINE,
    )
    if count == 0:
        updated = f'sop_version: "{new_version}"\n' + raw
    yaml_path.write_bytes(updated.encode("utf-8"))


def _prepend_changelog_entry(changelog_path: Path, version: str, note: str, rel_date: str) -> bool:
    """在 sop/CHANGELOG.md 中插入本版本记录（若标题已存在则幂等跳过）。"""
    header = f"## V{version}（{rel_date}）"
    raw = changelog_path.read_text(encoding="utf-8") if changelog_path.is_file() else "# 视频复刻 SOP 唯一变更日志（CHANGELOG）\n\n---\n"
    if f"## V{version}（" in raw or f"## V{version} " in raw:
        return False
    block = f"{header}\n\n- {note}\n\n---\n\n"
    marker = "\n---\n"
    if marker in raw:
        head, tail = raw.split(marker, 1)
        new_text = head + marker + "\n" + block + tail.lstrip("\n")
    else:
        new_text = raw.rstrip("\n") + "\n\n" + block
    changelog_path.write_text(new_text, encoding="utf-8")
    return True


def _copy_skill_tree(src: Path, dst: Path, skip_tests: bool = True) -> int:
    count = 0
    for f in sorted(src.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(src)
        if any(part in _SKIP_PARTS for part in rel.parts) or f.suffix == ".pyc":
            continue
        if skip_tests and "tests" in rel.parts:
            continue
        out_f = dst / rel
        out_f.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, out_f)
        count += 1
    return count


def _find_latest_prior_release(ws_root: Path, exclude_name: str) -> Path | None:
    rel_base = ws_root / "release"
    if not rel_base.is_dir():
        return None
    cands = sorted(
        [d for d in rel_base.iterdir() if d.is_dir() and d.name.startswith("antigravity-skills-v") and d.name != exclude_name],
        key=lambda p: p.name,
    )
    return cands[-1] if cands else None


def build_release_staging(ws_root: Path, sop_dir: Path, staging_dir: Path, version: str, target_name: str) -> dict[str, Any]:
    """在临时 staging 目录镜像完整工作区（含 sop/、AGENTS.md、.agents/rules、全部工作区 Skill）并生成 SHA256 清单。"""
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    # 1. 继承历史发布模板文件（LICENSE/install.ps1/README.md/global/GEMINI.md），绝不复制历史 .git
    prior = _find_latest_prior_release(ws_root, exclude_name=target_name)
    if prior is not None:
        for fn in _TEMPLATE_FILES:
            src_t = prior / fn
            if src_t.is_file():
                shutil.copy2(src_t, staging_dir / fn)
        prior_global = prior / "global"
        if prior_global.is_dir():
            shutil.copytree(prior_global, staging_dir / "global", dirs_exist_ok=True)

    # 2. 1:1 逐字节镜像工作区 AGENTS.md、.agents/rules/、全部 .agents/skills/*（完整携带 sop/）
    agents_md = ws_root / "AGENTS.md"
    if agents_md.is_file():
        shutil.copy2(agents_md, staging_dir / "AGENTS.md")
    rules_dir = ws_root / ".agents" / "rules"
    if rules_dir.is_dir():
        _copy_skill_tree(rules_dir, staging_dir / ".agents" / "rules", skip_tests=False)

    skills_root = ws_root / ".agents" / "skills"
    reg_data = reg.load_registry(sop_dir=sop_dir)
    mirrored_skills: list[str] = []
    for sk in reg_data.get("skills") or []:
        raw_p = str(sk.get("path") or "")
        if not raw_p or raw_p.startswith("global:"):
            continue
        src_sk = (ws_root / raw_p).resolve()
        if src_sk.is_dir():
            rel_sk = src_sk.relative_to(ws_root.resolve())
            _copy_skill_tree(src_sk, staging_dir / rel_sk, skip_tests=True)
            mirrored_skills.append(str(sk["id"]))

    # 3. 写入完整 SHA256_MANIFEST.json（覆盖 staging 内全部已镜像文件）
    files_manifest: list[dict[str, Any]] = []
    for f in sorted(staging_dir.rglob("*")):
        if not f.is_file() or f.name == "SHA256_MANIFEST.json":
            continue
        rel_p = f.relative_to(staging_dir).as_posix()
        files_manifest.append({"path": rel_p, "bytes": f.stat().st_size, "sha256": _sha256_file(f)})
    manifest = {
        "schema": 1,
        "sop_version": version,
        "release_name": target_name,
        "file_count": len(files_manifest),
        "skills_count": len(mirrored_skills),
        "files": files_manifest,
    }
    (staging_dir / "SHA256_MANIFEST.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


def sync_allowed_global_skills(ws_root: Path, sop_dir: Path, global_skills_dir: Path, dry_run: bool = False) -> list[str]:
    """仅当显式 --sync-global 时，把标了 allow_global_duplicate: true 的工作区 Skill 同步到全局目录。"""
    synced: list[str] = []
    reg_data = reg.load_registry(sop_dir=sop_dir)
    for sk in reg_data.get("skills") or []:
        if not sk.get("allow_global_duplicate"):
            continue
        sid = str(sk.get("id") or "")
        src = (ws_root / str(sk.get("path") or "")).resolve()
        dst = global_skills_dir / sid
        if not src.is_dir() or not dst.is_dir():
            continue
        if not dry_run:
            for old in list(dst.rglob("*")):
                if old.is_file() and "__pycache__" not in old.parts:
                    rel_old = old.relative_to(dst)
                    if not (src / rel_old).is_file():
                        old.unlink()
            _copy_skill_tree(src, dst, skip_tests=False)
        synced.append(sid)
    return synced


def _run_step_cmd(cmd: list[str], cwd: Path, label: str) -> str:
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = "\n".join((proc.stdout + "\n" + proc.stderr).strip().splitlines()[-15:])
        raise RuntimeError(f"步骤 [{label}] 失败 (exit={proc.returncode}):\n{tail}")
    return proc.stdout


def _snapshot_files(paths: list[Path]) -> dict[Path, bytes | None]:
    return {p: (p.read_bytes() if p.is_file() else None) for p in paths}


def _restore_snapshot(snaps: dict[Path, bytes | None]) -> None:
    for p, data in snaps.items():
        if data is None:
            if p.is_file():
                p.unlink()
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)


def run_release(
    *,
    version: str | None = None,
    changelog_note: str | None = None,
    dry_run: bool = False,
    sync_global: bool = False,
    no_commit: bool = False,
    commit_message: str | None = None,
    workspace_root: str | Path | None = None,
    sop_dir: str | Path | None = None,
    global_skills_dir: str | Path | None = None,
    as_of: str | None = None,
    script_43: Path | None = DEFAULT_43_SCRIPT,
    skip_43: bool = False,
    skip_23: bool = False,
    skip_tests: bool = False,
) -> dict[str, Any]:
    s_dir = reg.get_sop_dir(sop_dir)
    ws = reg.get_workspace_root(sop_dir=s_dir, workspace_root=workspace_root)
    g_dir = Path(global_skills_dir).resolve() if global_skills_dir is not None else reg.DEFAULT_GLOBAL_SKILLS_DIR
    cur_ver = reg.get_sop_version(sop_dir=s_dir)
    target_ver = (version or cur_ver).strip().lstrip("vV")
    target_name = reg.get_release_dir_name(target_ver)
    rel_base = ws / "release"
    target_dir = rel_base / target_name
    staging_dir = rel_base / f".staging-{target_name}"
    backup_dir = rel_base / f".backup-{target_name}"
    rel_date = as_of or date.today().isoformat()
    tests_dir = s_dir.parent / "tests"
    verify_23 = tests_dir / "verify_all_fixes.py"

    steps_plan = [
        f"1. 同步版本号至 V{target_ver}（sop/facts.yaml + sop/registry.yaml）并追加 sop/CHANGELOG.md",
        "2. 运行 sop_lint.py --fix 刷新 _sop_fallback.py 与全部文档自动区块",
        "3. 运行 sop_lint.py 强检（error 必须为 0）",
        "4. 运行 tests/ 全量单元测试（unittest discover）",
        f"5. 原子构建 staging 镜像（含 sop/ 与 SHA256_MANIFEST.json）-> {staging_dir}",
        "6. 运行 23 条回归测试（verify_all_fixes.py --check-release-parity --release-dir <staging>）",
        "7. 运行 43 条回归测试（run_remaining_v44_v47.py）",
        f"8. 原子切换至正式发布快照 {target_dir}（保留历史版本快照不动）并复验 C01=0",
        f"9. 全局同步（--sync-global={sync_global}）",
        f"10. Git 提交（no_commit={no_commit}）",
    ]
    if dry_run:
        pre_lint = lint.run_lint(
            workspace_root=ws, sop_dir=s_dir, global_skills_dir=g_dir, release_dir="", as_of_date=as_of
        )
        will_sync = sync_allowed_global_skills(ws, s_dir, g_dir, dry_run=True) if sync_global else []
        return {
            "dry_run": True,
            "target_version": target_ver,
            "target_release_dir": str(target_dir),
            "pre_lint_errors": pre_lint["summary"]["errors"],
            "pre_lint_warnings": pre_lint["summary"]["warnings"],
            "will_sync_global": will_sync,
            "steps": steps_plan,
        }

    # 收集全量可能修改的工作区文件快照，确保任一步失败 100% 原子回滚
    tracked = [
        s_dir / "facts.yaml",
        s_dir / "registry.yaml",
        s_dir / "CHANGELOG.md",
        s_dir.parent / "scripts" / "_sop_fallback.py",
        *autofix.iter_autofix_markdown_files(ws, s_dir),
    ]
    snaps = _snapshot_files(tracked)
    swapped = False
    try:
        # Step 1 & 2: 同步版本号 + CHANGELOG + --fix
        _replace_yaml_sop_version(s_dir / "facts.yaml", target_ver)
        _replace_yaml_sop_version(s_dir / "registry.yaml", target_ver)
        note = changelog_note or f"正式发布 V{target_ver}（经 `sop_release.py` 校验构建 `release/{target_name}/` 与 `SHA256_MANIFEST.json`）"
        _prepend_changelog_entry(s_dir / "CHANGELOG.md", target_ver, note, rel_date)
        reg.clear_cache()
        fix_res = autofix.apply_autofix(workspace_root=ws, sop_dir=s_dir)
        reg.clear_cache()

        # Step 3: lint error 必须为 0
        rep_pre = lint.run_lint(
            workspace_root=ws, sop_dir=s_dir, global_skills_dir=g_dir, release_dir="", as_of_date=as_of
        )
        if rep_pre["summary"]["errors"] > 0:
            errs = [f"{f['code']} {f['file']}:{f.get('line') or ''} {f['message']}" for f in rep_pre["findings"] if f["severity"] == "error"]
            raise RuntimeError("sop_lint 存在 error，中止发布:\n" + "\n".join(errs[:10]))

        # Step 4: tests/
        if not skip_tests and tests_dir.is_dir():
            _run_step_cmd([sys.executable, "-m", "unittest", "discover", "-s", str(tests_dir), "-p", "test_*.py", "-v"], ws, "unittest")

        # Step 5: 镜像到 staging + SHA256 清单
        manifest = build_release_staging(ws, s_dir, staging_dir, target_ver, target_name)

        # Step 6: 23 条带 --check-release-parity 硬检（指向 staging）
        if not skip_23 and verify_23.is_file():
            _run_step_cmd(
                [sys.executable, str(verify_23), "--check-release-parity", "--release-dir", str(staging_dir)],
                ws,
                "verify_23_release_parity",
            )

        # Step 7: 43 条回归测试
        if not skip_43 and script_43 is not None and script_43.is_file():
            _run_step_cmd([sys.executable, str(script_43)], ws, "verify_43_remaining")

        # Step 8: 原子切换 staging -> release/antigravity-skills-v{compact}
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        if target_dir.exists():
            target_dir.rename(backup_dir)
        staging_dir.rename(target_dir)
        swapped = True

        # 终检新 release 目录：error=0 且 release 镜像 C01=0
        rep_post = lint.run_lint(
            workspace_root=ws, sop_dir=s_dir, global_skills_dir=g_dir, release_dir=target_dir, as_of_date=as_of
        )
        c01_release_issues = [
            f for f in rep_post["findings"]
            if f["code"] == "C01" and "release 镜像" in str(f.get("message", ""))
        ]
        if rep_post["summary"]["errors"] > 0 or c01_release_issues:
            raise RuntimeError(f"发布镜像终检未过: errors={rep_post['summary']['errors']}, c01_release={len(c01_release_issues)}")
        if backup_dir.exists():
            shutil.rmtree(backup_dir)

        # Step 9: 可选同步全局目录（仅显式 --sync-global 触发）
        synced_global = sync_allowed_global_skills(ws, s_dir, g_dir, dry_run=False) if sync_global else []

        # Step 10: Git 提交
        commit_hash = ""
        if not no_commit and (ws / ".git").exists():
            st = _run_step_cmd(["git", "status", "--porcelain"], ws, "git_status").strip()
            if st:
                msg = commit_message or f"P4：SOP V{target_ver} 发布与 flow-music-bgm 扩展接入"
                _run_step_cmd(["git", "add", "-A"], ws, "git_add")
                _run_step_cmd(["git", "commit", "-m", msg], ws, "git_commit")
                commit_hash = _run_step_cmd(["git", "rev-parse", "--short", "HEAD"], ws, "git_rev_parse").strip()

        return {
            "dry_run": False,
            "target_version": target_ver,
            "target_release_dir": str(target_dir),
            "manifest_files": manifest["file_count"],
            "manifest_skills": manifest["skills_count"],
            "autofix_updated": fix_res["updated_files"],
            "post_lint_errors": rep_post["summary"]["errors"],
            "post_lint_warnings": rep_post["summary"]["warnings"],
            "post_lint_suppressed": rep_post["summary"].get("suppressed_baseline", 0),
            "synced_global": synced_global,
            "commit_hash": commit_hash,
        }
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        if swapped:
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            if backup_dir.exists():
                backup_dir.rename(target_dir)
        _restore_snapshot(snaps)
        reg.clear_cache()
        raise


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SOP 一键原子发布器（lint -> tests -> release 镜像+SHA -> 23/43 硬检 -> CHANGELOG -> git）")
    ap.add_argument("--version", type=str, default=None, help="发布版本号，如 4.8（默认沿用 sop/facts.yaml）")
    ap.add_argument("--note", type=str, default=None, help="写入 sop/CHANGELOG.md 的本版发布摘要")
    ap.add_argument("--dry-run", action="store_true", help="仅预检并打印发布计划，不修改任何文件或目录")
    ap.add_argument("--sync-global", action="store_true", help="显式同步 allow_global_duplicate=true 的 Skill 到全局目录（默认不写全局）")
    ap.add_argument("--no-commit", action="store_true", help="构建与检验完成后不自动 git commit")
    ap.add_argument("--message", type=str, default=None, help="自定义 git commit 信息")
    ap.add_argument("--as-of", type=str, default=None, help="lint 与 CHANGELOG 基准日期 YYYY-MM-DD")
    ap.add_argument("--workspace", type=str, default=None)
    ap.add_argument("--sop-dir", type=str, default=None)
    ap.add_argument("--global-skills-dir", type=str, default=None)
    ap.add_argument("--skip-43", action="store_true", help="跳过外部 43 条回归（仅限隔离沙箱单测使用）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    try:
        res = run_release(
            version=args.version, changelog_note=args.note, dry_run=args.dry_run,
            sync_global=args.sync_global, no_commit=args.no_commit, commit_message=args.message,
            workspace_root=args.workspace, sop_dir=args.sop_dir, global_skills_dir=args.global_skills_dir,
            as_of=args.as_of, skip_43=args.skip_43,
        )
    except Exception as exc:
        print(f"[sop_release][ABORT & ROLLED BACK] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
