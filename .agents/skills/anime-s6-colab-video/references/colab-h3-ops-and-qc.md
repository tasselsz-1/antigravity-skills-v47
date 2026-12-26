# 第六步 Colab MiniMax-H3 运维、档位与 6 项成片质检手册

---

## 1. 硬件、网络与凭据基线（对齐 `colab-ssh-rclone`）

- `colab` CLI：`%USERPROFILE%\.local\bin\colab.exe`
- SSH 密钥：`%USERPROFILE%\.config\colab-cli\colab_ed25519`（每次 `colab ssh` 必显式传 `-i`）
- `rclone` 与配置：`%USERPROFILE%\.local\bin\rclone.exe` / `%USERPROFILE%\AppData\Roaming\rclone\rclone.conf`（remote `gdrive:`）
- 代理说明：开启 TUN 模式时直通；若仅开系统代理，需在运行前设置 `HTTP_PROXY` / `HTTPS_PROXY`。
- **绝不打印或泄露**上述任何密钥、`rclone.conf` 或 `HF_TOKEN` 原文。

---

## 2. 算力档位与抢卡策略

| 参数组合 | 说明 | 适用时机 |
| :--- | :--- | :--- |
| **`-Gpu G4` + `h200-max` + `768p`**（默认） | G4 (96GB) 与 H100 (80GB) 自动 4 轮交替抢卡；纯 BF16 20 步、`1344×768` @ 24fps、禁 SageAttention | **正式出片默认首选**（质检过后再按需单步超分 1080p） |
| `h200-fast` + `768p` | FP8 Scaled + INT8 Qwen3-VL（~54GB），省 CU | 赶进度批量试戏 |
| `480p` + `--turbo` | 4 步 LoRA 速抽 | 仅快速验证 4 格镜头切换与台词节奏 |

- 遇 503 网关超时或池忙：`run_colab_cli.ps1` 自动执行多轮冷却交替重试，**严禁私自降级到 A100/L4/T4**；
- 遇 400/412/鉴权错误或整套 4 轮重试耗尽：立即停止，通知用户使用 `resources/MiniMax_H3_Colab_H200.ipynb` 在 Colab 网页端选 G4/H100 跑同一份 `manifest.json`（`USE_EXISTING_MANIFEST = True`）。

---

## 3. 权重缓存加速

- 默认对接 `gdrive:models/minimax_h3` 4 路并发拉取，零双份占盘；
- `Comfy-Org/MiniMax-H3` 为公开仓库，无 `HF_TOKEN` 也可拉取；
- 若 G 盘尚无预热权重，先用低成本 CPU 跑 `scripts/precache_colab_cli.ps1` 预热，再启 GPU 出片。

---

## 4. 回流成片 6 项视觉质检（独立 `flash` 子代理执行）

主窗口不批量看拼图，派独立 `flash` 子代理读 `epNN/review/*_帧.jpg` 逐项核查：
1. **无边框水印污染**：无四宫格黑框/分割线/序号/水印/乱码文字；
2. **角色锁死**：脸型、五官、服饰配色、包袋/护目镜等物理锚点全程稳定；
3. **4 格节奏完整**：4 个镜头按顺序完整演完，未漏格或过快跳切；
4. **口型与神态**：有台词时口型与情绪同步自然，无闭嘴说话；
5. **场景与道具连贯**：180° 轴线不镜像，道具不瞬移不蒸发；
6. **技术规格达标**：`ffprobe` 分辨率、24fps 帧率、时长与音轨全部有效。

定向返工：
- 出现黑线/残影 → 加强第四步提示词无边框描述或裁净故事板边缘；
- 角色细节轻飘 → 核查 `ref_image_size == max` 并在人物锚定句补 2 个配色/配饰特征词；
- 单段随机小瑕疵 → 第四步换 `--seed` 重编 → 第五步刷新网盘后第六步传 `-OnlyParts SXX` 单段重跑。
