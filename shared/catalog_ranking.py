"""Pure catalog features from source a2c51887; no corpus cache, storage or network."""
import math
import re
from typing import Any

_QUERY_FILLER_RE = re.compile(
    r"(?:帮我|请帮我|我想|我要|想要|拍一个|拍一条|拍一段|做一个|做一条|做一段|生成一个|生成一条|"
    r"来一个|来一条|用|把|给|让|和|与|跟|的|了|着|过|在|是|有|这|那|个|条|段|部|视频|模板|素材|"
    r"风格|感觉|一下|一些|那种|这种|可以|吗|呢|吧|啊|呀)"
)


_BM25_FIELD_WEIGHTS: dict[str, float] = {
    "title": 2.6,
    "aliases": 2.3,
    "triggers": 1.45,
    "tags": 1.35,
    "details": 0.75,
}


_BM25_K1 = 1.5


_BM25_B = 0.65


_SEMANTIC_CONCEPTS: tuple[tuple[str, str, tuple[tuple[str, float], ...]], ...] = (
    (
        "confrontation_interrogation",
        "质问对峙",
        (
            ("质问", 1.35),
            ("追问", 1.30),
            ("逼问", 1.25),
            ("对质", 1.25),
            ("吵架", 1.25),
            ("争吵", 1.25),
            ("互怼", 1.20),
            ("怒斥", 1.20),
            ("控诉", 1.20),
            ("问责", 1.15),
            ("讨说法", 1.20),
            ("狡辩", 1.30),
            ("强词夺理", 1.25),
            ("翻脸", 1.15),
            ("找茬", 1.20),
            ("掀桌", 1.20),
            ("硬刚", 1.15),
            ("怼老板", 1.35),
            ("骂老板", 1.35),
            ("保熟吗", 1.35),
            ("保熟", 1.25),
            ("劈瓜", 1.30),
            ("生瓜蛋子", 1.25),
            ("你这瓜", 1.20),
        ),
    ),
    (
        "workplace_satire",
        "职场吐槽",
        (
            ("职场", 1.35),
            ("打工人", 1.35),
            ("老板", 1.20),
            ("社畜", 1.25),
            ("牛马", 1.20),
            ("上班", 1.10),
            ("加班", 1.15),
            ("甲方", 1.15),
            ("画饼", 1.20),
            ("绩效", 1.15),
            ("辞职", 1.15),
            ("离职", 1.15),
            ("摸鱼", 1.10),
            ("内卷", 1.15),
            ("裁员", 1.15),
            ("同事", 1.00),
            ("热点商品", 0.90),
        ),
    ),
    (
        "kichiku_meltdown",
        "发疯鬼畜反差",
        (
            ("发疯", 1.35),
            ("破防", 1.25),
            ("癫狂", 1.20),
            ("鬼畜", 1.35),
            ("荒诞", 1.20),
            ("无厘头", 1.15),
            ("反差", 1.10),
            ("恶搞", 1.20),
            ("整活", 1.15),
            ("沙雕", 1.15),
            ("抽象", 1.15),
            ("玩梗", 1.20),
            ("空耳", 1.20),
            ("名场面", 1.10),
            ("破次元", 0.90),
            ("魔性", 1.05),
            ("洗脑", 1.05),
            ("抓马", 1.10),
            ("离谱", 1.05),
        ),
    ),
    (
        "parody_rewrite",
        "借壳改写",
        (
            ("借壳", 1.40),
            ("改词", 1.35),
            ("改写", 1.30),
            ("重写", 1.25),
            ("二创", 1.15),
            ("梗结构", 1.30),
            ("魔改", 1.25),
            ("反转", 1.15),
            ("讽刺", 1.15),
            ("换主题", 1.20),
            ("改写台词", 1.35),
            ("重写剧情", 1.30),
        ),
    ),
    (
        "comedy_light",
        "轻喜剧",
        (
            ("搞笑", 1.25),
            ("喜剧", 1.20),
            ("爆笑", 1.20),
            ("幽默", 1.15),
            ("欢乐", 1.05),
            ("逗趣", 1.10),
            ("笑点", 1.15),
        ),
    ),
    (
        "romance_sweet",
        "浪漫甜宠",
        (
            ("浪漫", 1.35),
            ("唯美", 1.20),
            ("甜宠", 1.35),
            ("纯爱", 1.35),
            ("追爱", 1.35),
            ("心动", 1.25),
            ("撒糖", 1.25),
            ("恋爱", 1.30),
            ("甜蜜", 1.20),
            ("甜到了", 1.25),
            ("暧昧", 1.20),
            ("情侣", 1.20),
            ("深情", 1.20),
            ("表白", 1.20),
            ("约会", 1.15),
            ("撑伞", 1.30),
            ("接伞", 1.25),
            ("公主抱", 1.30),
            ("追抱", 1.30),
            ("披大衣", 1.25),
            ("雨中披衣", 1.30),
            ("耳边插花", 1.25),
            ("雨伞绅士", 1.30),
            ("只对你有感觉", 1.30),
        ),
    ),
    (
        "angst_fate",
        "宿命虐恋",
        (
            ("宿命感", 1.35),
            ("宿命", 1.25),
            ("虐恋", 1.35),
            ("虐心", 1.30),
            ("悲情", 1.25),
            ("破碎感", 1.25),
            ("遗憾", 1.15),
            ("意难平", 1.25),
            ("催泪", 1.20),
            ("凄美", 1.25),
            ("救赎", 1.15),
            ("雨天", 0.90),
            ("雨中", 1.00),
            ("伤感", 1.15),
        ),
    ),
    (
        "hype_energetic",
        "高燃热血",
        (
            ("高燃", 1.35),
            ("燃向", 1.35),
            ("劲爆", 1.30),
            ("炸裂", 1.25),
            ("热血", 1.25),
            ("带感", 1.20),
            ("炸场", 1.25),
            ("高能", 1.20),
            ("炫酷", 1.15),
            ("霸气", 1.10),
            ("爽感", 1.15),
            ("震撼", 1.10),
            ("震惊", 0.85),
            ("猛男", 0.95),
        ),
    ),
    (
        "dance_choreography",
        "热舞编舞",
        (
            ("热舞", 1.40),
            ("跳舞", 1.35),
            ("舞蹈", 1.35),
            ("双人舞", 1.40),
            ("群舞", 1.30),
            ("领舞", 1.30),
            ("舞者", 1.25),
            ("伴舞", 1.20),
            ("合跳", 1.30),
            ("翻跳", 1.30),
            ("舞步", 1.25),
            ("舞段", 1.25),
            ("编舞", 1.25),
            ("蹦迪", 1.20),
            ("抖肩舞", 1.35),
            ("陶俑舞", 1.35),
            ("控舞", 1.35),
            ("垫脚舞", 1.35),
            ("跳跃舞", 1.30),
            ("爵士舞", 1.30),
            ("街舞", 1.25),
            ("宅舞", 1.25),
            ("齐舞", 1.25),
            ("摆动", 1.05),
            ("jumpstyle", 1.35),
            ("coincidance", 1.35),
            ("dance", 1.25),
        ),
    ),
    (
        "music_beat_sync",
        "卡点节奏MV",
        (
            ("卡点", 1.40),
            ("踩点", 1.35),
            ("节拍", 1.30),
            ("节奏", 1.25),
            ("电音", 1.20),
            ("律动", 1.20),
            ("纯音乐", 1.10),
            ("bgm", 1.10),
            ("dj", 1.20),
            ("mv", 1.25),
            ("神曲", 1.15),
            ("混剪", 1.15),
            ("旋律", 1.10),
            ("原曲", 1.10),
            ("音乐", 0.95),
            ("歌曲", 1.00),
            ("吹口哨", 1.15),
            ("funk", 1.15),
        ),
    ),
    (
        "stage_concert",
        "舞台演出",
        (
            ("舞台", 1.35),
            ("演唱会", 1.35),
            ("巡演", 1.30),
            ("霓虹", 1.10),
            ("聚光灯", 1.25),
            ("观众", 1.05),
            ("登台", 1.25),
            ("唱歌", 1.20),
            ("公演", 1.25),
            ("偶像", 1.10),
            ("现场", 0.95),
        ),
    ),
    (
        "transition_transform",
        "变装转场换角",
        (
            ("转场", 1.35),
            ("变装", 1.35),
            ("变身", 1.30),
            ("换装", 1.30),
            ("快切", 1.30),
            ("蒙太奇", 1.20),
            ("运镜", 1.10),
            ("视觉替换", 1.05),
            ("换角", 1.05),
            ("一镜到底", 1.20),
        ),
    ),
    (
        "gesture_pov",
        "手势控舞POV",
        (
            ("手势控舞", 1.50),
            ("控舞", 1.40),
            ("手势", 1.30),
            ("手指", 1.25),
            ("第一人称", 1.30),
            ("第一视角", 1.30),
            ("pov", 1.30),
            ("遥控", 1.25),
            ("比手势", 1.35),
            ("比划", 1.20),
            ("提线", 1.20),
        ),
    ),
    (
        "duo_pair",
        "双人搭档",
        (
            ("双人", 1.30),
            ("两人", 1.15),
            ("两位", 1.10),
            ("男女主", 1.20),
            ("搭档", 1.15),
            ("姐妹", 1.15),
            ("合跳", 1.20),
            ("同框", 1.15),
            ("并排", 1.10),
            ("背靠背", 1.15),
            ("cp", 1.15),
        ),
    ),
    (
        "group_crowd",
        "群像群舞",
        (
            ("群舞", 1.35),
            ("全明星", 1.30),
            ("伴舞", 1.20),
            ("群像", 1.25),
            ("多人", 1.05),
        ),
    ),
    (
        "dialogue_drama",
        "台词短剧",
        (
            ("台词", 1.25),
            ("对白", 1.25),
            ("配音", 1.20),
            ("短剧", 1.25),
            ("情景剧", 1.25),
            ("小剧场", 1.20),
            ("演戏", 1.15),
            ("剧情", 1.05),
            ("对话", 1.15),
            ("干声", 1.10),
        ),
    ),
    (
        "maritime_survival",
        "海上求生",
        (
            ("海水过滤器", 1.50),
            ("水世界", 1.40),
            ("庇护所", 1.35),
            ("海上求生", 1.40),
            ("海边求生", 1.40),
            ("海上", 1.25),
            ("荒岛求生", 1.35),
            ("荒岛", 1.25),
        ),
    ),
    (
        "sandbox_gaming",
        "沙盒游戏冒险",
        (
            ("我的世界", 1.50),
            ("mc", 1.45),
            ("史蒂夫", 1.45),
            ("空岛", 1.45),
            ("挖矿", 1.45),
            ("方块冒险", 1.45),
            ("像素冒险", 1.40),
            ("冒险", 1.25),
        ),
    ),
    (
        "style_guofeng",
        "古风国韵",
        (
            ("古风", 1.35),
            ("国风", 1.35),
            ("中国风", 1.35),
            ("水墨", 1.30),
            ("汉服", 1.25),
            ("东方美学", 1.30),
            ("陶俑", 1.30),
            ("琵琶", 1.30),
            ("青花瓷", 1.35),
            ("咏春", 1.25),
            ("戏腔", 1.25),
            ("古典", 1.20),
            ("古建", 1.20),
        ),
    ),
    (
        "style_xianxia",
        "仙侠修仙",
        (
            ("仙侠", 1.45),
            ("修仙", 1.45),
            ("宗门", 1.40),
            ("剑修", 1.40),
            ("小师妹", 1.35),
            ("御剑", 1.35),
            ("飞升", 1.35),
        ),
    ),
    (
        "style_cyber_scifi",
        "赛博科幻",
        (
            ("赛博朋克", 1.45),
            ("赛博", 1.35),
            ("机甲", 1.40),
            ("科幻", 1.35),
            ("废土", 1.35),
            ("未来", 1.15),
            ("机械", 1.20),
            ("太空", 1.25),
        ),
    ),
    (
        "style_anime_2d",
        "二次元动漫",
        (
            ("二次元", 1.25),
            ("动漫", 1.25),
            ("番剧", 1.30),
            ("赛璐璐", 1.35),
            ("日系", 1.20),
            ("漫剧", 1.20),
            ("新海诚", 1.30),
        ),
    ),
    (
        "style_picturebook",
        "二维绘本插画",
        (
            ("绘本", 1.40),
            ("法式", 1.30),
            ("水粉", 1.35),
            ("手绘", 1.25),
            ("插画", 1.25),
            ("扁平", 1.25),
            ("水彩", 1.25),
        ),
    ),
    (
        "style_realistic_film",
        "写实胶片",
        (
            ("写实", 1.20),
            ("胶片", 1.30),
            ("复古", 1.25),
            ("电影感", 1.25),
            ("实拍", 1.15),
            ("市井", 1.20),
            ("港风", 1.25),
            ("写实真人", 1.25),
        ),
    ),
    (
        "style_3d_cartoon",
        "三维卡通",
        (
            ("三维卡通", 1.35),
            ("三维动画", 1.35),
            ("盲盒", 1.35),
            ("皮克斯", 1.30),
            ("3d", 1.10),
            ("q版", 1.20),
        ),
    ),
    # --- Competing non-template genre / format axes (critical for precision) ---
    (
        "combat_battle",
        "动作格斗决战",
        (
            ("决战", 1.45),
            ("对决", 1.45),
            ("打斗", 1.40),
            ("战斗", 1.35),
            ("格斗", 1.35),
            ("厮杀", 1.35),
            ("武打", 1.35),
            ("宗门大比", 1.45),
            ("搏斗", 1.35),
            ("大战", 1.30),
        ),
    ),
    (
        "suspense_horror",
        "悬疑恐怖怪谈",
        (
            ("后室", 1.50),
            ("伪人", 1.50),
            ("规则怪谈", 1.50),
            ("怪谈", 1.45),
            ("恐怖", 1.40),
            ("悬疑", 1.35),
            ("惊悚", 1.40),
            ("监控", 1.35),
            ("vhs", 1.35),
            ("暗黑", 1.20),
            ("诡异", 1.35),
        ),
    ),
    (
        "comic_strip",
        "条漫漫画",
        (
            ("条漫", 1.50),
            ("简笔画", 1.45),
            ("四格", 1.40),
            ("连环画", 1.40),
            ("漫画", 1.30),
            ("拟人", 1.15),
        ),
    ),
    (
        "commercial_ad",
        "商业广告",
        (
            ("商业广告", 1.50),
            ("tvc", 1.50),
            ("广告片", 1.45),
            ("微距大片", 1.45),
            ("广告", 1.35),
            ("宣传片", 1.35),
            ("带货", 1.35),
            ("种草", 1.30),
            ("品牌", 1.20),
        ),
    ),
    (
        "documentary_edu",
        "纪录科普教程",
        (
            ("纪录片", 1.50),
            ("科普", 1.50),
            ("教程", 1.45),
            ("教学", 1.40),
            ("力学", 1.40),
            ("建筑", 1.30),
            ("朝代", 1.35),
            ("递进挑战", 1.40),
            ("针法", 1.40),
            ("百科", 1.35),
            ("历史", 1.25),
        ),
    ),
    (
        "vlog_travel",
        "治愈旅行Vlog",
        (
            ("vlog", 1.50),
            ("旅行", 1.40),
            ("旅游", 1.40),
            ("治愈系", 1.35),
            ("治愈", 1.25),
            ("日落", 1.25),
            ("风景", 1.25),
            ("打卡", 1.25),
        ),
    ),
    (
        "trailer_cinema",
        "电影预告片",
        (
            ("预告片", 1.50),
            ("概念预告", 1.50),
            ("电影概念", 1.45),
            ("大片", 1.25),
        ),
    ),
    (
        "pet_cute",
        "萌宠动物",
        (
            ("萌宠", 1.40),
            ("宠物", 1.35),
            ("偷吃零食", 1.45),
            ("零食", 1.25),
            ("猫咪", 1.20),
            ("柴犬", 1.30),
            ("小狗", 1.20),
        ),
    ),
    (
        "daily_slice",
        "日常吐槽生活",
        (
            ("日常吐槽", 1.45),
            ("日常短片", 1.40),
            ("饭馆", 1.35),
            ("包粽子", 1.40),
            ("家常", 1.35),
            ("买菜", 1.35),
            ("日常", 1.15),
            ("吐槽", 1.10),
        ),
    ),
    (
        "vertical_format",
        "竖屏格式",
        (
            ("9:16", 1.30),
            ("竖屏", 1.25),
            ("抖音", 1.15),
            ("标题框", 1.25),
        ),
    ),
)


