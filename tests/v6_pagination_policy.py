"""Exact observed HTTP failures for the owned pagination contract."""
EXPECTED_ERRORS = {'all_cursor_sql_collections':[
    {'code':'pagination_rejected','phase':'pagination','injection_point':reason,
     'min_count':1,'max_count':1,'expected_data':{'status':status}}
    for reason,status in (
        ('page_size_over_limit',422),('invalid_conversation_cursor',422),
        ('invalid_workspace_cursor',422),('absent_conversation_files',404),
        ('absent_conversation_runs',404))
]}
