"""Bounded source facts shared by host handoff and the pure query protocol."""
import json
from .runtime_config import value


FACT_FIELDS = ('research_ref_id', 'title', 'duration_sec', 'original_duration_sec', 'analyzed_window',
               'segment_summaries', 'visual_style_summary', 'audio_profile', 'motion_dependency',
               'narrative_arc', 'staging_layout', 'scene_env', 'scene_leak_guards',
               'detected_cast_slots', 'asr_full_transcript', 'asr_transcript', 'asr_segments', 'shots')
PRIVATE_KEYS = frozenset(('object_ref', 'input_ref', 'response_ref', 'result_ref', 'source', 'uri'))
def facts_only(data, depth=0):
    if depth > 16:raise ValueError('视频解析事实嵌套过深')
    if isinstance(data, dict):
        return {key:facts_only(item, depth+1) for key, item in data.items()
                if isinstance(key, str) and key not in PRIVATE_KEYS
                and not key.endswith(('_path', '_url', '_ref'))}
    if isinstance(data, list):return [facts_only(item, depth+1) for item in data]
    return data


def project(artifact):
    raw = json.dumps(artifact,ensure_ascii=False,allow_nan=False).encode()
    if len(raw)>value('VIDEO_ANALYSIS_ARTIFACT_BYTES'):raise ValueError('解析正文超过交接上限')
    result = facts_only({key:artifact[key] for key in FACT_FIELDS if key in artifact})
    if isinstance(artifact.get('observed_shots'),list):result['shots']=facts_only(artifact['observed_shots'])
    return result


def bound(artifact,snapshot):
    from .video_analysis import failure
    from .agent_policy import identifier
    revision = artifact.get('analysis_revision') if isinstance(artifact,dict) else None
    if (not isinstance(artifact,dict) or artifact.get('analysis_task_id') != snapshot['task_id']
            or type(revision) is not int or not 1<=revision<=snapshot['revision']):
        raise failure('video_analysis_handoff_mismatch','解析正文与冻结任务或修订不符')
    identifier(artifact.get('analysis_job_id'))
    if snapshot['action']=='query':
        if revision>=snapshot['revision']:raise failure('video_analysis_handoff_mismatch','追问引用的原解析版本无效')
    elif revision!=snapshot['revision'] or artifact['analysis_job_id']!=snapshot['job_id']:
        raise failure('video_analysis_handoff_mismatch','解析正文与原媒体任务不符')
    return project(artifact)
