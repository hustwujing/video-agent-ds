"""Server-owned discovery limits shared by admission and the isolated CLI."""
import re
from urllib.parse import urlsplit


IMAGE_TASK_TYPES = ('character_art', 'scene_env', 'prop_weapon', 'style_ref', 'real_photo', 'meme_frame')
TASK_TYPES = (*IMAGE_TASK_TYPES, 'video_meme')
MAX_RESULTS = 8
MAX_REFERENCE_RESULTS = 5
MAX_PAGE = 20
MAX_CANDIDATES = 64
MAX_SITES = 8
MAX_EXCLUSIONS = 64
MAX_EXCLUDE_KEYWORDS = 16
MAX_KEYWORD_LENGTH = 64
HTTP_WORKERS = 2
IMAGE_INDEX_MAX_BYTES = 4 * 1024 * 1024
IMAGE_INDEX_MAX_RECORDS = 2048
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
MAX_IMAGE_EDGE = 8192


def validate_image_dimensions(width: int, height: int) -> None:
    if (min(width, height) < 1 or max(width, height) > MAX_IMAGE_EDGE
            or width * height > MAX_IMAGE_PIXELS):
        raise ValueError('参考图片尺寸无效或超过像素上限')


def integer(value, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'{name} 必须是 {minimum}～{maximum} 的整数')
    return value


def text(value, name: str, maximum: int, *, required=False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (required and not value.strip()):
        raise ValueError(f'{name} 必须是 {maximum} 字以内' + ('的非空文本' if required else '的文本'))
    if any(ord(char) < 32 and char not in '\n\r\t' for char in value):
        raise ValueError(name + ' 包含无效控制字符')
    return value.strip()


def validate_options(args: dict, *, images: bool) -> dict:
    if not isinstance(args, dict):
        raise ValueError('检索参数必须是对象')
    result = dict(args)
    if 'subject' in args:
        result['subject'] = text(args['subject'], 'subject', 80, required=True)
    if 'probe' in args:
        if images or type(args['probe']) is not bool:
            raise ValueError('probe 只支持参考检索的布尔值')
        if args['probe'] and args.get('direct_analyze'):
            raise ValueError('probe 查证不能同时要求 direct_analyze 自动分析')
    result['query'] = text(args.get('query', ''), 'query', 1000, required=images)
    result['page'] = integer(args.get('page', 1), 'page', 1, MAX_PAGE)
    task = args.get('task_type', 'character_art' if images else '')
    if task not in (IMAGE_TASK_TYPES if images else ('', *TASK_TYPES)):
        raise ValueError('task_type 不属于支持的检索类型')
    result['task_type'] = task
    sites = args.get('preferred_sites', [])
    if not isinstance(sites, list) or len(sites) > MAX_SITES:
        raise ValueError(f'preferred_sites 最多 {MAX_SITES} 个站点')
    for site in sites:
        text(site, 'preferred_sites', 256, required=True)
        parsed = urlsplit(site if '://' in site else '//' + site.removeprefix('site:'))
        host = parsed.hostname or ''
        if (parsed.scheme not in ('', 'https', 'http') or parsed.username or parsed.password
                or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}', host)
                or parsed.query or parsed.fragment):
            raise ValueError('preferred_sites 必须是有效的公开站点名或网页地址')
    result['preferred_sites'] = list(dict.fromkeys(sites))
    if images:
        result['limit'] = integer(args.get('limit', 4), 'limit', 1, MAX_RESULTS)
        for name, allowed in (('aspect_hint', ('any', 'portrait', 'landscape', 'square')),
                              ('style_hint', ('any', 'anime', 'illustration', 'photo', 'transparent'))):
            if args.get(name, 'any') not in allowed:
                raise ValueError(name + ' 不属于支持的筛选条件')
            result[name] = args.get(name, 'any')
        excluded = args.get('exclude_tokens', [])
        if (not isinstance(excluded, list) or len(excluded) > MAX_EXCLUSIONS
                or any(not isinstance(token, str) or not re.fullmatch(r'(?:research_img:[0-9a-f]{12}|[0-9a-f]{40})', token)
                       for token in excluded)):
            raise ValueError(f'exclude_tokens 最多 {MAX_EXCLUSIONS} 个已返回的图片引用或内容摘要')
        result['exclude_tokens'] = list(dict.fromkeys(excluded))
        keywords = args.get('exclude_keywords', [])
        if not isinstance(keywords, list) or len(keywords) > MAX_EXCLUDE_KEYWORDS:
            raise ValueError(f'exclude_keywords 最多 {MAX_EXCLUDE_KEYWORDS} 个排除词')
        if keywords:
            result['exclude_keywords'] = list(dict.fromkeys(
                text(word, 'exclude_keywords', MAX_KEYWORD_LENGTH, required=True) for word in keywords
            ))
    else:
        result['url'] = text(args.get('url', ''), 'url', 2048)
        if not result['query'] and not result['url']:
            raise ValueError('query 和 url 不能同时为空')
        result['context_hint'] = text(args.get('context_hint', ''), 'context_hint', 1000)
        result['max_candidates'] = integer(args.get('max_candidates', 3), 'max_candidates', 1, MAX_REFERENCE_RESULTS)
        if args.get('scope', 'auto') not in ('auto', 'bilibili', 'moegirl', 'character', 'web'):
            raise ValueError('scope 不属于支持的检索范围')
    for name in ('enable_site_guided', 'enable_vlm_filter', 'direct_analyze'):
        if name in args and type(args[name]) is not bool:
            raise ValueError(name + ' 必须是布尔值')
    return result