_CONCEPT_KEYS: tuple[str, ...] = tuple(c[0] for c in _SEMANTIC_CONCEPTS)


_CONCEPT_LABELS: tuple[str, ...] = tuple(c[1] for c in _SEMANTIC_CONCEPTS)


_NUM_CONCEPTS = len(_SEMANTIC_CONCEPTS)


_GENERIC_SINGLE_CONCEPTS = {
    "duo_pair",
    "group_crowd",
    "dialogue_drama",
    "comedy_light",
    "hype_energetic",
    "style_anime_2d",
    "style_realistic_film",
    "style_3d_cartoon",
    "style_guofeng",
    "vertical_format",
    "transition_transform",
}


def _tokenize(text: str) -> set[str]:
    """Tokenize mixed Chinese + English text into lowercase ASCII words and CJK bigrams/trigrams."""
    s = (text or "").lower()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z0-9]+", s):
        if len(w) >= 2:
            tokens.add(w)
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) <= 4:
            tokens.add(run)
        for i in range(len(run)):
            if i + 2 <= len(run):
                tokens.add(run[i : i + 2])
            if i + 3 <= len(run):
                tokens.add(run[i : i + 3])
    return tokens


def _tokenize_with_counts(text: str, *, include_unigrams: bool = False) -> dict[str, int]:
    """Frequency-preserving tokenizer for BM25F over ASCII words + CJK n-grams."""
    s = (text or "").lower()
    counts: dict[str, int] = {}
    for w in re.findall(r"[a-z0-9]+", s):
        if len(w) >= 2:
            counts[w] = counts.get(w, 0) + 1
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        rlen = len(run)
        if rlen <= 4:
            counts[run] = counts.get(run, 0) + 1
        for i in range(rlen):
            if include_unigrams:
                u = run[i]
                counts[u] = counts.get(u, 0) + 1
            if i + 2 <= rlen:
                bg = run[i : i + 2]
                counts[bg] = counts.get(bg, 0) + 1
            if i + 3 <= rlen:
                tg = run[i : i + 3]
                counts[tg] = counts.get(tg, 0) + 1
    return counts


