"""Bind original task identifiers to the failure returned through MCP."""


def task_guidance(operation, detail):
    identity = f"task_id={operation['task_id']}，revision={operation['revision']}"
    if detail['code'] in {'storyboard_output_incomplete', 'scriptwriter_output_incomplete'}:
        return f"原任务 {identity}。模型已结束，没有完整输出。不要重发或用模型请求编号查询，告知用户具体原因并等待决定。"
    return f"原任务 {identity}。查询时仅传 action=get 和上述 task_id。{detail['guidance']}"
