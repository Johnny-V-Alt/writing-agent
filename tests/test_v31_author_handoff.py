"""Author handoff: synthetic API calls and JS DOM behavior, never user approval.

The Node harness executes the actual private UI functions with an in-memory DOM
and a fake fetch transport. It does not open the user's app or touch its database.
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from app.api import Api


class AuthorHandoffApiTests(unittest.TestCase):
    def route(self, kind, trial="trial-current", supplied_source="forged"):
        api = Api.__new__(Api)
        api.style = SimpleNamespace(confirm_candidate=Mock(return_value={"snapshot": {}}))
        response = api.handle("POST", "/api/books/book-test/style/confirm-candidate", {}, {
            "candidate_hash": "candidate-current", "operation_id": "op-test", "confirmation_kind": kind,
            "profile_version": 4, "trial_id": trial, "confirmation_source": supplied_source}, [])
        return response, api.style.confirm_candidate.call_args

    def test_author_request_forwards_trial_and_server_owned_action_source(self):
        response, call = self.route("author", supplied_source="internal")
        self.assertEqual(response[0], 200)
        self.assertEqual(call.args, ("candidate-current", "op-test", "author"))
        self.assertEqual(call.kwargs, {"book_id": "book-test", "profile_version": 4,
            "trial_id": "trial-current", "confirmation_source": "local_user_action"})

    def test_dev_request_cannot_claim_local_author_action(self):
        _, call = self.route("development_test", None, "local_user_action")
        self.assertEqual(call.kwargs["confirmation_source"], "internal")
        self.assertIsNone(call.kwargs["trial_id"])

    def test_missing_trial_is_not_filled_with_another_trial_by_api(self):
        _, call = self.route("author", None)
        self.assertIsNone(call.kwargs["trial_id"])


NODE = shutil.which("node")
APP_JS = Path(__file__).resolve().parents[1] / "app/ui/app.js"
HARNESS = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const nodes = {};
function node(id) {
  if (!nodes[id]) {
    const classes = new Set();
    nodes[id] = {id, dataset:{}, textContent:'', innerHTML:'', disabled:false, value:'',
      classList:{add(x){classes.add(x)}, remove(x){classes.delete(x)},
                 contains(x){return classes.has(x)}, toggle(x,on){on ? classes.add(x) : classes.delete(x)}},
      querySelectorAll(){return []}};
  }
  return nodes[id];
}
global.document = {getElementById:node, querySelectorAll(){return []}};
global.window = {confirm(){global.confirmCalls++;return true}};
global.confirmCalls = 0;
global.setTimeout = function(){return 0};
global.calls = [];
global.nextStyle = null;
global.fetch = function(path, options) {
  const method = options.method;
  const sent = options.body ? JSON.parse(options.body) : null;
  calls.push({path,method,sent});
  let result = path.endsWith('/style') ? nextStyle : {};
  return Promise.resolve({ok:true,json:()=>Promise.resolve(result)});
};
let source = fs.readFileSync(APP_PATH,'utf8');
const marker = source.lastIndexOf('\n  bind();');
assert(marker > 0, 'actual UI startup boundary must exist');
source = source.slice(0,marker) + `
  globalThis.handoff = {S:S,renderStyle:renderStyle,trialStyle:trialStyle,confirmStyle:confirmStyle,
    disableRefresh:function(){refreshCurrent=function(){};}};
})();`;
vm.runInThisContext(source);
const ui = global.handoff;
ui.S.bookId = 'book-current';
ui.S.overview = {style:{}};
ui.disableRefresh();
function style(version=4, trialVersion=4, kind='author') {
  return {sources:[],index:{},revocation_epoch:0,
    candidate_profile:{version,content_hash:'candidate-current',core_rules:[]},
    learning_run:{allowed_confirmation_kinds:[kind],gate:{passed:true}},
    latest_trial:{trial_id:'trial-current',profile_version:trialVersion,
                  text:'The exact saved evaluated draft.',summary:['Saved rules summary']}};
}
async function flush(){await new Promise(resolve=>setImmediate(resolve));}
"""


@unittest.skipUnless(NODE, "Node is required only for executable UI behavior tests")
class AuthorHandoffUiTests(unittest.TestCase):
    def run_js(self, checks):
        code = "const APP_PATH=" + json.dumps(str(APP_JS)) + ";\n" + HARNESS + "\n(async()=>{\n" + checks + "\n})().catch(e=>{console.error(e);process.exitCode=1});"
        result = subprocess.run([NODE, "-"], input=code, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_evaluated_trial_displays_without_generation(self):
        self.run_js("""
ui.renderStyle(style());
assert.equal(node('trialBody').textContent,'The exact saved evaluated draft.');
assert(node('trialSummary').textContent.includes('Saved rules summary'));
assert.equal(node('confirmStyleBtn').disabled,false);
assert.equal(node('confirmStyleBtn').dataset.trialId,'trial-current');
assert.equal(calls.length,0);
""")

    def test_other_candidate_trial_is_cleared_and_cannot_authorize(self):
        self.run_js("""
ui.renderStyle(style());
ui.renderStyle(style(5,4));
assert.equal(node('confirmStyleBtn').disabled,true);
assert.equal(node('trialBody').textContent,'');
assert.equal(node('confirmStyleBtn').dataset.trialId,'');
ui.confirmStyle();
assert.equal(calls.length,0);
assert.equal(confirmCalls,0);
""")

    def test_no_trial_blocks_author_confirmation(self):
        self.run_js("""
const missing=style();delete missing.latest_trial;
ui.renderStyle(missing);
assert.equal(node('confirmStyleBtn').disabled,true);
ui.confirmStyle();
assert.equal(calls.length,0);
""")

    def test_author_click_sends_exact_current_trial_binding(self):
        self.run_js("""
ui.renderStyle(style());
ui.confirmStyle();await flush();
assert.equal(calls.length,1);
assert(calls[0].path.endsWith('/style/confirm-candidate'));
assert.equal(calls[0].sent.trial_id,'trial-current');
assert.equal(calls[0].sent.profile_version,4);
assert.equal(calls[0].sent.candidate_hash,'candidate-current');
assert.equal(calls[0].sent.confirmation_kind,'author');
assert.equal(confirmCalls,1);
""")

    def test_changing_book_invalidates_cached_trial_binding(self):
        self.run_js("""
ui.renderStyle(style());ui.S.bookId='another-book';
ui.confirmStyle();await flush();
assert.equal(calls.length,0);
assert.equal(confirmCalls,0);
""")

    def test_manual_trial_refreshes_latest_trial_before_confirmation(self):
        self.run_js("""
const missing=style();delete missing.latest_trial;ui.renderStyle(missing);
nextStyle=style();nextStyle.latest_trial.trial_id='new-manual-trial';
ui.trialStyle();await flush();
assert.equal(calls.length,2);
assert.equal(calls[0].method,'POST');assert(calls[0].path.endsWith('/style/trial'));
assert.equal(calls[0].sent.profile_version,4);
assert.equal(calls[1].method,'GET');assert(calls[1].path.endsWith('/style'));
assert.equal(node('confirmStyleBtn').dataset.trialId,'new-manual-trial');
assert.equal(ui.S.overview.style.latest_trial.trial_id,'new-manual-trial');
assert.equal(node('confirmStyleBtn').disabled,false);
""")


if __name__ == "__main__":
    unittest.main()
