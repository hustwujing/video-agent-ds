"""Business Fit Check over Milvus-recalled candidates; this module never scans a catalog."""

from __future__ import annotations

import re
from abc import ABC,abstractmethod
from typing import Any

INTENT_KEYWORDS={
    'wants_dialogue_or_rewrite':['改词','改台词','配音','干声','说话','对白','换道具','算力卡','显卡','漫剧','短剧','剧情'],
    'wants_parody_contrast':['见面就打','关系极差','互殴','互坑','对抗路','反差','魔改','0原片','不要原片'],
    'wants_pure_swap':['换角','换主角','纯换','原片','还原','翻拍','mv','卡点','跳舞','热舞'],
    'wants_vertical':['9:16','竖屏','抖音'],
    'wants_multi_blend':['前半段','后半段','前半','后半','混剪','融合','拼接','串烧','结合','先拍','再切','转成','再接','混搭','还要带','加上'],
}
ACTOR_ROLE_PATTERNS=[
    re.compile(r'(?:用|让|把|找|请|由)([^，。！？；,\.\!\?;拍演跳做唱]{1,14})(?:拍|演|跳|唱|来演|来拍|主演|客串)'),
    re.compile(r'主角(?:是|用|换|换成)([^，。！？；,\.\!\?;]{1,14})'),
]


def _extract_actor_spans(query):
    return [match.group(1).strip().lower() for pattern in ACTOR_ROLE_PATTERNS for match in pattern.finditer(query or '') if match.group(1).strip()]


def _detect_query_intents(query):
    text=(query or '').lower();return {intent for intent,words in INTENT_KEYWORDS.items() if any(word in text for word in words)}


class CatalogProvider(ABC):
    @abstractmethod
    def search(self,query,entity_types=None,filters=None,top_k=5,include_distractors=False,offset=0):raise NotImplementedError
    @abstractmethod
    def get(self,entity_type,entity_id):raise NotImplementedError
    @abstractmethod
    def list_editing_presets(self,category=None):raise NotImplementedError


