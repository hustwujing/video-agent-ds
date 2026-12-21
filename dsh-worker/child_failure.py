"""Bind original task identifiers to the failure returned through MCP."""


def task_guidance(operation, detail):
    identity = f"task_id={operation['task_id']}，revision={operation['revision']}"
    if detail['code'] in {'storyboard_response_invalid', 'scriptwriter_response_invalid'}:
        return f"原任务 {identity}。模型返回的内容未通过校验，已保留原回执。向用户说明原因，等待用户决定是否重新生成，禁止自动重发。"
    if detail['code'] in {'storyboard_output_incomplete', 'scriptwriter_output_incomplete'}:
        return f"原任务 {identity}。模型已结束，没有完整输出。不要重发或用模型请求编号查询，告知用户具体原因并等待决定。"
    return f"原任务 {identity}。查询时仅传 action=get 和上述 task_id。{detail['guidance']}"
