---
name: character-three-view
description: 从一张已有角色参考图制作方形三视图定妆表，或查看当前三视图提示词。用于漫剧角色定妆、人物正侧背设定图和后续分镜的角色一致性参考，复用创作工作区「图生图 → 三视图」预设。
---

# 角色三视图

当漫剧需要角色定妆表时，使用用户选定的一张角色原图。可以接受本地图片路径或漫剧资产 ID。如果用户只说了角色名，从漫剧资产库定位对应的原图；有多个造型且无法判断时，让用户选定版本。

先定位已安装的 Skill。漫剧创作台默认监听 8791，若以其他端口启动，在子命令前加 `--port 端口号`。

```sh
skill="${CODEX_HOME:-$HOME/.codex}/skills/character-three-view"
```

## 查看当前提示词

用户只想查看设定或提示词时，运行下面的只读命令。提示词取自漫剧私有引擎，与工作台共用 `three-view` 预设。

```sh
python3 -B "$skill/scripts/three_view.py" preset
```

## 制作并归档

用户要求出图时，按参考图来源任选一条。把角色名替换为实际名称，多个造型可在名称里写明版本。

```sh
python3 -B "$skill/scripts/three_view.py" generate --image "/路径/角色原图.png" --name "角色名"
python3 -B "$skill/scripts/three_view.py" generate --asset 漫剧资产ID --name "角色名"
```

脚本只提交一张图，先输出任务 ID，再等待结果，将方形原图存入漫剧资产库的「角色」。中断或归档失败时，用已返回的任务 ID 接续。

```sh
python3 -B "$skill/scripts/three_view.py" collect 任务ID
```

交付时打开返回的原图，与参考图核对脸、发型和衣饰；确认左侧是贴底的正面胸上近景，右侧依次是正面、真侧面、背面全身，头顶同高、脚底共线。把成片和角色资产链接交给用户。若画面有偏差，指出具体位置；后续分镜用验收通过的角色资产作参考。
