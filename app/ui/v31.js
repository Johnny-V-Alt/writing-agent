(function () {
  "use strict";
  var preview = null;
  function el(id) { return document.getElementById(id); }
  function request(method, path, body) {
    return fetch('/api/v31/' + path, {method: method,
      headers: body ? {'Content-Type': 'application/json'} : {},
      body: body ? JSON.stringify(body) : undefined}).then(function (res) {
      return res.json().then(function (data) {
        if (!res.ok) throw new Error((data.error || {}).user_message || '请求失败');
        return data;
      });
    });
  }
  function failure(err) { el('v31State').textContent = err.message || String(err); }
  function status() {
    return request('GET', 'status').then(function (data) {
      var state = data.state || {};
      el('v31KeyStatus').textContent = data.key_ready ? '✓ Key 已安全保存，输入框留空即可' : '尚未保存凭据';
      el('v31KeyStatus').className = data.key_ready ? 'small pill ok' : 'small muted';
      el('v31Key').placeholder = data.key_ready ? '已安全保存；只有更换 Key 时才填写' : '在本机填写 DeepSeek API Key';
      if (data.provider_adapter) document.getElementById('mockBadge').classList.toggle('hidden', data.provider_adapter !== 'mock');
      if (data.privacy_mode) document.getElementById('privacyBadge').textContent = data.privacy_mode;
      el('v31State').textContent = (data.key_ready ? '本机凭据已就绪。' : '等待你在本机输入 Key。') + '\n' +
        (data.code_ready ? '' : '工程修复与验证进行中；现在可保存 Key，暂不发起模型请求。\n') +
        (data.phase_label || '') + ' · 核查资格：' + (data.qualification || {}).status +
        (state.calls ? '\n当前阶段已记录请求：' + state.calls : '') +
        (state.error ? '\n' + (state.error.user_message || state.error.code) : '') +
        (state.next_action ? '\n' + state.next_action : '');
      el('v31Run').disabled = !data.key_ready || !data.code_ready || data.running;
    }).catch(failure);
  }
  el('v31Save').onclick = function () {
    var key = el('v31Key').value;
    request('POST', 'setup', {enable_deepseek: true, model: el('v31Model').value, api_key: key})
      .then(function () { el('v31Key').value = ''; return status(); }).catch(failure);
    key = '';
  };
  el('v31Preview').onclick = function () {
    request('POST', 'preview', {}).then(function (data) {
      preview = data;
      el('v31PreviewText').textContent = '接收方：' + data.endpoint + ' / ' + data.model + '\n' +
        '样文：' + (data.sources || []).map(function (s) { return s.file_name + '（' + s.chars + '字）'; }).join('、') + '\n' +
        '合成资格题：最多128次、累计150万字符；无作者原文。\n' +
        '若勾选文风校准：最多60次、累计50万字符；若勾选两章：最多100次、累计150万字符。\n' +
        '每次最多3万字符，授权24小时有效。' + data.note;
    }).catch(failure);
  };
  el('v31Run').onclick = function () {
    if ((el('v31Author').checked || el('v31Chapters').checked) && !preview) {
      failure(new Error('请先查看具体外发范围，再选择范围。')); return;
    }
    el('v31Run').disabled = true;
    request('POST', 'start', {author_samples: el('v31Author').checked, two_chapters: el('v31Chapters').checked,
      preview_hash: preview && preview.preview_hash}).then(status).catch(failure);
  };
  el('v31Stop').onclick = function () { request('POST', 'stop', {}).then(status).catch(failure); };
  status();
  setInterval(status, 4000);
}());
