"""Produce a self-contained public-story demo from actual run evidence; never call a model."""
from __future__ import annotations
import argparse, collections, difflib, html, json, pathlib, sqlite3,hashlib


def local_revision_pairs(rows):
    """Only compare versions linked to the same recorded scene; never guess by order."""
    previous={};pairs=[]
    for row in rows:
        payload=row['payload'];sid=(payload.get('_context') or {}).get('scene_id')
        body=payload.get('body') or payload.get('text') or ''
        if not sid or not body:continue
        if row['stage'] in ('revise','revise_scene') and sid in previous:
            old=previous[sid]
            pairs.append({'scene_id':sid,'before':old['body'],'after':body,
                          'before_id':old['id'],'after_id':row['candidate_id']})
        previous[sid]={'body':body,'id':row['candidate_id']}
    return pairs


def summarize(path):
    path=pathlib.Path(path).resolve(); report=json.loads(path.read_text(encoding='utf-8'))
    summary={'run':path.name,'status':report['status'],'git_head':report['git_head'],
             'source_dirty':report['source_dirty'],'dataset_hash':report['dataset_hash'],
             'qualification':{k:report.get('qualification',{}).get(k) for k in ('status','fingerprint','api_live_calls','inputs_unchanged')},
             'repeats':report['repeats'],'seed':report['seed'],'arms':{},'human_evaluation':'NOT_RUN',
             'warning':'生成完成不等于连续性通过。字面探针无命中不能证明没有语义冲突。'}
    for arm in ('A','B','C','holdout'):
        rows=[r for r in report['chapters'] if r['arm']==arm]
        delivered=[r for r in rows if r.get('state')=='DELIVERED']
        checks=[r['model_reports'][-1] for r in delivered if r.get('model_reports')]
        summary['arms'][arm]={'attempted':len(rows),'delivered':len(delivered),
            'calls':sum((r.get('calls') or {}).get('used',0) for r in rows),
            'revisions':sum(r.get('revisions') or 0 for r in rows),
            'elapsed_seconds':(round(sum(r['elapsed_seconds'] for r in rows),3)
                               if rows and all(isinstance(r.get('elapsed_seconds'),(int,float)) for r in rows) else None),
            'deterministic':{'evaluated_chapters':len(delivered),
                'status':'EVALUATED' if delivered else 'NOT_RUN',
                'heading_conflicts':sum(len(r['deterministic']['title_findings']) for r in delivered) if delivered else None,
                'literal_conflicts':sum(len(r['deterministic']['literal_conflicts']) for r in delivered) if delivered else None,
                'literal_constraints':dict(collections.Counter(c['status'] for r in delivered for c in r['deterministic']['literal_constraints']))},
            'model_assisted':{'final_reports':len(checks),'continuity_dimensions':dict(collections.Counter(
                r.get('dimensions',{}).get('continuity','unknown') for r in checks)),
                'relationship_timeline_ownership_counts':'NOT_SEPARATELY_EVALUATED'},
            'human':'NOT_RUN','failures':[r.get('error') for r in rows if r.get('error')]}
    return report,summary


