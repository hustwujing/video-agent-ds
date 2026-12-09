"""Image reads show real user-facing phases and the matching shot, including failures."""
from contextlib import contextmanager
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from tools import Tools
from shared.errors import OperationError,Failure


@contextmanager
def transaction(): yield object()


class Store:
    def get(self,ref,path):path.write_bytes(b'image fixture')


def main():
    events=[]
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)/'workspace';root.mkdir()
        tools=Tools({'id':'conversation','lease':'lease'}, {'id':'turn'},root,store=Store())
        def recognize(path,question,progress):
            for phase in ('preparing','checking','reviewing','completed'):progress(phase)
            return '角色替换正确'
        with patch('tools.db.tx',transaction),patch('tools.turns.assert_running'), \
             patch('tools.db.event',side_effect=lambda cur,cid,kind,payload,tid:events.append(payload)), \
             patch('tools.parse',side_effect=lambda source,*args,**kw:source),patch('tools.recognize',side_effect=recognize):
            result=tools.read_attachment('vread_shot_08_123.jpg','image/jpeg',{'sha256':'x','size':13},0)
            assert result['content']=='角色替换正确'
            assert events[0]['message']=='正在打开第8镜画面'
            assert any(e['message']=='正在检查第8镜画面中的角色和细节' for e in events)
            assert events[-1]['message']=='第8镜画面检查完成' and events[-1]['stage_status']=='completed'
            assert all(not any(word in e['message'] for word in ('网关','模型','关键帧','正文')) for e in events)
            with patch('tools.recognize',side_effect=OperationError(Failure('vision_failed','unavailable','image_analysis'))):
                try:tools.read_attachment('vread_shot_08_123.jpg','image/jpeg',{'sha256':'x','size':13},0)
                except OperationError:pass
                else:raise AssertionError('Recognition error swallowed')
            assert events[-1]['stage_status']=='failed'
            tools.read_attachment('brief.pdf','application/pdf',{'sha256':'document','size':13},0)
            assert events[-1]['message']=='文档内容已读取'
            assert events[-1]['stage_status']=='completed'
    print('PASS: image progress identifies shot, shows truthful phases, completion and failure in user-facing language')


if __name__=='__main__':main()