def _doc_field_texts(doc: dict[str, Any]) -> dict[str, str]:
    """Extract structured searchable fields (excluding negative_boundaries)."""
    return {
        "title": str(doc.get("title") or ""),
        "aliases": " ".join(str(x) for x in (doc.get("aliases") or [])),
        "triggers": " ".join(str(x) for x in (doc.get("trigger_scenarios") or [])),
        "tags": " ".join(
            [
                *(str(x) for x in (doc.get("tags") or [])),
                str(doc.get("template_category") or ""),
                str(doc.get("source_video_mode") or ""),
                str(doc.get("sound_mode") or ""),
                str(doc.get("visual_domain") or ""),
            ]
        ),
        "details": " ".join(
            [
                str(doc.get("summary") or ""),
                str(doc.get("_gameplay_text") or ""),
                str(doc.get("_appearance_text") or ""),
            ]
        ),
    }


def _doc_corpus_tokens(doc: dict[str, Any]) -> set[str]:
    fields = _doc_field_texts(doc)
    return _tokenize(" ".join(fields.values()))


def _compute_doc_bm25_tf(doc: dict[str, Any]) -> tuple[dict[str, float], float, list[str]]:
    """Compute BM25F field-weighted term frequencies, effective doc length, and head tokens."""
    fields = _doc_field_texts(doc)
    tf: dict[str, float] = {}
    head_tokens: set[str] = set()
    include_uni = doc.get("entity_type") == "blueprint"
    for fname, ftext in fields.items():
        if not ftext or not ftext.strip():
            continue
        w = _BM25_FIELD_WEIGHTS[fname]
        fcounts = _tokenize_with_counts(ftext, include_unigrams=include_uni)
        is_head = fname in ("title", "aliases", "tags")
        for tok, cnt in fcounts.items():
            # Cap single-field repetition softly and down-weight CJK unigrams
            eff_cnt = 1.0 + math.log(cnt) if cnt > 1 else 1.0
            tok_scale = 0.35 if len(tok) == 1 else 1.0
            tf[tok] = round(tf.get(tok, 0.0) + w * eff_cnt * tok_scale, 3)
            if is_head and len(tok) >= 2:
                head_tokens.add(tok)
    # Effective length counts multi-char tokens (so unigram count doesn't distort dl)
    dl = sum(v for k, v in tf.items() if len(k) >= 2) or 1.0
    return tf, round(dl, 3), sorted(head_tokens)


