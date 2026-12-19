"""Whole-message design acknowledgement grammar mirrored from the source GUI."""
import re

from .business import checked_id

MAX_TEXT=65536
PROCEED=re.compile(r'(?:请)?(?:继续|(?:直接|继续|开始)?(?:拍摄|试拍|开拍|生成视频|拍视频|下一步))')
SKIP=re.compile(r'(?:跳过|不用|无需)(?:确认图片|确认参考图|验图|看图|图片确认|参考图确认|图片审核)')
CONFIRM=[re.compile(pattern) for pattern in (
    r'(?:确认采用|确认|采用)(?:全部|所有|这批|这些|这(?:\d+|几|两)?张)?(?:图片|参考图|定妆图|图)',
    r'(?:确认采用|确认|采用)(?:这(?:\d+|几|两)?个)?(?:分镜|镜头)',
    r'(?:确认采用|确认|采用)「[^」]+」(?:这一版|这版)?',
    r'(?:这些|这批|所有|全部|两张|这几张)?(?:参考图|定妆图|图片|图像|图)?(?:都|全部|均)?(?:已?确认(?:通过|采用|了)?|通过|没问题|可以了?|满意)',
)]


def parse(text):
    if not isinstance(text,str) or len(text)>MAX_TEXT:return None
    body=text.strip();targets=None
    citation=re.match(r'^\s*\[引用素材：([\s\S]*?)\]\s*(.*)$',body)
    if citation:
        raw=re.findall(r'（([^（）]+)）',citation[1])
        targets=list(dict.fromkeys(item.strip() for item in raw if item.strip()))
        if not targets or len(targets)>100:return None
        try:
            for target in targets:checked_id(target)
        except ValueError:return None
        body=citation[2].strip()
    clean=re.sub(r'[。.!！\s]','',body)
    if clean.startswith('请'):clean=clean[1:]
    parts=re.split('[，,]',clean)
    if len(parts)>2 or len(parts)==2 and parts[1] and not PROCEED.fullmatch(parts[1]):return None
    answer=parts[0]
    skipped=bool(SKIP.fullmatch(answer))
    if not (skipped or PROCEED.fullmatch(answer) or any(pattern.fullmatch(answer) for pattern in CONFIRM)):return None
    return {'targets':targets,'state':'skipped' if skipped else 'confirmed'}
