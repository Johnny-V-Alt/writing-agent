"""Four synthetic controls before a new, bounded qualification attempt."""
from __future__ import annotations
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.acceptance import AcceptanceService
from app.config import AppContext
from app.providers.base import GenerateRequest
from app.providers.qualification import _run_case
from app.providers.registry import DATA, dependency_fingerprint
from app.providers.request_resolver import resolve_stage_request
from app.providers.runtime import provider_for_stage


def main():
    ctx = AppContext(str(Path(__file__).resolve().parents[1] / 'data'))
    service = AcceptanceService(ctx)
    grant = service._grant('synthetic', False, ['v31-synthetic-qualification'], [],
                           ['memory_verify', 'plot_verify', 'impact_verify'], 128, 1500000)
    ctx.db.audit('qualification_retry_reason_v31', {
        'reason': 'Align qualification with production impact discovery: allow extra discovered events while requiring every candidate exactly once; preserve prior two-run evidence.',
        'new_grant_id': grant, 'call_cap': 128, 'preflight_calls': 4,
        'qualification_calls_max': 124, 'fingerprint': dependency_fingerprint(ctx.db)})
    service._state(phase='qualification', status='running', stop_requested=False, error=None)
    fields = json.loads((DATA / 'claim-roundtrip.json').read_text(encoding='utf-8'))
    selected = [{**r, 'case_id': r['id'], 'kind': 'memory', 'entities': fields['entities'],
                 'allowed_statuses': [r['expected_semantic']]}
                for r in fields['tests'] if r['id'] == 'R06']
    core = json.loads((DATA / 'semantic-44.json').read_text(encoding='utf-8'))['cases']
    selected += [r for r in core if r['case_id'] in ('S11', 'S12', 'S32')]
    def call(stage, payload):
        provider = provider_for_stage(ctx.db, stage)
        resolved = resolve_stage_request(stage, payload, provider.config, response_mode='json', temperature=0.1)
        result = provider.generate(GenerateRequest(stage=stage, messages=resolved.messages, payload=payload,
            response_mode='json', max_output_tokens=resolved.max_output_tokens, temperature=resolved.temperature,
            book_id='v31-synthetic-qualification', request_id='v31-host-scope-preflight'))
        if not result.schema_valid:
            raise ValueError('Preflight response is not valid JSON')
        return result.parsed
    rows = [_run_case(call, case) for case in selected]
    result = {'purpose': 'input-scope preflight only; not model qualification', 'author_material_used': False,
              'fingerprint': dependency_fingerprint(ctx.db), 'per_case': rows,
              'passed': len(rows) == 4 and all(r['allowed_match'] for r in rows)}
    dest = Path(__file__).resolve().parents[1] / 'reports/v31/host-scope-preflight.json'
    dest.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'passed': result['passed'], 'cases': [
        {k: r[k] for k in ('case_id', 'actual', 'allowed_match', 'reason')} for r in rows]}, ensure_ascii=False))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