def _extract_concept_weights(text: str, *, include_residual: bool = False) -> tuple[dict[int, float], float]:
    """Map text into sparse concept-index weights plus optional orthogonal residual norm.

    When ``include_residual=True`` (for user queries), unmapped content characters
    contribute an orthogonal residual norm component so queries full of unrelated
    out-of-domain nouns behave geometrically like dense neural embeddings.
    """
    low = (text or "").lower()
    if not low.strip():
        return {}, 0.0

    weights: dict[int, float] = {}
    covered: list[bool] = [False] * len(low) if include_residual else []

    for c_idx, (_ckey, _clabel, terms) in enumerate(_SEMANTIC_CONCEPTS):
        matched_w: list[float] = []
        for phrase, w in terms:
            is_ascii = phrase.isascii()
            if is_ascii and len(phrase) <= 3:
                pat = re.compile(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])")
                m = pat.search(low)
                if m:
                    matched_w.append(w)
                    if include_residual:
                        for p in range(m.start(), m.end()):
                            covered[p] = True
            else:
                pos = low.find(phrase)
                if pos != -1:
                    matched_w.append(w)
                    if include_residual:
                        while pos != -1:
                            for p in range(pos, pos + len(phrase)):
                                covered[p] = True
                            pos = low.find(phrase, pos + len(phrase))
        if matched_w:
            matched_w.sort(reverse=True)
            val = matched_w[0] + 0.32 * sum(matched_w[1:])
            weights[c_idx] = round(min(2.6, val), 4)

    residual_norm = 0.0
    if include_residual:
        uncovered_chars: list[str] = []
        for idx, ch in enumerate(low):
            if not covered[idx]:
                uncovered_chars.append(ch)
        uncovered_str = "".join(uncovered_chars)
        uncovered_str = _QUERY_FILLER_RE.sub("", uncovered_str)
        rem_cjk = len(re.findall(r"[\u4e00-\u9fff]", uncovered_str))
        rem_ascii = len(re.findall(r"[a-z0-9]{2,}", uncovered_str))
        # Each unmapped content chunk contributes orthogonal residual norm
        residual_units = rem_cjk / 2.0 + rem_ascii
        if residual_units > 0.5:
            residual_norm = round(0.72 * math.sqrt(residual_units), 4)

    return weights, residual_norm


