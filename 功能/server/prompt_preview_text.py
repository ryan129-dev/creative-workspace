"""Read-only recipes for writing, image description and freeform generation."""

from server import generator
from server.manual_publish import caption_prompt


def text_entries():
    draft = "〈你输入的主题或草稿〉"
    polish_instructions, polish_body = generator.assist_messages(True, draft, "", generator.PROMPT_STYLE_MODULES["general"])
    size = generator.DEFAULT_SIZE.replace("x", "×")
    basic_prompt = [{"label": "发送给图像模型的正文", "text": "〈你在文本框中提交的完整提示词〉"}]

    publish_variants = []
    for platform, label in (("xiaohongshu", "小红书"), ("douyin", "抖音")):
        publish_variants.append({
            "label": label,
            "input": "按顺序提供资产标题或待写文案的标题，一行一个。图片不传入模型。",
            "process": "把平台名和编号后的标题写进指令，要求生成 20 字以内的标题、简洁正文和可选话题。",
            "output": "一份平台标题与正文。创作台返回文案；在资产库手动发布时，原图和文案.txt 一起导出。",
            "parts": [{"label": "发送给文本模型的正文", "text": caption_prompt(
                platform, ["〈第一项标题〉", "〈第二项标题〉"],
            )}],
            "apply": {"mode": "text-to-text", "recipe": "manual-caption-" + platform},
        })

    polish_steps = "先理解原意，理顺口语、指代和语序。能同时成立的要求写清各自的范围，按明确的纠正协调冲突。确实无法取舍时列出待确认的问题。原稿清楚时保留原文。"
    return [
        {
            "id": "basic-text", "title": "通用文本生成", "group": "文生文",
            "summary": "用文字提出问题或写作要求，由文本模型直接作答。",
            "variants": [{
                "label": "文字问答与写作", "input": "你输入的要求或问题，参考图为零。",
                "process": "直接发送输入原文，系统指令为空。可以用自己的提示词指定主题、语气和输出格式。",
                "output": "一份文字答复。",
                "parts": [{"label": "发送给文本模型的正文", "text": "〈你输入的要求或问题〉"}],
                "apply": {"mode": "text-to-text", "recipe": "basic-text"},
            }],
        },
        {
            "id": "basic-text-vision", "title": "按图提问", "group": "图生文",
            "summary": "围绕图片提问，例如比较两张图、描述场景或指出画面中的细节。",
            "variants": [{
                "label": "图片与问题", "input": "1–3 张参考图，以及你想问的问题。",
                "process": "将图片和问题原文一起传给视觉模型，系统指令为空。",
                "output": "一份针对图片与问题的文字答复。",
                "parts": [{"label": "发送给视觉模型的正文", "text": "〈你输入的问题〉"}],
                "apply": {"mode": "image-to-text", "recipe": "basic-text"},
            }],
        },
        {
            "id": "polish", "title": "AI 润色", "group": "文生文",
            "summary": "把没说顺的话整理清楚，协调前后要求，保留用户原本想表达的画面。",
            "variants": [{
                "label": "主题或草稿", "input": "你输入的原话或草稿。",
                "process": polish_steps, "output": "整理后的正文，以及实际改动和待确认的问题（如有）。",
                "parts": [{"label": "系统指令", "text": polish_instructions},
                          {"label": "请求正文", "text": polish_body}],
                "apply": {"mode": "text-to-text", "recipe": "polish"},
            }],
        },
        {
            "id": "portrait-remix", "title": "文生图混搭", "group": "文生文",
            "summary": "默认从喜欢的图片中抽取原词。可指定来源，单独换一套服装，随时查看各维度的出处。",
            "variants": [{
                "label": "组合文生图提示词", "input": "勾选数据源和人像维度，可固定文字模特、场景、姿势与表情、风格。",
                "process": "「整组重抽」重新组合未指定的维度。「只换服装」从当前来源中抽取另一段服装原词，保留其他维度和出处。",
                "output": "先查看完整提示词，点「加入待拍」收录当前预览。",
                "parts": [{"label": "原词预览", "text": "直接组合勾选的维度，保留每段原词及其来源。更换服装时按原文去重，全程不调用模型。"}],
                "apply": {"mode": "text-to-text", "recipe": "portrait-remix", "view": "mix"},
            }],
        },
        {
            "id": "prompt-drafts", "title": "生成提示词草稿", "group": "文生文",
            "summary": "按给定的创作要求和条数，写出多条能独立使用的提示词。",
            "variants": [{
                "label": "生成提示词草稿", "input": "创作要求和条数（1–10），纯文字。",
                "process": "每组最多生成三条，后续组参考已生成的标题区分方案。工作台检查标题、正文并去重，保留可用的草稿。",
                "output": "草稿的标题和正文显示在创作工作台，可复制使用。",
                "parts": [{"label": "系统指令", "text": generator.library_draft_instructions("〈所选数量〉")},
                          {"label": "请求正文", "text": "〈你填写的创作要求〉"}],
                "apply": {"mode": "text-to-text", "recipe": "prompt-drafts"},
            }],
        },
        {
            "id": "manual-caption", "title": "平台发布文案", "group": "文生文",
            "summary": "根据标题写小红书或抖音文案。模型依据文字创作，所选图片只在资产库的导出环节使用。",
            "variants": publish_variants,
        },
        {
            "id": "basic-image", "title": "通用生图", "group": "文生图",
            "summary": "用文字描述主体、环境和构图，生成一张新图片。",
            "variants": [{
                "label": "文字直接生图", "input": "提示词正文，0 张参考图。",
                "process": "通用模式直接发送输入原文。可在正文中说明希望采用的画风、镜头或材质。",
                "output": f"一张图片，默认请求 {size}。成片和使用的提示词一起入库。",
                "parts": basic_prompt, "apply": {"mode": "text-to-image", "recipe": "basic-image"},
            }],
        },
        {
            "id": "basic-image-edit", "title": "通用图生图", "group": "图生图",
            "summary": "对一张或多张参考图提出修改要求，由图像模型生成新图。",
            "variants": [{
                "label": "参考图与编辑要求", "input": "提示词正文，1–3 张来自资产库或本地上传的参考图。",
                "process": "原文与参考图一起传入。可以在正文中指定每张图提供的造型、构图或材质。",
                "output": f"一张新图片，默认请求 {size}，任务记录使用的参考图。",
                "parts": basic_prompt, "apply": {"mode": "image-to-image", "recipe": "basic-image"},
            }],
        },
        {
            "id": "describe", "title": "AI 识图", "group": "图生文",
            "summary": "按混搭页的人像十维反推中文提示词。可从单张图取出人物、服装、光线等维度的原词。",
            "variants": [{
                "label": "从图反推提示词", "input": "一张原图，可从资产库选择或在创作台上传；创作台可填写希望重点描述的内容。",
                "process": "视觉模型按固定顺序描述画面。创作台填写侧重点时，会在相应维度展开细节。",
                "output": "一份按人像十维分段的中文提示词。缺少依据的段落留空。资产详情会将结果保存到原图，创作台的文字结果可直接选维度混搭。",
                "parts": [{"label": "默认请求正文", "text": generator.DESCRIBE_TASK},
                          {"label": "创作台填写侧重点时的请求正文", "text": generator.DESCRIBE_TASK + "\n\n识图侧重点：〈你输入的原文〉"}],
                "apply": {"mode": "image-to-text", "recipe": "describe"},
            }],
        },
    ]
