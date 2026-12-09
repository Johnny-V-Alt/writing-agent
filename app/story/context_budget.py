"""Compact redundant memory representations without deleting unique story facts."""
from copy import deepcopy
from ..util import json_dumps


def compact_memory(memory):
    """Return a copy and explicit transformations; canonical/source storage is untouched."""
    out=deepcopy(memory);changes=[]
    summaries=out.get('recent_summaries')
    if isinstance(summaries,list) and summaries and all(isinstance(r,dict) and isinstance(r.get('chapter_no'),int) for r in summaries):
        out['recent_summaries']=sorted(summaries,key=lambda r:r['chapter_no'])
        if out['recent_summaries']!=summaries:changes.append('近期摘要按章序排列，尾部压缩始终保留最新章节')
    def semantic(item):
        if not isinstance(item,dict):return json_dumps(item)
        return json_dumps({k:v for k,v in item.items() if k not in ('recall_reason','relevance_score')})
    represented={semantic(item) for field in ('core_facts','relevant_facts','fallback_facts') for item in out.get(field,[]) if isinstance(out.get(field),list)}
    facts=out.get('facts')
    if isinstance(facts,list):
        unique=[item for item in facts if semantic(item) not in represented]
        if len(unique)!=len(facts):
            out['facts']=unique
            out['facts_also_in']=['core_facts','relevant_facts','fallback_facts']
            changes.append('重复事实只在核心/相关/兜底事实中表示一次，唯一事实保留')
    for proof in out.get('provenance') or []:
        value=proof.get('value')
        if isinstance(value,dict) and isinstance(value.get('claim'),dict):
            claim=value['claim']
            proof['relation']=claim.get('relation')
            proof['value']=claim.get('typed_value')
            changes.append('证据索引移除重复完整Claim外壳，保留角色关系和值')
        for span in proof.get('evidence') or []:
            text=span.get('text')
            if isinstance(text,str) and len(text)>120:
                span['text_preview']=text[:120];span['source_text_chars']=len(text)
                span['preview_only']=True;del span['text']
                changes.append('来源长引文仅预览；完整字符跨度/版本/正文哈希及本地索引保留')
    changes=list(dict.fromkeys(changes))
    if changes:out['context_compaction']=list(dict.fromkeys((out.get('context_compaction') or [])+changes))
    return out,changes