def _doc_concept_weights(doc: dict[str, Any]) -> dict[int, float]:
    """Compute concept weights for a catalog document across weighted fields."""
    if doc.get("entity_type") == "character":
        return {}
    # Only include sound_mode when it indicates pure music (avoid "原声台词对口型" on MVs triggering dialogue_drama)
    smode = str(doc.get("sound_mode") or "")
    smode_hint = smode if "纯音乐" in smode else ""
    # Weight title/aliases/tags slightly higher than long gameplay descriptions
    head_text = " ".join(
        [
            str(doc.get("title") or ""),
            " ".join(str(x) for x in (doc.get("aliases") or [])),
            " ".join(str(x) for x in (doc.get("tags") or [])),
            str(doc.get("template_category") or ""),
            smode_hint,
            str(doc.get("default_aspect_ratio") or ""),
            str(doc.get("visual_domain") or ""),
        ]
    )
    body_text = " ".join(
        [
            " ".join(str(x) for x in (doc.get("trigger_scenarios") or [])),
            str(doc.get("summary") or ""),
            str(doc.get("_gameplay_text") or ""),
        ]
    )
    w_head, _ = _extract_concept_weights(head_text, include_residual=False)
    w_body, _ = _extract_concept_weights(body_text, include_residual=False)
    merged: dict[int, float] = {}
    for c_idx in set(w_head) | set(w_body):
        val = 1.15 * w_head.get(c_idx, 0.0) + 0.85 * w_body.get(c_idx, 0.0)
        if val > 0.0:
            merged[c_idx] = round(min(2.8, val), 4)
    return merged