def overview_html(report,summary,review=None):
    e=html.escape;rows=[];review=review or {}
    scope=report.get('experiment_scope');scope=scope if isinstance(scope,dict) else {}
    arms=scope.get('arms');limit=scope.get('chapter_limit')
    labels={'A':'A · 无跨章叙事记忆','B':'B · 摘要记忆','C':'C · 结构化记忆','holdout':'独立留出剧情'}
    def metric(value):return '未记录' if value is None else e(str(value))
    for arm,item in summary['arms'].items():
        target=min(2 if arm=='holdout' else 5,limit or 5) if arms and arm in arms else None
        generated=str(item['delivered'])+('/'+str(target) if target else '')
        elapsed=item['elapsed_seconds'];elapsed='未测量' if elapsed is None else f'{elapsed:.1f} 秒'
        failures=[f.get('code','未知错误') for f in item['failures'] if isinstance(f,dict)]
        state='；'.join(dict.fromkeys(failures)) if failures else ('已提交' if item['delivered'] else '未运行')
        if target and item['delivered']<target and not failures and item['attempted']:state='尚未完成'
        rows.append('<tr><th scope="row">'+e(labels[arm])+'</th><td>'+generated+'</td><td>'+str(item['attempted'])+
            '</td><td>'+str(item['calls'])+'</td><td>'+str(item['revisions'])+'</td><td>'+elapsed+'</td><td>'+e(state)+'</td></tr>')
    total=sum(a['delivered'] for a in summary['arms'].values())
    status=report['status'];models=report.get('models') or {};qualification=summary.get('qualification') or {}
    result=['<h1>小说 Agent · 运行证据</h1>',
        '<p class="outcome">'+e(status)+' · '+str(total)+' 章正式提交</p>',
        '<p>Memory、阶段上下文与持久化工作流的实际记录。正文、失败候选和事后评审分别展示。</p>',
        '<p class="meta">写作：'+e(str(models.get('draft','未记录')))+' · 核查：'+e(str(models.get('memory_verify','未记录')))+
        ' · 人工评价：未执行</p>',
        '<h2>生成与停止情况</h2><p>“已提交”计数不代表连续性通过。每章自动停止，由实验脚本逐次提供下一条冻结指引。</p>',
        '<div class="table-scroll" role="region" aria-label="各组生成情况，可横向滚动" tabindex="0"><table><caption>同一运行内的分组记录；不同数据版本不合并统计</caption><thead><tr><th>实验组</th><th>已提交 / 目标</th><th>已尝试章节</th><th>任务调用计数</th><th>修订轮数</th><th>章节累计耗时</th><th>状态或失败原因</th></tr></thead><tbody>'+''.join(rows)+'</tbody></table></div>',
        '<p class="meta">生成运行时资格：'+e(str(qualification.get('status') or '未记录'))+
        '；资格调用 '+metric(qualification.get('api_live_calls'))+' 次，单独统计。章节任务计数包含失败尝试，实际请求与用量在阶段记录中。空值不按 0 计算。</p>',
        '<h2>独立事后连续性评审</h2><p>模型辅助结果；与生成阶段审校分开，仍有同模型偏差。按类别统计有冲突的章节数，unknown 单列。</p>']
    if review:
        result.append('<p class="meta">评审状态：'+e(str(review.get('status')))+' · 人工评价：未执行</p>')
        columns=[]
        for arm in ('A','B','C','holdout'):
            cells=[]
            for category in ('relationship','timeline','ownership'):
                value=review.get('model_assisted_counts',{}).get(arm,{}).get(category,{})
                text=('冲突 '+str(value.get('conflicted_chapters'))+' / 未知 '+str(value.get('unknown_chapters'))+
                      '（已评 '+str(value.get('evaluated_chapters'))+' 章）') if value.get('status')=='EVALUATED' else '未评审'
                cells.append('<td>'+e(text)+'</td>')
            columns.append('<tr><th scope="row">'+e(labels[arm])+'</th>'+''.join(cells)+'</tr>')
        result.append('<div class="table-scroll" role="region" aria-label="连续性评审分类统计，可横向滚动" tabindex="0"><table><thead><tr><th>实验组</th><th>人物关系</th><th>时间线</th><th>物品状态</th></tr></thead><tbody>'+''.join(columns)+'</tbody></table></div>')
    else:result.append('<p class="notice">未执行或尚未载入匹配的事后评审；没有可报告的冲突数量。</p>')
    result.append('<details><summary>查看原始统计、字面探针与版本指纹</summary><pre>'+e(json.dumps(summary,ensure_ascii=False,indent=2))+'</pre></details>')
    return ''.join(result)


