"""Bounded, non-executing checks of direct literal edit-kit input selections."""
import ast

MAX_SCRIPT_BYTES = 128 * 1024
MAX_SCRIPT_NODES = 8192


def validate_selectors(spec):
    code = spec.get('code')
    language = spec.get('language', 'python')
    if language not in ('python', 'bash') or not isinstance(code, str) or not code.strip():
        raise ValueError('请提供有效的 language 和非空 code')
    if len(code.encode('utf-8')) > MAX_SCRIPT_BYTES:
        raise ValueError('脚本不能超过 128 KiB')
    if language != 'python':
        return
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError):
        raise ValueError('Python 脚本语法无效，请修正后提交') from None
    if sum(1 for _ in ast.walk(tree)) > MAX_SCRIPT_NODES:
        raise ValueError('Python 脚本结构过于复杂，请缩减后提交')
    modules, functions = set(), set()
    paths = set(spec.get('workspace_paths', []))
    assets = set(spec.get('upload_ids', []))
    refs = {'workspace:' + path for path in paths} | {'asset:' + aid for aid in assets}
    for statement in tree.body:
        call = getattr(statement, 'value', None)
        if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.Expr)) and isinstance(call, ast.Call):
            target = call.func
            known = (isinstance(target, ast.Name) and target.id in functions) or (
                isinstance(target, ast.Attribute) and target.attr == 'require_input'
                and isinstance(target.value, ast.Name) and target.value.id in modules)
            if known and not call.args and all(k.arg and isinstance(k.value, ast.Constant) for k in call.keywords):
                values = {k.arg: k.value.value for k in call.keywords}
                _validate_literal(values, refs, paths, assets, statement.lineno)
        # Rebound aliases, nested scopes and computed calls are left to the
        # actual sandbox helper. Never execute code or infer additional files.
        bound = {n.id for n in ast.walk(statement) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
        bound.update(n.name for n in ast.walk(statement) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
        bound.update(n.value.id for n in ast.walk(statement) if isinstance(n, ast.Attribute)
                     and isinstance(n.ctx, ast.Store) and isinstance(n.value, ast.Name))
        modules.difference_update(bound)
        functions.difference_update(bound)
        if isinstance(statement, ast.Import):
            for name in statement.names:
                alias = name.asname or name.name.split('.')[0]
                modules.discard(alias); functions.discard(alias)
                if name.name == 'edit_kit':
                    modules.add(alias)
        elif isinstance(statement, ast.ImportFrom):
            for name in statement.names:
                alias = name.asname or name.name
                modules.discard(alias); functions.discard(alias)
                if statement.module == 'edit_kit' and name.name == 'require_input' and not statement.level:
                    functions.add(alias)


def _validate_literal(values, refs, paths, assets, line):
    reason = None
    if set(values) - {'ref', 'role', 'suffix'} or any(v is not None and (not isinstance(v, str) or not v or len(v) > (1010 if k == 'ref' else 1000)) for k, v in values.items()):
        reason = '选择参数只接受非空 ref、role、suffix 字符串'
    elif values.get('role'):
        reason = 'run_edit_script 未绑定 role；请用 ref="workspace:<所选路径>" 或 ref="asset:<附件ID>"'
    elif values.get('ref') and values['ref'] not in refs:
        reason = 'ref 不在 workspace_paths/upload_ids 选择清单中'
    elif not assets and not values.get('ref'):
        suffix = values.get('suffix')
        matches = [path for path in paths if not suffix or path.endswith(suffix)]
        # Remote staging hashes filenames and normalizes extensions. No match
        # against the original name alone does not prove runtime absence.
        if len(matches) > 1 or (not suffix and not matches):
            reason = '选择条件不能唯一匹配已选素材；请用完整 ref'
    if reason:
        raise ValueError(f'第 {line} 行 require_input：{reason}')
