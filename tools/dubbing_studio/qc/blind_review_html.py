"""跨浏览器、手机+PC 适配的单文件内嵌音频盲听/终审 HTML 生成器（零外链、零本地路径泄漏）。"""

from __future__ import annotations

import base64
import html
import json
from pathlib import Path
from typing import Any


def encode_audio_data_uri(audio_path: Path | str, mime: str = "") -> str:
    p = Path(audio_path)
    raw = p.read_bytes()
    ext = p.suffix.lower()
    if not mime:
        mime = {
            ".mp3": "audio/mpeg",
            ".wav": "audio/wav",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
        }.get(ext, "audio/mpeg")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def build_standalone_review_html(
    title: str,
    store_key: str,
    cards: list[dict[str, Any]],
    output_html: Path | str,
    subtitle: str = "单文件离线直开 · 适配电脑与手机浏览器 · 严禁外链",
) -> Path:
    """构建单文件自包含盲听/终审对照页。

    cards 每项格式:
      {
        "line_id": "L01",
        "role": "角色名",
        "text": "台词文本",
        "timing": "12.30s -> 15.10s",
        "meta": "可选备注",
        "gpt_pick": "Option_A",
        "options": [
          {"id": "Option_A", "label": "版本 A", "data_uri": "data:audio/wav;base64,..."}
        ]
      }
    """
    safe_cards = []
    for c in cards:
        opts = []
        for o in c.get("options") or []:
            uri = str(o.get("data_uri") or "")
            if not uri and o.get("audio_path"):
                uri = encode_audio_data_uri(o["audio_path"])
            opts.append(
                {
                    "id": str(o.get("id") or ""),
                    "label": str(o.get("label") or o.get("id") or ""),
                    "data_uri": uri,
                }
            )
        safe_cards.append(
            {
                "line_id": str(c.get("line_id") or ""),
                "role": str(c.get("role") or ""),
                "text": str(c.get("text") or ""),
                "timing": str(c.get("timing") or ""),
                "meta": str(c.get("meta") or ""),
                "gpt_pick": str(c.get("gpt_pick") or ""),
                "options": opts,
            }
        )

    payload_json = json.dumps(safe_cards, ensure_ascii=False).replace("</", "<\\/")
    esc_title = html.escape(title)
    esc_sub = html.escape(subtitle)
    esc_key = json.dumps(store_key, ensure_ascii=False)

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
<title>{esc_title}</title>
<style>
  :root {{
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 16px; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    line-height: 1.5; overflow-x: hidden;
  }}
  .wrap {{ max-width: 980px; margin: 0 auto; }}
  header {{ margin-bottom: 16px; border-bottom: 1px solid var(--border); padding-bottom: 12px; }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .sub {{ font-size: 13px; color: var(--muted); }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0; align-items: center; }}
  button {{
    border: 1px solid var(--border); background: #0ea5e9; color: #fff;
    padding: 8px 14px; border-radius: 8px; cursor: pointer; font-size: 14px; min-height: 40px;
  }}
  button.secondary {{ background: var(--card); color: var(--text); }}
  .card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 12px;
    padding: 14px; margin-bottom: 14px;
  }}
  .card-head {{ display: flex; flex-wrap: wrap; gap: 8px; justify-content: space-between; align-items: baseline; }}
  .badge {{ background: #334155; padding: 2px 8px; border-radius: 999px; font-size: 12px; color: var(--accent); }}
  .line-text {{ margin: 8px 0 10px; font-size: 16px; font-weight: 600; word-break: break-word; }}
  .opt-row {{
    display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
    padding: 8px; border: 1px solid var(--border); border-radius: 8px; margin-bottom: 8px;
  }}
  .opt-row.selected {{ border-color: var(--ok); background: rgba(34, 197, 94, 0.12); }}
  .opt-label {{ min-width: 96px; font-size: 13px; font-weight: 600; }}
  audio {{ flex: 1; min-width: 200px; max-width: 100%; height: 36px; }}
  textarea {{
    width: 100%; background: #0f172a; color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 8px; font-size: 13px; resize: vertical;
  }}
  @media (max-width: 640px) {{
    body {{ padding: 10px; }}
    .opt-row {{ flex-direction: column; align-items: stretch; }}
    audio {{ width: 100%; min-width: 0; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>{esc_title}</h1>
    <div class="sub">{esc_sub}</div>
    <div class="toolbar">
      <button type="button" id="btnExport">导出审核回执（Markdown）</button>
      <button type="button" class="secondary" id="btnCopy">复制回执到剪贴板</button>
      <span class="sub" id="statInfo"></span>
    </div>
  </header>
  <main id="cardList"></main>
  <textarea id="exportBox" rows="6" readonly placeholder="点击上方「导出审核回执」生成标准 Markdown 表格..."></textarea>
</div>
<script>
(function() {{
  const CARDS = {payload_json};
  const STORE_KEY = {esc_key};
  let state = {{}};
  try {{ state = JSON.parse(localStorage.getItem(STORE_KEY) || "{{}}"); }} catch (e) {{ state = {{}}; }}
  function save() {{ try {{ localStorage.setItem(STORE_KEY, JSON.stringify(state)); }} catch (e) {{}} updateStat(); }}
  function pauseOthers(cur) {{
    document.querySelectorAll("audio").forEach(a => {{ if (a !== cur && !a.paused) {{ try {{ a.pause(); }} catch (e) {{}} }} }});
  }}
  function updateStat() {{
    const done = CARDS.filter(c => state[c.line_id] && state[c.line_id].pick).length;
    document.getElementById("statInfo").textContent = "已定稿 " + done + " / " + CARDS.length + " 句";
  }}
  function render() {{
    const root = document.getElementById("cardList");
    root.innerHTML = "";
    CARDS.forEach(c => {{
      const cur = state[c.line_id] || {{ pick: "", note: "" }};
      const sec = document.createElement("section");
      sec.className = "card";
      sec.innerHTML =
        '<div class="card-head"><div><strong>' + c.line_id + '</strong> · ' + c.role + '</div>' +
        '<span class="badge">' + (c.timing || "") + '</span></div>' +
        '<div class="line-text">' + c.text + '</div>';
      c.options.forEach(o => {{
        const row = document.createElement("div");
        row.className = "opt-row" + (cur.pick === o.id ? " selected" : "");
        const lab = document.createElement("div");
        lab.className = "opt-label";
        lab.textContent = o.label;
        const aud = document.createElement("audio");
        aud.controls = true;
        aud.preload = "metadata";
        aud.src = o.data_uri;
        aud.addEventListener("play", () => pauseOthers(aud));
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = cur.pick === o.id ? "" : "secondary";
        btn.textContent = cur.pick === o.id ? "已选定" : "选此版";
        btn.addEventListener("click", () => {{
          state[c.line_id] = {{ pick: o.id, note: (state[c.line_id] || {{}}).note || "" }};
          save(); render();
        }});
        row.appendChild(lab); row.appendChild(aud); row.appendChild(btn);
        sec.appendChild(row);
      }});
      const note = document.createElement("textarea");
      note.rows = 1;
      note.placeholder = "备注/专家意见（可选）";
      note.value = cur.note || "";
      note.addEventListener("input", () => {{
        state[c.line_id] = {{ pick: (state[c.line_id] || {{}}).pick || "", note: note.value }};
        save();
      }});
      sec.appendChild(note);
      root.appendChild(sec);
    }});
    updateStat();
  }}
  function buildMarkdown() {{
    const lines = [
      "# " + document.title + " 回执",
      "- 导出时间：" + new Date().toISOString(),
      "",
      "| 编号 | 角色 | 定稿版本 | GPT初审 | 意见 |",
      "|---|---|---|---|---|"
    ];
    CARDS.forEach(c => {{
      const cur = state[c.line_id] || {{}};
      lines.push("| " + c.line_id + " | " + c.role + " | **" + (cur.pick || "未选") + "** | " + (c.gpt_pick || "") + " | " + (cur.note || "").replace(/\\n/g, " ") + " |");
    }});
    return lines.join("\\n");
  }}
  document.getElementById("btnExport").addEventListener("click", () => {{
    document.getElementById("exportBox").value = buildMarkdown();
  }});
  document.getElementById("btnCopy").addEventListener("click", async () => {{
    const md = buildMarkdown();
    document.getElementById("exportBox").value = md;
    try {{ await navigator.clipboard.writeText(md); }} catch (e) {{}}
  }});
  render();
}})();
</script>
</body>
</html>
"""
    out = Path(output_html)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return out
