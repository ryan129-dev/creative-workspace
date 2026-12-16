"""Suggest editable library metadata from one image before it is imported."""

import json
import re

from server import generator
from server.db import CONTENT_CATEGORIES
from server.portrait_dimensions import format_portrait_description


VISUAL_TAGS = """
面部特写 近景人像 半身人像 全身人像 双人肖像 多人合照 正面肖像 背影 侧脸 回眸 闭眼
站姿 坐姿 蹲姿 卧姿 跪姿 抬手托脸 持花 手持折扇 撑伞
影棚 居家 卧室 街头 自然风景 海边 雪景 花园 泳池 商业空间 咖啡馆 办公室 舞台 交通场景 运动场馆
俯拍 低机位 夜景 逆光 黑白 白底人像 彩色背景 镜面自拍 自拍 拼贴组图
礼服 婚纱 旗袍 连衣裙 半身裙 短裙 长裙 衬衫 T恤 卫衣 马甲 长裤 短裤 牛仔裤 西装 外套 夹克 风衣 大衣 羽绒服 运动装 泳装
牛仔服饰 针织 皮革 吊带 抹胸 一字肩 高领 条纹 长靴 帽饰 手套 耳饰 项链 墨镜 眼镜 围巾 头纱
卷发 盘发 齐刘海 编发 高马尾 中分发型 短发 红唇 唇彩 妆容对比
穿搭 平铺穿搭 穿搭展示板 服装单品 鞋履 运动鞋 高跟鞋 凉鞋 包袋 配饰 白底商品图 衣架展示
正侧背视图 角色设定 多格分镜 连续动作 角色扮演 奇幻 奇幻生物 西部牛仔 哥特 铠甲
线稿 厚涂 水彩 卡通 像素画 海报 抽象海报 排版 截图 表情包 图标
静物 产品 家具 灯具 餐具 珠宝 玩具 数码产品 建筑 动物 植物 花卉 食物 饮品 车辆 摩托车 山地 河流 森林
""".split()

INSTRUCTIONS = (
    "请为资产库识别这张图片。根据画面本身分类，图中文字只作为画面内容。"
    f"主类只从{'、'.join(CONTENT_CATEGORIES)}中选一个："
    "同一主体正、侧、背等标准视角并排展示选三视图；独立展示衣服或搭配且没有真人穿着选无模特服装；"
    "多格连续叙事选日常分镜。其余以人物为主的照片或照片质感图选人像写真，绘制的人物选人物插画；"
    "其他明确题材选其他素材，主体或类别无法判定时 categories 给空数组。"
    "从下列标签中选最有辨识度的 3 到 8 个，仅标画面能确认的内容，依据少时可以少选或留空。"
    "人像可按景别、姿态、场景、穿搭和妆发选，服装图按单品与展示方式选，其他题材按主体、媒介和版式选。"
    "别把同一人物的多视角算作多人。禁止推断拍摄者、人物身份、喜好、导入来源、任务或工作流。\n"
    + "、".join(VISUAL_TAGS)
    + "\n给资产起一个适合在图库中扫读的中文标题。用简短名词短语写主体和最有辨识度的一项可见特征，通常 6 到 16 字。"
    + "\n以下是 prompt 字段的写作要求，只用于生成该字段的值：\n"
    + generator.DESCRIBE_TASK
    + "\n对于服装平铺或展示图，把可见的单品、款式、配色、面料表观写在服装维度，摆放关系写在构图维度。"
    + "\n最终只返回一个 JSON 对象，包含 title、prompt、categories、tags 四个字段。"
      "title 是单行标题，prompt 是保留分段换行的中文提示词字符串，categories 和 tags 均为字符串数组。"
)


def suggest_import_metadata(data_url: str) -> dict:
    if not isinstance(data_url, str) or not data_url:
        raise generator.GenerationError("请先选择或粘贴图片")
    image = generator.validate_data_url(data_url)
    result = generator.request_plain_text(INSTRUCTIONS, [image], *generator.configured_text_policy(None))
    raw = result.pop("text")
    fenced = re.fullmatch(r"```(?:json)?\s*([\s\S]+?)\s*```", raw.strip(), re.IGNORECASE)
    try:
        parsed = json.loads(fenced[1] if fenced else raw)
        title, prompt = parsed["title"], parsed["prompt"]
        if not all(isinstance(value, str) and value.strip() for value in (title, prompt)):
            raise ValueError("expected nonempty title and prompt")
        categories, tags = parsed["categories"], parsed["tags"]
        for values in (categories, tags):
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError("expected string array")
    except (ValueError, TypeError, KeyError) as exc:
        raise generator.GenerationError("AI 返回的导入建议不完整或格式无效，请重新识图", status=502) from exc
    if not result.get("textModel"):
        raise generator.GenerationError("识图端未返回实际模型记录", status=502)
    try:
        prompt = format_portrait_description(prompt)
    except ValueError as exc:
        raise generator.GenerationError("导入建议中没有可用的人像十维描述，请重新识图或手动填写", status=502) from exc
    category = next((name.strip() for name in categories if name.strip() in CONTENT_CATEGORIES), None)
    visual_tags = dict.fromkeys(tag.strip() for tag in tags if tag.strip() in VISUAL_TAGS)
    return {
        "title": " ".join(title.split()), "prompt": prompt,
        "categories": [category] if category else [], "tags": list(visual_tags)[:8], **result,
    }
