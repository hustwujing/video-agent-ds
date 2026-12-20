"""Keep a bounded number of complete resource responses alive, including streaming."""
from threading import Lock
from starlette.responses import JSONResponse
from shared.api_gate import Gate
from shared.errors import Failure
from shared.runtime_config import allocation,value


class ResourceLimit:
    def __init__(self,app):
        self.app=app
        self.limit=allocation('CLUSTER_RESOURCE_CONNECTION_LIMIT','API_INSTANCE_COUNT')
        self.active=0
        self.lock=Lock()

    async def __call__(self,scope,receive,send):
        if scope['type']!='http' or not scope['path'].startswith('/api/') or Gate.category(scope['method'],scope['path'])!='resource':
            return await self.app(scope,receive,send)
        with self.lock:
            accepted=self.active<self.limit
            if accepted:self.active+=1
        if not accepted:
            scope['xiaobai_rejection'] = {'category':'resource','reason':'resource_connections'}
            failure = Failure('api_resource_capacity','文件读取较多，请稍后重试','admission',
                              '本次读取尚未受理，请稍后重新打开原文件',True)
            return await JSONResponse({'detail':failure.message,'error':failure.public(),'waiting':True},status_code=503,
                headers={'Retry-After':str(value('QUEUE_RETRY_SECONDS'))})(scope,receive,send)
        try:
            await self.app(scope,receive,send)
        finally:
            with self.lock:self.active-=1
