"""Disposable Milvus Chinese BM25, incremental write and alias-switch smoke test."""

import os
import uuid

os.environ.setdefault('XIAOBAI_MILVUS_ALIAS','xiaobai_material_test_'+uuid.uuid4().hex[:10])

from shared import material_search


def document(collection_version,item_version,title):
    return {'doc_key':'character:milvus_test','item_id':1,'item_version':item_version,'release_revision':collection_version,
            'entity_type':'character','entity_id':'milvus_test','title':title,'search_text':title+' 豆包 中文检索',
            'kind':'character','readiness':'ready','has_audio':False,'template_category':'','source_video_mode':'','sound_mode':'',
            'popularity':.5,'doc_hash':str(item_version)*64,'payload':{'entity_type':'character','id':'milvus_test','title':title}}


def main():
    suffix=uuid.uuid4().hex[:10];first='xiaobai_material_test_a_'+suffix;second='xiaobai_material_test_b_'+suffix;client=material_search.client()
    try:
        for name,version,title in ((first,1,'豆包版本 X'),(second,2,'豆包版本 Y')):
            material_search.create_collection(name);material_search.insert(name,[document(version,version,title)]);material_search.flush(name)
        material_search.switch_alias(first)
        result=client.search(material_search.alias_name(),data=['豆包'],anns_field='sparse',limit=1,output_fields=['item_version'],search_params={'metric_type':'BM25'},consistency_level='Strong')
        assert result[0][0]['entity']['item_version']==1
        material_search.switch_alias(second);assert client.get(material_search.alias_name(),['character:milvus_test'],output_fields=['item_version'])[0]['item_version']==2
        material_search.delete_item(second,1);material_search.flush(second)
        assert not client.get(second,['character:milvus_test'],output_fields=['doc_key'],consistency_level='Strong')
        assert material_search.collection_checksum(second)==(0,'0000000000000000')
        print('PASS: Chinese BM25, X/Y alias switch and incremental delete')
    finally:
        try:client.drop_alias(alias=material_search.alias_name())
        except Exception:pass
        for name in (first,second):
            if material_search.has_collection(name):material_search.drop_collection(name)


if __name__=='__main__':main()
