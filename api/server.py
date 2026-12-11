"""Run the API transport with bounded connection admission and sampled overload logs."""
from copy import deepcopy
import logging
import os
from threading import Lock
from time import monotonic

import uvicorn
from shared.runtime_config import allocation,validate,value


class TransportOverloadLog(logging.Filter):
    def __init__(self):
        super().__init__();self.lock=Lock();self.last=monotonic()-value('API_REJECTION_LOG_SECONDS');self.count=0

    def filter(self,record):
        if not record.getMessage().startswith('Exceeded concurrency limit'):return True
        with self.lock:
            self.count+=1;now=monotonic()
            if now-self.last<value('API_REJECTION_LOG_SECONDS'):return False
            record.msg='Exceeded concurrency limit (%s transport rejections in this log window)'
            record.args=(self.count,);self.count=0;self.last=now
            return True


def main(application="api.main:app"):
    validate()
    config=deepcopy(uvicorn.config.LOGGING_CONFIG)
    config['filters']={'overload':{'()':'api.server.TransportOverloadLog'}}
    config['loggers']['uvicorn.error']['filters']=['overload']
    uvicorn.run(application,host=os.getenv('XIAOBAI_API_BIND','127.0.0.1'),port=int(os.getenv('XIAOBAI_API_PORT','3458')),
        access_log=False,log_config=config,
        workers=allocation('API_INSTANCE_COUNT','API_DEPLOYMENT_COUNT'),
        limit_concurrency=allocation('CLUSTER_HTTP_CONNECTION_LIMIT','API_INSTANCE_COUNT'),
        timeout_keep_alive=value('API_KEEPALIVE_SECONDS'),backlog=value('API_LISTEN_BACKLOG'))


if __name__=='__main__':main()