def _idf_from_df(n_docs: int, df: int) -> float:
    """Smooth Robertson-Sparck Jones BM25 IDF (non-negative, corpus-driven)."""
    return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))


_SINGLE_CHAR_LEFT_BOUND = r"(?:^|[\s,，、。！？；：:\(\（\"'“”《》「」/\\])"


_SINGLE_CHAR_RIGHT_BOUND = r"(?=$|[\s,，、。！？；：:\)\）\"'“”《》「」/\\])"


def _compact_ascii(text: str) -> str:
    """Normalize ASCII runs by lowercasing and removing spaces/underscores/hyphens."""
    return re.sub(r"[\s_\-]+", "", (text or "").lower())


def _levenshtein_bounded(a: str, b: str, max_dist: int = 1) -> int:
    """Compute Levenshtein edit distance with early cutoff at ``max_dist + 1``."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            v = min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost)
            curr.append(v)
            if v < row_min:
                row_min = v
        if row_min > max_dist:
            return max_dist + 1
        prev = curr
    return prev[-1]


def _fuzzy_ascii_alias_hit(al_compact: str, query: str) -> bool:
    """Allow general 1-edit typo tolerance for long ASCII aliases (>= 8 chars) without hardcoding typos."""
    if len(al_compact) < 8:
        return False
    for m in re.finditer(r"[a-z0-9][a-z0-9\s_\-]{5,40}[a-z0-9]", (query or "").lower()):
        cand = _compact_ascii(m.group(0))
        if abs(len(cand) - len(al_compact)) <= 1 and _levenshtein_bounded(al_compact, cand, max_dist=1) <= 1:
            return True
    return False


def _alias_matches_with_boundary(alias_low: str, q_low: str, entity_type: str) -> bool:
    """Check whether an alias appears in query with clean ASCII/1-char CJK boundaries."""
    if not alias_low or not q_low:
        return False
    if len(alias_low) == 1:
        if entity_type == "character" and re.fullmatch(r"[\u4e00-\u9fff]", alias_low):
            if alias_low == q_low:
                return True
            pat = re.compile(_SINGLE_CHAR_LEFT_BOUND + re.escape(alias_low) + _SINGLE_CHAR_RIGHT_BOUND)
            return bool(pat.search(q_low))
        return False
    if alias_low in q_low:
        if re.fullmatch(r"[a-z0-9]+", alias_low) and len(alias_low) <= 3:
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(alias_low)}(?![a-z0-9])", q_low))
        return True
    if len(q_low) >= 3 and q_low in alias_low and (len(q_low) / max(1, len(alias_low))) >= 0.55:
        return True
    return False


_CHARACTER_DESCRIPTORS = re.compile(
    r"(?<![a-z0-9])ai(?![a-z0-9])|少女|二次元|动漫|女孩|人物|角色|可爱|萌娘|男生|女生|真人|卡通", re.I
)


def _character_work(query: str, doc: dict[str, Any]) -> str:
    """Require both an explicit work title and evidence linking it to this character."""
    if doc["entity_type"] != "character":
        return ""
    match = re.fullmatch(r"(?:《([^《》]{2,80})》|([^《》]{2,80}?))(?:角色|人物)?", query)
    if not match:
        return ""
    name = doc["title"].strip().lower()
    work = match[1] or match[2]
    if name.endswith((f"（{work}）", f"({work})")):
        return work
    if not any(f"《{work}》" in str(text).lower() for text in doc.get("trigger_scenarios") or ()):
        return ""
    if any(str(alias).strip().lower() in (work + name, name + work) for alias in doc.get("aliases") or ()):
        return work
    return ""


def lexical(
    query: str,
    q_tokens: set[str],
    q_unigrams: set[str],
    doc: dict[str, Any],
    n_docs: int,
    avgdl: float,
    df_map: dict[str, int],
) -> dict[str, Any]:
    q_low = (query or "").lower().strip()
    q_compact = _compact_ascii(query)
    reasons: list[str] = []
    matched_aliases: list[str] = []
    alias_score = 0.0

    # 1. Exact / boundary-aware / 1-edit ASCII alias matching
    alias_hit = False
    best_alias_len = 0
    for al in [doc["title"], *doc.get("aliases", [])]:
        al_low = str(al or "").lower().strip()
        al_compact = _compact_ascii(al_low)
        if not al_low:
            continue
        is_ascii_al = bool(re.fullmatch(r"[a-z0-9\s_\-]+", al_low))
        if al_low == q_low or (is_ascii_al and len(al_compact) >= 4 and al_compact == q_compact):
            alias_score = 6.0
            alias_hit = True
            best_alias_len = max(best_alias_len, len(al_low))
            matched_aliases.append(al_low)
            reasons.append(f"精确命中名称/别名「{al}」")
            break
        elif _alias_matches_with_boundary(al_low, q_low, doc["entity_type"]) or (
            is_ascii_al and len(al_compact) >= 5 and al_compact in q_compact
        ):
            eff_len = max(2, len(al_low)) if (doc["entity_type"] == "character" and len(al_low) == 1) else len(al_low)
            bonus = 4.2 if (doc["entity_type"] == "character" and len(al_low) == 1) else min(4.8, 2.4 + 0.35 * eff_len)
            matched_aliases.append(al_low)
            if eff_len > best_alias_len:
                alias_score = max(alias_score, bonus)
                best_alias_len = eff_len
                alias_hit = True
                reasons.append(f"命中名称/别名「{al}」")
        elif is_ascii_al and _fuzzy_ascii_alias_hit(al_compact, query):
            matched_aliases.append(al_low)
            if len(al_compact) > best_alias_len:
                alias_score = max(alias_score, 3.8)
                best_alias_len = len(al_compact)
                alias_hit = True
                reasons.append(f"近似命中别名「{al}」")

    # 2. Structured-field BM25F scoring with maximal n-gram deduplication
    if doc["entity_type"] == "character" and q_low == doc["id"].lower():
        alias_hit = True
        alias_score = 6.0
        reasons.append(f"精确命中角色 ID「{doc['id']}」")
    dtf: dict[str, float] = doc.get("_bm25_tf") or {}
    dl = float(doc.get("_bm25_dl") or 1.0)
    norm_denom_factor = _BM25_K1 * (1.0 - _BM25_B + _BM25_B * (dl / max(1.0, avgdl)))

    overlap = [t for t in q_tokens if t in dtf]
    bm25_raw = 0.0
    rare_hits: list[str] = []
    maximal_overlap: list[str] = []
    if overlap:
        # Collapse subsumed overlapping n-grams (e.g. "二次"/"次元" inside "二次元")
        maximal_overlap = maximal_terms(overlap, min_length=1)
        rare_idf_thresh = 0.90 if doc["entity_type"] == "blueprint" else 1.25
        for tok in maximal_overlap:
            idf = _idf_from_df(n_docs, df_map.get(tok, 1))
            tf_v = float(dtf[tok])
            bm25_raw += idf * (tf_v * (_BM25_K1 + 1.0)) / (tf_v + norm_denom_factor)
            if len(tok) >= 2 and idf >= rare_idf_thresh:
                rare_hits.append(tok)

    # Rare content CJK unigram boost (only when multi-char or alias evidence already exists)
    if (alias_hit or rare_hits) and q_unigrams and doc["entity_type"] == "blueprint":
        covered_chars = set("".join(maximal_overlap))
        for u in q_unigrams:
            if u in dtf and u not in covered_chars:
                u_idf = _idf_from_df(n_docs, df_map.get(u, 1))
                if u_idf >= 2.2:
                    tf_v = float(dtf[u])
                    bm25_raw += 0.25 * u_idf * (tf_v * (_BM25_K1 + 1.0)) / (tf_v + norm_denom_factor)

    # Saturating BM25 scaling into [0, 3.2)
    bm25_score = 3.2 * (bm25_raw / (bm25_raw + 3.6)) if bm25_raw > 0.0 else 0.0

    confidence = None
    if doc["entity_type"] == "character":
        specific = _tokenize(_CHARACTER_DESCRIPTORS.sub(" ", query))
        confidence = "high" if alias_hit else "medium" if any(len(t) >= 2 and t in dtf for t in specific) else "weak"

    # A short work name alone contributes only one rare token. Keep the
    # generic precision gate unchanged and rank below a direct name match.
    if not alias_hit and (work := _character_work(q_low, doc)):
        alias_score = 2.4
        confidence = "medium"
        alias_hit = True
        reasons.append(f"命中角色所属作品《{work}》")

    # Precision gate for pure lexical non-alias recall
    if alias_hit:
        lex_qualified = True
    else:
        min_rare = 2 if doc["entity_type"] in ("blueprint", "character") else 1
        min_bm25 = 1.15 if doc["entity_type"] in ("blueprint", "character") else 0.65
        lex_qualified = len(rare_hits) >= min_rare and bm25_score >= min_bm25
        # For blueprints with zero title/alias/tag hits (pure trigger/body incidental overlap),
        # require stronger query-length-normalized lexical density so a long unrelated query
        # mentioning an example character name + generic noun (e.g. "大肥鱼...短剧") never false-hits.
        if lex_qualified and doc["entity_type"] == "blueprint":
            head_toks = set(doc.get("_head_tokens") or ())
            has_head_hit = any(t in head_toks for t in rare_hits)
            if not has_head_hit:
                q_multi_cnt = max(1, len([t for t in q_tokens if len(t) >= 2]))
                if len(rare_hits) < 3 and (bm25_raw / math.sqrt(q_multi_cnt + 2.0)) < 1.35:
                    lex_qualified = False

    sample_terms = sorted(
        rare_hits or maximal_overlap,
        key=lambda t: _idf_from_df(n_docs, df_map.get(t, 1)),
        reverse=True,
    )[:4]

    return {
        "match_confidence": confidence,
        "alias_hit": alias_hit,
        "alias_score": alias_score,
        "bm25_raw": bm25_raw,
        "bm25_score": bm25_score if lex_qualified else 0.0,
        "lex_qualified": lex_qualified,
        "lex_total": alias_score + (bm25_score if lex_qualified else 0.0),
        "reasons": reasons,
        "sample_terms": sample_terms,
        "matched_aliases": sorted(set(matched_aliases)),
    }

def maximal_terms(tokens, *, min_length=2):
    """Source maximal-ngram rule without a quadratic all-pairs token scan."""
    tokens = {token for token in tokens if len(token) >= min_length}
    lengths = sorted({len(token) for token in tokens})
    contained = set()
    for token in tokens:
        for size in lengths:
            if size >= len(token):
                break
            for offset in range(len(token)-size+1):
                part = token[offset:offset+size]
                if part in tokens:
                    contained.add(part)
    return sorted(tokens-contained)
