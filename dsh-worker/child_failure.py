"""Bind original task identifiers to the failure returned through MCP."""
from contextlib import contextmanager
from shared import db
from shared.errors import Cancelled, Failure, OperationError, from_exception
from shared.error_diagnostics import exception_details, report


def task_guidance(operation, detail):
    identity = f"task_id={operation['task_id']}，revision={operation['revision']}"
    if detail['code'] in {'storyboard_response_invalid', 'scriptwriter_response_invalid'}:
        return f"原任务 {identity}。模型返回的内容未通过校验，已保留原回执。向用户说明原因，等待用户决定是否重新生成，禁止自动重发。"
    if detail['code'] in {'storyboard_output_incomplete', 'scriptwriter_output_incomplete'}:
        return f"原任务 {identity}。模型已结束，没有完整输出。不要重发或用模型请求编号查询，告知用户具体原因并等待决定。"
    return f"原任务 {identity}。查询时仅传 action=get 和上述 task_id。{detail['guidance']}"


@contextmanager
def result_boundary(operation, role, effect, phase='recovery'):
    # The model outcome is already known. Local result handling cannot undo it.
    try:
        yield
    except (Cancelled, db.LeaseLost):
        raise
    except Exception as error:
        cause = from_exception(error, phase)
        code, message = cause.code, cause.message
        if code in {'invalid_input', 'media_input_missing', 'execution_failed', 'internal_decode_failed'}:
            code = role + '_result_' + phase + '_failed'
            label = '编剧' if role == 'scriptwriter' else '分镜'
            message = label + {'recovery': '原结果无法读取或校验', 'publication': '结果发布失败',
                               'presentation': '结果已发布，但展示失败'}[phase]
        report(role + '.result_failed', task_id=operation['task_id'], revision=operation['revision'],
               error_code=code, error_phase=phase, side_effect_state=effect,
               error_type=type(error).__name__, **exception_details(error))
        guidance = task_guidance(operation, {'code':code, 'guidance':'仅核对原结果，不要自动重新生成。'})
        raise OperationError(Failure(code, message, phase, guidance, False, effect)) from error


def result_error(operation, role, effect, phase, error, save_receipt):
    """Keep the original exception even when late receipt persistence fails."""
    if phase == 'publication':
        try:
            save_receipt()
        except (Cancelled, db.LeaseLost):
            raise
        except Exception as secondary:
            report(role + '.result_receipt_failed', task_id=operation['task_id'], revision=operation['revision'],
                   error_phase=phase, side_effect_state=effect, error_type=type(secondary).__name__,
                   **exception_details(secondary))
    with result_boundary(operation, role, effect, phase):
        raise error