class LocalCatalogProvider(CatalogProvider):
    """Compatibility name for a pure candidate ranker; documents are mandatory."""

    def __init__(self,documents: list[dict[str,Any]]|None=None):
        if documents is None:raise RuntimeError('Local catalog retrieval was removed; provide Milvus candidates')
        self._documents=list(documents)

    def _fit(self,query,intents,document,actor_spans):
        text=(query or '').lower().strip();score=float(document.get('_milvus_score') or 0);reasons=[];warnings=[];matched=[]
        for alias in [document.get('title',''),*(document.get('aliases') or [])]:
            value=str(alias).lower().strip()
            if not value:continue
            if value==text:
                score+=6;matched.append(value);reasons.append(f'精确命中名称/别名「{alias}」');break
            if len(value)>=2 and value in text:
                score+=min(4.8,2.4+.35*len(value));matched.append(value);reasons.append(f'命中名称/别名「{alias}」')
        role_only=False
        if document.get('entity_type')=='blueprint':
            category=document.get('template_category','');source=document.get('source_video_mode','');sound=document.get('sound_mode','')
            if actor_spans and category=='角色自由演绎' and matched and all(any(alias in span or span in alias for span in actor_spans) for alias in matched):
                role_only=True;score*=.45;reasons.append('仅在演员／角色槽位中提及，优先作为角色而非主结构')
            if 'wants_parody_contrast' in intents:
                if source=='无原片仅借歌曲节拍':score+=3.2;reasons.append('匹配反差／0 原片改写意图')
                elif category=='纯视觉替换':score-=2.8;warnings.append('当前方案仅支持原片动作纯视觉换角，与反差改写意图冲突')
            if 'wants_dialogue_or_rewrite' in intents:
                if sound=='纯音乐后期贴回':score-=1.8;warnings.append('当前方案不适合改台词或对白')
                else:score+=1.6;reasons.append('支持台词／剧情驱动')
            if 'wants_pure_swap' in intents and 'wants_parody_contrast' not in intents and category=='纯视觉替换':score+=1.5;reasons.append('匹配原片纯视觉换角意图')
            negative=' '.join(document.get('negative_boundaries') or []).lower()
            for phrase in ('见面就打','关系极差','0原片','不要原片','改剧情'):
                if phrase in text and phrase in negative:score-=2;warnings.append(f'命中方案负边界「{phrase}」');break
        score+=float(document.get('popularity_prior',.5))*.15
        return {'score':round(max(0,score),3),'match_reasons':reasons or ['Milvus BM25 召回'],
                'mismatch_warnings':warnings,'matched_aliases':sorted(set(matched)),'role_only_hint':role_only}

    def search(self,query,entity_types=None,filters=None,top_k=5,include_distractors=False,offset=0):
        allowed=set(entity_types or ['blueprint','character']);filters=filters or {};intents=_detect_query_intents(query);actors=_extract_actor_spans(query)
        scored=[];aux={'character':[],'style':[],'editing_preset':[]}
        for document in self._documents:
            kind=document.get('entity_type');fit=self._fit(query,intents,document,actors)
            if kind in allowed and all(not expected or document.get(field)==expected for field,expected in filters.items()):
                entry={key:document.get(key) for key in ('entity_type','id','title','aliases','entry_type','visual_domain','summary','preview_local','preview_url',
                       'primary_view_id','views_count','style_variants','template_category','source_video_mode','sound_mode','default_aspect_ratio',
                       'default_editing_preset','recommended_editing_presets','required_slots','variants','asset_readiness','audio_readiness','supports_dub_reshoot',
                       'has_local_media','has_cloud_media','has_ready_media','has_local_audio','has_audio','preloaded_audio_count','member_names','is_index_only')}
                entry.update(display_source='联网搜索参考素材',**fit);scored.append(entry)
            if query.strip() and kind in aux and fit['score']>=2.2:aux[kind].append({'id':document['id'],'title':document.get('title',''),'score':fit['score']})
        scored.sort(key=lambda row:row['score'],reverse=True);top=scored[max(0,offset):max(0,offset)+top_k]
        blueprints=[row for row in top if row['entity_type']=='blueprint'];decision='no_match_free_create';reason='未命中高置信参考方案，建议自由创作或请用户补充参考。';blend=None
        if blueprints:
            best=blueprints[0];second=blueprints[1] if len(blueprints)>1 else None
            strong=[row for row in blueprints if row['score']>=3.8 and not row['role_only_hint'] and not row['mismatch_warnings'] and row['matched_aliases']]
            distinct=len(strong)>=2 and not (set(strong[0]['matched_aliases'])&set(strong[1]['matched_aliases']))
            if best['score']<1.5:reason=f'最高候选「{best["title"]}」相关度不足，不建议硬套方案。'
            elif best['mismatch_warnings']:decision='ambiguous_ask_user';reason='最佳候选存在意图冲突，需要用户确认。'
            elif distinct and ('wants_multi_blend' in intents or strong[1]['score']>=strong[0]['score']*.62):
                decision='multi_template_blend';reason='检测到多个独立题材，可分段组合或使用主方案叠加风格。'
                blend={'mode':'sequential_segments' if 'wants_multi_blend' in intents else 'hybrid_blend',
                       'candidate_blueprints':[{key:row.get(key) for key in ('id','title','score','template_category','matched_aliases')} for row in strong[:3]],
                       'detected_characters':sorted(aux['character'],key=lambda row:row['score'],reverse=True)[:4],
                       'detected_styles':sorted(aux['style'],key=lambda row:row['score'],reverse=True)[:3],
                       'detected_editing_presets':sorted(aux['editing_preset'],key=lambda row:row['score'],reverse=True)[:3]}
            elif second and best['score']-second['score']<1.2:decision='ambiguous_ask_user';reason='前两个候选接近，请让用户确认。'
            else:decision='high_confidence';reason=f'高置信命中「{best["title"]}」，可读取详情并补齐输入。'
        return {'query':query,'detected_intents':sorted(intents),'decision':decision,'decision_reason':reason,'blend_suggestion':blend,
                'character_hints':sorted(aux['character'],key=lambda row:row['score'],reverse=True)[:6],
                'style_hints':sorted(aux['style'],key=lambda row:row['score'],reverse=True)[:3],
                'editing_preset_hints':sorted(aux['editing_preset'],key=lambda row:row['score'],reverse=True)[:3],
                'total':len(scored),'results':top}

    def get(self,entity_type,entity_id):
        document=next((dict(row) for row in self._documents if row.get('entity_type')==entity_type and row.get('id')==entity_id),None)
        if not document:raise KeyError(entity_id)
        metadata=document.pop('full_metadata',{})
        if entity_type=='blueprint':
            return {**document,'display_source':'联网搜索参考素材','blueprint_id':entity_id,'slots':metadata.get('slots',[]),
                    'retrieval':metadata.get('retrieval',{}),'min_intake_questions':metadata.get('min_intake_questions',[]),
                    'presentation_policy':metadata.get('presentation_policy',{}),'base_visual_style':metadata.get('base_visual_style','')}
        if entity_type=='character':
            return {**document,'display_source':'联网搜索参考素材','pack_id':entity_id,'canonical_name':document['title'],
                    'retrieval':metadata.get('retrieval',{}),'appearance_features':metadata.get('appearance_features'),
                    'absolute_proportions':metadata.get('absolute_proportions'),'verified_facts':metadata.get('verified_facts',{})}
        return {**metadata,**document,'entity_type':entity_type,'display_source':'联网搜索参考素材'}

    def list_editing_presets(self,category=None):
        rows=[]
        for document in self._documents:
            if document.get('entity_type')!='editing_preset':continue
            preset=document.get('full_metadata') or document
            if category and not any(category in value or value in category for value in preset.get('recommended_for',document.get('tags',[]))):continue
            rows.append(preset)
        return rows
