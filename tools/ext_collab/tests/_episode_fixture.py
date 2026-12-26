"""Shared offline episode fixture helper for active tools.ext_collab unit tests."""

from __future__ import annotations

from PIL import Image

from ext_collab.common import resolve_episode_paths, write_json_atomic

W2_FILES = ("episode_director_bible.json", "style_and_cast.json", "stage_a_prompts.json")

PROMPT = (
    "1) Reference Mapping: wide cinematic canvas. 2) Camera: locked eye-level tripod. "
    "3) Subjects: empty room, strictly zero people in frame. "
    "4) Spatial Layers: stone wall and clean timber foreground. 5) Lighting: cool natural light, no watermarks."
)
SPEC = {
    "camera_and_horizon": "eye level",
    "spatial_layers": {"foreground": "table"},
    "lighting_vector": "from left",
    "exact_person_count": 0,
    "subjects_inventory": [],
}
UID = "segment_01_镜头01_首帧"
STAGE_UID = "场景01_书房_母图"


def fixture(project):
    paths = resolve_episode_paths(project_dir=project, episode="第01集")
    scene_path = f"场景参考/{STAGE_UID}.png"
    paths.work_dir.mkdir(parents=True)
    frame = paths.analysis_dir / "ref_clean_frames" / "seg_01_shot_01_first_净参考.jpg"
    frame.parent.mkdir(parents=True)
    Image.new("RGB", (64, 36), "navy").save(frame)
    (paths.analysis_dir / "正片母本_CFR.mp4").write_bytes(b"fixture only")
    write_json_atomic(paths.analysis_dir / "物理切点清单.json", [{"shot_id": "shot_01", "start_sec": 0, "end_sec": 2}])
    write_json_atomic(paths.work_dir / "asr_transcript.json", {})
    (paths.work_dir / "cuts.csv").write_text("segment,start_sec,end_sec\nsegment_01,0,2\n", encoding="utf-8")
    segments = paths.delivery_dir / "原视频段落"
    segments.mkdir(parents=True)
    (segments / "segment_01.mp4").write_bytes(b"fixture only")

    bible = {
        "episode": paths.episode,
        "episode_title": "测试剧",
        "p4_profile": "anime_1k",
        "visual_style_constitution": {"visual_style_en": "Cinematic"},
        "lighting_and_color_bible": {"key_light": "left"},
        "routing_policy": {"flow_tier": "paid"},
        "characters": [],
        "scenes": [{"master_ref": scene_path}],
        "micro_scenes": [{"micro_scene_id": "ms_01", "segments": ["segment_01"]}],
        "segments": [
            {
                "segment": "segment_01",
                "shot_ids": ["shot_01"],
                "start_sec": 0,
                "end_sec": 2,
                "need_tail_frame": False,
            }
        ],
    }
    cast = {
        "episode": paths.episode,
        "style_id": "S999",
        "style_name": "Local fixture",
        "visual_style_en": "Cinematic",
        "characters": {},
        "scenes": {STAGE_UID: {"master_path": scene_path}},
    }
    stage = {
        "episode": paths.episode,
        "units": [
            {
                "unit_id": STAGE_UID,
                "type": "scene",
                "target_path": scene_path,
                "image_refs": [],
                "image_prompt": PROMPT,
                "visual_spec": SPEC,
            }
        ],
    }
    shard = {
        "episode": paths.episode,
        "micro_scene_id": "ms_01",
        "segments": [
            {
                "segment": "segment_01",
                "shot": "镜头01",
                "shot_ids": ["shot_01"],
                "scene": "书房",
                "first_frame_unit_id": UID,
                "first_frame_path": f"分集/{paths.episode}/首尾及关键帧/{UID}.png",
                "need_tail_frame": False,
                "image_refs": [frame.relative_to(project).as_posix(), scene_path],
                "exact_person_count": 0,
                "image_prompt": PROMPT,
                "visual_spec": SPEC,
                "video_model": "Veo 3.1 Lite",
                "video_prompt": "A slow move past a quiet stone library.",
            }
        ],
    }
    write_json_atomic(
        paths.work_dir / "待生图帧清单.json",
        {"units": {STAGE_UID: stage["units"][0], UID: shard["segments"][0]}},
    )
    return paths, dict(zip(W2_FILES, (bible, cast, stage))), shard
