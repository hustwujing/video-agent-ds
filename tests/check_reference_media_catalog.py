"""Compare public catalog literals offline. No imports from the reference repositories.

python3 tests/check_reference_media_catalog.py --ai-tool PATH [--ali PATH]
Names are case sensitive. Candidate mappings require independent route acceptance.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path
import re
import sys
import warnings


ROOT = Path(__file__).resolve().parents[1]
GPT = 'gpt-image-2'
TIERS = ('1K', '2K', '4K')
RATIOS = ('1:1', '2:1', '4:3', '3:4', '16:9', '9:16', '21:9', '9:21')
# Ali aea27858, public catalog name -> candidate DS profile. Never infer aliases by prefix.
ALI = {
    'image': {'seedream-5.0': 'seedream-5.0-pro'},
    'video': {'sed2': 'sed2', 'happywan': 'happywan', 'pixverse-v7': 'paiwo-v7'},
}
SOURCE_LIMIT = 512 * 1024


class CatalogError(Exception):
    """Only local diagnostics may be included in the report."""


def require(ok: bool, message: str) -> None:
    if not ok:
        raise CatalogError(message)


def declarations(root: Path, relative: str) -> dict[str, ast.expr]:
    path = root / relative
    try:
        require(path.is_file() and path.resolve() == root.resolve() / relative,
                f'{relative} must be a regular source file without redirects')
        with path.open('rb') as source:
            data = source.read(SOURCE_LIMIT + 1)
        require(len(data) <= SOURCE_LIMIT, f'{relative} exceeds source limit')
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            tree = ast.parse(data.decode('utf-8-sig'))
    except (OSError, RuntimeError, ValueError, SyntaxError, Warning):
        raise CatalogError(f'cannot read or parse {relative}') from None
    result = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in {
                'IMAGE', 'VIDEO', 'MODEL_CONFIGS', 'VIDEO_MODEL_CONFIGS',
                '_SIZE_MAP', 'DEFAULT_MEDIA_CATALOG',
            }:
                require(target.id not in result and len(targets) == 1, f'ambiguous declaration in {relative}')
                result[target.id] = node.value
    return result


def string(node: ast.expr | None) -> str:
    require(isinstance(node, ast.Constant) and type(node.value) is str, 'expected a string literal')
    return node.value


def fields(node: ast.expr) -> dict[str, ast.expr]:
    require(isinstance(node, ast.Dict), 'expected a dictionary literal')
    keys = [string(key) for key in node.keys]
    require(len(keys) == len(set(keys)), 'duplicate dictionary key')
    return dict(zip(keys, node.values))


def valid_dimensions(width: int, height: int) -> bool:
    return (0 < min(width, height) and max(width, height) <= 3840
            and width % 16 == height % 16 == 0
            and max(width, height) <= 3 * min(width, height)
            and 655_360 <= width * height <= 8_294_400)


def check_boundaries() -> None:
    # Each invalid case violates only one dimension rule. Also test portrait inputs.
    for expected, pairs in (
        (True, [(1024, 640), (2880, 2880), (3840, 2160), (1536, 512)]),
        (False, [(1024, 624), (2896, 2880), (3856, 1920), (1552, 512), (1025, 768)]),
    ):
        for width, height in pairs:
            for w, h in ((width, height), (height, width)):
                require(valid_dimensions(w, h) == expected, 'dimension boundary check failed')


def check_gpt(model: ast.expr, sizes: ast.expr) -> dict:
    spec = fields(model)
    for key, values in (('ratios', RATIOS), ('resolutions', TIERS)):
        array = spec[key]
        require(isinstance(array, ast.List) and len(array.elts) == len(values)
                and {string(v) for v in array.elts} == set(values), f'GPT Image 2 {key} changed')
    require(string(spec['model_id']) == GPT, 'GPT Image 2 model id changed')
    for flag in ('supports_image', 'supports_multi'):
        value = spec[flag]
        require(isinstance(value, ast.Constant) and value.value is True, f'GPT Image 2 {flag} changed')
    counts = {'max_images': 4, 'max_reference_images': 16}
    for name, required in counts.items():
        value = spec[name]
        require(isinstance(value, ast.Constant) and type(value.value) is int
                and value.value == required, f'GPT Image 2 {name} changed')
    table = fields(sizes)
    require(set(table) == set(TIERS), 'expected exactly three resolution tiers')
    result = {}
    for tier in TIERS:
        row = fields(table[tier])
        require(set(row) == set(RATIOS), f'expected eight distinct ratios for {tier}')
        result[tier] = {}
        for ratio in RATIOS:
            size = string(row[ratio])
            require(re.fullmatch(r'[1-9][0-9]{0,3}x[1-9][0-9]{0,3}', size) is not None,
                    f'invalid size literal at {tier} {ratio}')
            width, height = map(int, size.split('x'))
            x, y = map(int, ratio.split(':'))
            require(valid_dimensions(width, height) and width * y == height * x,
                    f'invalid dimensions or aspect ratio at {tier} {ratio}')
            result[tier][ratio] = size
    for ratio in RATIOS:
        widths = [int(result[t][ratio].split('x')[0]) for t in TIERS]
        require(widths[0] < widths[1] < widths[2], f'non-increasing sizes for {ratio}')
    return {**counts, 'size_count': sum(map(len, result.values())), 'sizes': result}


def check_ali(root: Path) -> None:
    source = declarations(root, 'src/sandbox_harness/common/catalog/media_catalog.py')
    models = source['DEFAULT_MEDIA_CATALOG']
    require(isinstance(models, ast.Tuple), 'expected an Ali catalog tuple')
    found = []
    for item in models.elts:
        require(isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                and item.func.id == 'MediaModelSpec' and len(item.args) >= 2, 'unknown Ali catalog entry')
        kind = string(item.args[0])
        if kind in ALI:
            found.append((kind, string(item.args[1])))
    expected = [(kind, name) for kind, names in ALI.items() for name in names]
    require(sorted(found) == sorted(expected), 'Ali image or video catalog changed')


def compare(ds: set[str], reference: set[str]) -> dict:
    return {
        'matching_ds': sorted(ds & reference),
        'missing_ds_profiles': sorted(ds - reference),
        'reference_count': len(reference),
        'reference_only_count': len(reference - ds),
    }


def inspect_catalog(ai_tool: Path, ali: Path | None) -> dict:
    check_boundaries()
    if ali is not None:
        check_ali(ali)
    local = declarations(ROOT, 'shared/generation_profiles.py')
    images = fields(declarations(ai_tool, 'common/image/models.py')['MODEL_CONFIGS'])
    videos = fields(declarations(ai_tool, 'common/video/models.py')['VIDEO_MODEL_CONFIGS'])
    sizes = declarations(ai_tool, 'common/image/providers/openai_image.py')['_SIZE_MAP']
    report = {'gpt_image_2': check_gpt(images[GPT], sizes), 'ali_source_checked': ali is not None}
    for kind, models, expected in (('image', images, 18), ('video', videos, 15)):
        ds = set(fields(local[kind.upper()]))
        require(len(ds) == expected, f'DS {kind} profile count changed')
        candidates = set(ALI[kind].values())
        if kind == 'image':
            candidates.add(GPT)
        require(candidates <= ds, f'missing DS candidate for {kind}')
        report[kind] = {
            'ds_count': len(ds),
            'ai_tool_exact': compare(ds, set(models)),
            'ali_exact': compare(ds, set(ALI[kind])),
            'ali_candidate_to_ds': ALI[kind],
            'first_batch_candidates': compare(ds, candidates),
            'outside_both': sorted(ds - candidates - set(models)),
        }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ai-tool', type=Path, required=True)
    parser.add_argument('--ali', type=Path, help='also verify the pinned Ali image and video model names')
    args = parser.parse_args()
    try:
        report = inspect_catalog(args.ai_tool, args.ali)
    except CatalogError as error:
        print(f'FAIL {error}', file=sys.stderr)
        return 1
    except KeyError:
        print('FAIL missing required catalog declaration or public field', file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
