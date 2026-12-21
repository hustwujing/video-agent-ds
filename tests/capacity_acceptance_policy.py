"""Pure declarations for the isolated HTTP capacity acceptance case."""

CAPACITY_POLICY={'schema_version':1,'log_phases':['execution'],'agent_required':False,
    'expected_errors':[
        {'code':'http_admission_rejected','phase':'admission',
         'injection_point':'http_admission_backpressure','min_count':1,'max_count':99,
         'expected_data':{'http_status':503}},
        {'code':'queue_admission_rejected','phase':'admission',
         'injection_point':'queue_admission_backpressure','min_count':2,'max_count':2048,
         'required_sample_by_event':{'admission.rejected':{'limit':3,'total':3}},
         'expected_data_by_event':{'admission.rejected':{'limit':3,'quota_full_or_busy':1},
                                   'http.server.end':{'status':503}}}]}