def render(path):
    report,summary=summarize(path);root=pathlib.Path(__file__).resolve().parents[1]
    directory=pathlib.Path(report['data_root']).resolve()
    # This tool exports public fixture prose, never an arbitrary user database.
    if directory.parent!=root/'_devtest' or not directory.name.startswith('portfolio-'):
        raise ValueError('Only this runner\'s isolated public-story data can be rendered')
    db=sqlite3.connect((directory/'novel-agent.db').as_uri()+'?mode=ro',uri=True);db.row_factory=sqlite3.Row
    e=html.escape
    review=None;review_path=pathlib.Path(path).with_suffix('.contradictions.json')
    if review_path.exists():
        candidate=json.loads(review_path.read_text(encoding='utf-8'))
        if candidate.get('generation_run')==pathlib.Path(path).name and candidate.get('dataset_hash')==report['dataset_hash']:review=candidate
    summary['renderer_sha256']=hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()
    sections=[overview_html(report,summary,review),'<h2>章节与阶段证据</h2><p>展开一章查看实际使用的上下文、检查、候选版本及正式正文。候选不会自动变成正史。</p>']
    for job in db.execute('SELECT * FROM jobs ORDER BY rowid'):
        cp=json.loads(job['checkpoint_json']);error=json.loads(job['error_json'] or '{}')
        sections.append('<details class="chapter"><summary>'+e(job['book_id'])+' / 第'+str(job['chapter_no'])+'章 · '+e(job['state'])+'</summary>')
        sections.append('<p>已用调用 '+str(job['generation_calls_used'])+' / '+str(job['generation_calls_limit'])+'；修订 '+str(job['revision_rounds_used'])+' 轮。</p>')
        sections.append('<p>实际失败原因：'+e((str(error.get('code'))+' / '+str(error.get('stage'))+' · '+str(error.get('user_message'))) if error else '无已记录错误')+'</p>')
        if error:sections.append('<details><summary>完整失败诊断</summary><pre>'+e(json.dumps(error,ensure_ascii=False,indent=2))+'</pre></details>')
        sections.append('<details><summary>冻结指引与阶段上下文</summary><pre>'+e(cp.get('user_text',''))+'\n')
        for audit in db.execute("SELECT payload_json FROM audit_events WHERE event_type='context_manifest' AND book_id=?",(job['book_id'],)):
            manifest=json.loads(audit[0])
            if manifest.get('job_id')==job['job_id']:sections.append(e(json.dumps(manifest,ensure_ascii=False,indent=2)))
        sections.append('</pre></details>')
        for check in db.execute('SELECT payload_json FROM check_reports WHERE job_id=? ORDER BY rowid',(job['job_id'],)):
            sections.append('<details><summary>程序检查与模型报告（独立来源）</summary><pre>'+e(json.dumps(json.loads(check[0]),ensure_ascii=False,indent=2))+'</pre></details>')
        candidates=[{'candidate_id':r[0],'stage':r[1],'payload':json.loads(r[2])} for r in db.execute('SELECT candidate_id,stage,payload_json FROM candidate_revisions WHERE job_id=? ORDER BY candidate_id',(job['job_id'],))]
        sections.append('<p>已保留候选版本：'+str(len(candidates))+'；候选不属于已提交正史。</p>')
        pairs=local_revision_pairs(candidates)
        for pair in pairs[-3:]:
            sections.append('<details><summary>同一场景局部修订：'+e(str(pair['scene_id']))+
                ' · 候选'+str(pair['before_id'])+' → '+str(pair['after_id'])+
                '（是否接受以最终报告为准）</summary>'+difflib.HtmlDiff().make_table(
                    pair['before'].splitlines(),pair['after'].splitlines(),context=True,numlines=2)+'</details>')
        if not pairs:sections.append('<p>局部差异展示：无可配对的场景版本记录；不拿不同场景相比较。</p>')
        for row in candidates:
            payload=row['payload'];body=payload.get('body') or payload.get('text') or ''
            sections.append('<details><summary>原始候选 '+str(row['candidate_id'])+' · '+e(row['stage'])+
                '</summary><article>'+e(body)+'</article></details>')
        chapter=db.execute('SELECT * FROM chapters WHERE book_id=? AND chapter_no=?',(job['book_id'],job['chapter_no'])).fetchone()
        if chapter:sections.append('<h3>'+e(chapter['title'])+'</h3><article>'+e(chapter['body'])+'</article>')
        sections.append('</details>')
    count=db.execute('SELECT COUNT(*) FROM memory_evidence').fetchone()[0]
    sections.append('<h2>版本绑定的记忆证据</h2><details><summary>查看 '+str(count)+' 条已存证据（含有效性状态）</summary>')
    for row in db.execute('SELECT book_id,chapter_id,chapter_revision,kind,subject,predicate,epistemic,evidence_json,status FROM memory_evidence ORDER BY rowid'):
        sections.append('<pre>'+e(json.dumps(dict(row),ensure_ascii=False,indent=2))+'</pre>')
    sections.append('</details><footer>仅含公开合成故事；没有作者文风还原或人工评分结论。<br>运行文件：'+e(pathlib.Path(path).name)+' · 源数据指纹：'+e(report['dataset_hash'][:16])+'</footer>')
    db.close();out=pathlib.Path(path).with_suffix('.html')
    css='''html{color-scheme:light}body{margin:0;background:#f5f3ed;color:#222;font:16px/1.7 system-ui}main{max-width:1100px;margin:32px auto;padding:0 24px 48px}h1{font-size:30px;line-height:1.35;margin:0 0 12px}h2{font-size:22px;line-height:1.4;margin:32px 0 12px}h3{font-size:20px}p{margin:8px 0 16px}.outcome{font-weight:700}.meta,caption,footer{font-size:14px;color:#59564f}.notice{background:#fff8e6;border:1px solid #c1aa74;padding:12px 16px}pre,article{white-space:pre-wrap;overflow-wrap:anywhere;background:#fff;padding:20px;border:1px solid #d6d2c8;border-radius:8px}pre{font-size:13px;line-height:1.65}article{font-size:17px;line-height:1.9;max-width:72ch;margin:16px auto}details{margin:16px 0}summary{cursor:pointer;padding:12px 0;min-height:24px;font-weight:600}summary:hover{color:#234f68}.chapter{border-bottom:1px solid #c9c4b8;padding:0 0 8px}.chapter>summary{font-size:17px}.table-scroll{overflow:auto;margin:16px 0}table{width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}caption{text-align:left;padding:0 0 8px}th,td{text-align:left;vertical-align:top;padding:12px 16px;border-bottom:1px solid #d1cdc3}th{font-weight:600}thead th{background:#e9e5db;white-space:nowrap}tbody th{min-width:11em}td{min-width:4em;overflow-wrap:anywhere}td:last-child{min-width:10em}.diff{font-family:monospace;font-size:12px;width:auto}.diff td{min-width:0;white-space:pre-wrap;overflow-wrap:anywhere}.diff_add{background:#d9f8df}.diff_sub{background:#ffdddd}.diff_chg{background:#fff2bd}footer{border-top:1px solid #c9c4b8;margin-top:32px;padding-top:16px;overflow-wrap:anywhere}::selection{background:#c4dce8;color:#142b38}:focus-visible{outline:3px solid #234f68;outline-offset:4px}a{color:#234f68;text-underline-offset:3px}*{scrollbar-color:#8b877c #efede6}@media(max-width:640px){main{margin:24px auto;padding:0 16px 32px}h1{font-size:26px}h2{font-size:21px}th,td{padding:12px}article,pre{padding:16px}.chapter>summary{overflow-wrap:anywhere}}'''
    out.write_text('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>小说 Agent 运行证据</title><style>'+css+'</style></head><body><main>'+''.join(sections)+'</main></body></html>',encoding='utf-8')
    out.with_suffix('.summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'html':str(out),'status':summary['status']},ensure_ascii=False))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('report');render(parser.parse_args().report)
