/* 本地长篇网文写作 Agent：原生界面，无构建、无 CDN。 */
(function () {
  "use strict";

  var S = { bookId: null, book: null, overview: null, jobId: null, timer: null, settings: null, tab: "write", styleTrial: null };
  var ACTIVE = ["RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED", "CHECKED",
    "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED"];
  var STEPS = ["RECEIVED", "BRIEFED", "CONTEXT_READY", "PLANNED", "DRAFTED", "CHECKED",
    "REVISING", "FINAL_VALIDATED", "MEMORY_PREPARED", "COMMITTED", "DELIVERED"];
  var LABELS = {
    RECEIVED: "接收指引", BRIEFED: "整理约束", CONTEXT_READY: "检索记忆", PLANNED: "安排场景",
    DRAFTED: "写作", CHECKED: "检查", REVISING: "修订", FINAL_VALIDATED: "复核",
    MEMORY_PREPARED: "准备记忆", COMMITTED: "提交", DELIVERED: "已交付",
    NEEDS_CLARIFICATION: "待你回答", PAUSED_RESOURCE: "资源暂停", NEEDS_RECOVERY: "待处理",
    CANCELLED: "已取消"
  };

  function $(id) { return document.getElementById(id); }
  function esc(text) {
    return String(text == null ? "" : text).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }
  function toast(msg, bad) {
    var box = $("toast");
    box.textContent = msg;
    box.className = "toast show" + (bad ? " bad" : "");
    setTimeout(function () { box.className = "toast"; }, 3800);
  }
  function api(method, path, body) {
    return fetch(path, {
      method: method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) {
          var err = data && data.error ? data.error : {};
          throw new Error(err.user_message || err.code || ("请求失败 " + res.status));
        }
        return data;
      });
    });
  }
  function upload(path, form) {
    return fetch(path, { method: "POST", body: form }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) {
          var err = data && data.error ? data.error : {};
          throw new Error(err.user_message || err.code || ("上传失败 " + res.status));
        }
        return data;
      });
    });
  }
  function fail(err) { toast(err && err.message ? err.message : String(err), true); }

  /* ---------- 初始与作品 ---------- */
  function bootstrap() {
    return api("GET", "/api/bootstrap").then(function (data) {
      S.settings = data.config;
      fillSettings(data.config.config);
      $("mockBadge").classList.toggle("hidden", !data.mock);
      renderBooks(data.books);
      $("emptyState").classList.toggle("hidden", data.books.length > 0);
      if (data.books.length && !S.bookId) selectBook(data.books[0].book_id);
    }).catch(fail);
  }

  function renderBooks(books) {
    var box = $("bookList");
    if (!books.length) { box.innerHTML = '<div class="small muted">还没有作品</div>'; return; }
    box.innerHTML = books.map(function (b) {
      return '<div class="book-item' + (b.book_id === S.bookId ? " active" : "") +
        '" data-id="' + esc(b.book_id) + '"><div class="t">' + esc(b.title_working) +
        '</div><div class="m">' + esc((b.genre || []).join("/")) + " · " + b.chapter_count + " 章</div></div>";
    }).join("");
    Array.prototype.forEach.call(box.querySelectorAll(".book-item"), function (node) {
      node.onclick = function () { selectBook(node.getAttribute("data-id")); };
    });
  }

  function selectBook(id) {
    S.bookId = id;
    S.jobId = null;
    stopPoll();
    return api("GET", "/api/books/" + encodeURIComponent(id)).then(function (data) {
      S.overview = data;
      S.book = data.book;
      $("emptyState").classList.add("hidden");
      $("bookPanel").classList.remove("hidden");
      renderBook(data);
      renderStyle(data.style);
      renderChapters(data.chapters);
      renderJobs(data.jobs);
      return api("GET", "/api/books/" + encodeURIComponent(id) + "/style/snapshots");
    }).then(function (snaps) {
      renderSnapshots(snaps.snapshots);
    }).catch(fail);
  }

  function renderBook(data) {
    var book = data.book;
    $("bookTitle").textContent = book.title_working;
    $("bookMeta").textContent = "题材：" + (book.genre || []).join("/") +
      " · 记忆版本 " + book.memory_version + " · " + (book.pov_policy || "");
    $("bookBoundaries").textContent = book.boundaries && book.boundaries.length
      ? "边界：" + book.boundaries.map(function (b) { return b.instruction; }).join("；")
      : "尚未记录边界";
    var hasSnap = !!book.style_snapshot_id;
    $("stylePill").textContent = hasSnap ? "文风已确认" : "文风未确认";
    $("stylePill").className = "pill " + (hasSnap ? "ok" : "warn");
    $("chapterPill").textContent = data.chapters.length + " 章";
    $("chapterPill").className = "pill";
    $("submitChapterBtn").disabled = !hasSnap;
    $("jobHint").textContent = hasSnap ? "" : "先完成文风确认后才能正式写作。";
    $("directive").placeholder = "本章要发生什么？有什么必须避免？";
  }

  function renderStyle(style) {
    if (S.overview) S.overview.style = style;
    S.styleTrial = null;
    $("trialArea").classList.add("hidden");
    $("trialBody").textContent = "";
    $("trialSummary").textContent = "";
    $("confirmStyleBtn").dataset.trialId = "";
    $("confirmStyleBtn").disabled = true;
    var rows = style.sources || [];
    $("sourceRows").innerHTML = rows.length ? rows.map(function (r) {
      var status = r.revoked ? '<span class="pill bad">已撤回</span>'
        : '<span class="pill ok">' + esc(r.status) + "</span>";
      var action = r.revoked ? "—" :
        '<button class="small warn" data-revoke="' + esc(r.source_revision_id) + '">撤回</button>';
      return "<tr><td>" + esc(r.file_name) + '<div class="small muted mono">' + esc(r.source_revision_id) +
        "</div></td><td>" + status + "</td><td>" + r.chunk_count + "</td><td>" + action + "</td></tr>";
    }).join("") : '<tr><td colspan="4" class="muted">尚未导入样文</td></tr>';
    Array.prototype.forEach.call($("sourceRows").querySelectorAll("[data-revoke]"), function (btn) {
      btn.onclick = function () { revokeSource(btn.getAttribute("data-revoke")); };
    });

    var idx = style.index || {};
    var run = style.learning_run || {};
    var gate = run.gate || {};
    $("styleSummary").innerHTML = "候选档案：" +
      (style.candidate_profile ? "版本 " + style.candidate_profile.version +
        " · " + (style.confirmed_snapshot ? esc(style.candidate_profile.status)
          : "未获作者确认（开发者可模拟）") : "无") +
      " ｜ 已确认快照：" + (style.confirmed_snapshot ? esc(style.confirmed_snapshot.snapshot_id) : "无") +
      " ｜ 索引：" + esc(idx.status || "unknown") + (idx.dimensions ? " · 维度 " + idx.dimensions : "") +
      " ｜ 撤回代次：" + style.revocation_epoch +
      " ｜ 学习状态：" + esc(run.learning_state || "unknown");

    var cand = style.candidate_profile;
    if (cand && cand.core_rules) {
      var trial = style.latest_trial;
      var trialMatches = !!(trial && trial.trial_id && typeof trial.text === "string" && trial.text.trim()
        && Number(trial.profile_version) === Number(cand.version));
      if (trialMatches) {
        S.styleTrial = { bookId: S.bookId, profileVersion: Number(cand.version), trialId: trial.trial_id };
        $("trialArea").classList.remove("hidden");
        $("trialBody").textContent = trial.text;
        var summary = Array.isArray(trial.summary) ? trial.summary.join("；") : String(trial.summary || "");
        $("trialSummary").textContent = "当前候选 v" + cand.version + " 的已保存试写。" + summary;
        $("confirmStyleBtn").dataset.trialId = trial.trial_id;
      }
      $("trialBtn").textContent = trialMatches ? "重新试写（会调用模型）" : "试写一次";
      $("candidateArea").classList.remove("hidden");
      $("candidateRules").innerHTML = cand.core_rules.map(function (r) {
        return "<li><strong>" + esc(r.dimension) + "</strong>：" + esc(r.instruction) +
          ' <span class="small muted">（置信 ' + Number(r.confidence).toFixed(2) + "，" +
          esc(r.evidence_status || "") + "）</span></li>";
      }).join("");
      $("candidateMeta").textContent = "内容哈希 " + (cand.content_hash || "").slice(0, 12) +
        " · 学习状态 " + (run.learning_state || "unknown") +
        " · 有依据规则 " + (run.evidenced_rule_count || 0) + "/" + (gate.min_evidenced_rules || 3) +
        " · 有依据维度 " + ((run.dimensions || []).length) + "/" + (gate.min_dimensions || 2) +
        " · 证据来源 " + ((run.evidence_source_ids || []).length) + "/" + (gate.min_evidence_sources || 2) +
        " · 候选门 " + (gate.passed ? "通过" : "未通过：" + (gate.missing || []).join("；"));
      var kinds = run.allowed_confirmation_kinds || [];
      var kind = kinds.indexOf("author") >= 0 ? "author"
        : kinds.indexOf("development_test") >= 0 ? "development_test" : "";
      var notice = $("envNotice");
      if (kind === "development_test") {
        notice.classList.remove("hidden");
        notice.textContent = "开发模拟环境：此处的“确认”只写入 development_test 数据根，"
          + "仅证明流程可跑通，不视为作者认可，也不会覆盖正式文风。";
      } else if (kind === "author") {
        notice.classList.remove("hidden");
        notice.textContent = "正式环境：确认将绑定当前候选内容哈希 " +
          (cand.content_hash || "").slice(0, 12) + "和当前展示的试写，确认后正式写作才可用。" +
          (trialMatches ? "请先阅读上方规则和下方已保存试写，再做整体判断。" : "当前候选尚无匹配试写，请先试写一次。");
      } else {
        notice.classList.add("hidden");
        notice.textContent = "";
      }
      $("confirmStyleBtn").dataset.version = cand.version;
      $("confirmStyleBtn").dataset.hash = cand.content_hash || "";
      $("confirmStyleBtn").dataset.kind = kind;
      $("confirmStyleBtn").disabled = !kind || (kind === "author" && !trialMatches);
      $("confirmStyleBtn").textContent = kind === "author" ? "整体确认（作者）"
        : kind === "development_test" ? "模拟确认（开发测试）" : "候选未达门槛";
    } else {
      $("candidateArea").classList.add("hidden");
      $("confirmStyleBtn").dataset.version = "";
      $("confirmStyleBtn").dataset.hash = "";
      $("confirmStyleBtn").dataset.kind = "";
      $("trialBtn").textContent = "试写一次";
    }
  }

  function renderSnapshots(list) {
    if (!list || !list.length) { $("snapshotList").textContent = "无"; return; }
    $("snapshotList").innerHTML = list.map(function (s) {
      var action = s.status === "confirmed" ? '<span class="pill ok">当前</span>' :
        '<button class="small" data-rollback="' + esc(s.snapshot_id) + '">回滚到此</button>';
      return '<div class="list-item"><div class="row" style="justify-content:space-between">' +
        '<div><strong>' + esc(s.snapshot_id) + "</strong> · 档案 v" + s.profile_version +
        ' <span class="pill">' + esc(s.status) + "</span></div><div>" + action + "</div></div>" +
        '<div class="small muted">创建 ' + esc(s.created_at) + " · 来源 " + (s.source_revision_ids || []).length +
        " · 撤回代次 " + s.revocation_epoch + "</div></div>";
    }).join("");
    Array.prototype.forEach.call($("snapshotList").querySelectorAll("[data-rollback]"), function (btn) {
      btn.onclick = function () { rollbackSnapshot(btn.getAttribute("data-rollback")); };
    });
  }

  function renderChapters(chapters) {
    if (!chapters.length) {
      $("chapterRows").innerHTML = '<tr><td colspan="5" class="muted">尚无章节</td></tr>';
      return;
    }
    $("chapterRows").innerHTML = chapters.map(function (c) {
      var counts = c.counts || {};
      return "<tr><td>" + c.chapter_no + "</td><td>" + esc(c.title) + "</td><td>" +
        (counts.body_char_count || 0) + "</td><td>" + c.memory_version +
        '</td><td><button class="small" data-chapter="' + c.chapter_no + '">查看</button></td></tr>';
    }).join("");
    Array.prototype.forEach.call($("chapterRows").querySelectorAll("[data-chapter]"), function (btn) {
      btn.onclick = function () { viewChapter(Number(btn.getAttribute("data-chapter"))); };
    });
  }

  function viewChapter(no) {
    api("GET", "/api/books/" + encodeURIComponent(S.bookId) + "/chapters/" + no).then(function (data) {
      var c = data.chapter;
      $("chapterView").style.display = "";
      $("chapterViewTitle").textContent = "第" + c.chapter_no + "章 · " + c.title;
      $("chapterViewBody").textContent = c.body;
      var note = c.continuity_note || {};
      $("chapterViewNote").textContent = formatNote(note);
      S.currentChapterNo = no;
    }).catch(fail);
  }

  function formatNote(note) {
    if (!note) return "无";
    var parts = [];
    if (note.new_facts && note.new_facts.length) parts.push("新增事实：" + note.new_facts.join("；"));
    if (note.state_changes && note.state_changes.length) parts.push("状态变化：" + note.state_changes.join("；"));
    if (note.open_threads && note.open_threads.length) parts.push("未收伏笔：" + note.open_threads.join("；"));
    return parts.join("\n") || "无";
  }

  /* ---------- 作业 ---------- */
  function renderJobs(jobs) {
    var active = jobs.filter(function (j) { return ACTIVE.indexOf(j.state) >= 0; })[0];
    var latest = jobs[0];
    if (active || (latest && ["NEEDS_CLARIFICATION", "PAUSED_RESOURCE", "NEEDS_RECOVERY", "CANCELLED"].indexOf(latest.state) >= 0)) {
      S.jobId = (active || latest).job_id;
      pollJob(S.jobId, true);
    } else if (latest && latest.state === "DELIVERED") {
      S.jobId = latest.job_id;
      renderJob(latest);
    } else {
      $("jobStateLine").textContent = "尚无进行中的任务";
      $("jobProgress").style.width = "0";
      $("jobStates").innerHTML = "";
      $("cancelJobBtn").disabled = true;
      $("resumeJobBtn").disabled = true;
      $("jobQuestion").classList.add("hidden");
      $("jobError").classList.add("hidden");
      $("jobDraft").classList.add("hidden");
      $("deliveryCard").style.display = "none";
    }
  }

  function startPoll(jobId) { S.jobId = jobId; pollJob(jobId, true); }
  function stopPoll() { if (S.timer) { clearInterval(S.timer); S.timer = null; } }

  function pollJob(jobId, immediate) {
    stopPoll();
    var tick = function () {
      api("GET", "/api/jobs/" + encodeURIComponent(jobId)).then(function (data) {
        renderJob(data.job);
        var state = data.job.state;
        if (ACTIVE.indexOf(state) < 0) {
          stopPoll();
          if (state === "DELIVERED") refreshCurrent();
        }
      }).catch(function (err) { stopPoll(); fail(err); });
    };
    if (immediate) tick();
    S.timer = setInterval(tick, 1600);
  }

  function renderJob(job) {
    var evidence = $("contextEvidence");
    if (evidence) {
      var contexts = job.context_manifests || [];
      evidence.textContent = contexts.length ? contexts.map(function (m) {
        return "阶段：" + m.stage + "\n记忆版本：" + m.memory_version +
          "\n实际预算（估算）：" + JSON.stringify(m.budget) +
          "\n使用的事实与近期事件：" + JSON.stringify(m.memory) +
          "\n实际提供的实体与版本：" + JSON.stringify(m.entities || []) +
          "\n剧情约束：" + JSON.stringify(m.constraints) +
          "\n文风规则：" + m.style_rule_ids.join(", ");
      }).join("\n\n") : "本任务尚未发出生成请求；资格、授权或资源问题请查看实际错误。";
      if ((job.provider_calls || []).length) evidence.textContent += "\n\n实际返回与调用耗时（含失败）：\n" + JSON.stringify(job.provider_calls);
    }
    var state = job.state;
    $("jobStateLine").innerHTML = "<strong>" + esc(job.progress_text || LABELS[state] || state) +
      '</strong> <span class="pill">' + esc(state) + "</span>";
    var idx = STEPS.indexOf(state);
    if (state === "NEEDS_CLARIFICATION") idx = STEPS.indexOf("BRIEFED");
    var pct = state === "DELIVERED" ? 100 : Math.max(4, Math.round(((idx + 1) / STEPS.length) * 100));
    $("jobProgress").style.width = pct + "%";
    $("jobStates").innerHTML = STEPS.map(function (step, i) {
      var cls = "state-step";
      if (state === "DELIVERED" || (idx > 0 && i < idx)) cls += " done";
      if (i === idx && state !== "DELIVERED") cls += " now";
      return '<span class="' + cls + '">' + LABELS[step] + "</span>";
    }).join("");
    $("submitChapterBtn").disabled = ACTIVE.indexOf(state) >= 0;
    var calls = job.generation_calls || {};
    $("jobMeta").textContent = "第 " + job.chapter_no + " 章 · 修订 " + (job.revision_rounds_used || 0) +
      " 轮 · 模型调用 " + (calls.used || 0) + "/" + (calls.limit || 0) +
      " · 基于记忆版本 " + job.base_memory_version;

    $("cancelJobBtn").disabled = ACTIVE.indexOf(state) < 0 && state !== "NEEDS_CLARIFICATION";
    $("resumeJobBtn").disabled = ["PAUSED_RESOURCE", "NEEDS_RECOVERY", "CANCELLED"].indexOf(state) < 0;

    var q = job.question;
    if (q && state === "NEEDS_CLARIFICATION") {
      $("jobQuestion").classList.remove("hidden");
      $("questionText").textContent = q.text || q.question || "需要你确认一个问题";
      $("questionOptions").innerHTML = (q.options || []).map(function (opt, i) {
        var text = typeof opt === "string" ? opt : (opt.label || opt.text || "");
        return '<button class="small" data-opt="' + i + '">' + esc(text) + "</button>";
      }).join("");
      Array.prototype.forEach.call($("questionOptions").querySelectorAll("[data-opt]"), function (btn) {
        btn.onclick = function () {
          var opt = (q.options || [])[Number(btn.getAttribute("data-opt"))];
          var text = typeof opt === "string" ? opt : (opt.label || opt.text || "");
          $("answerInput").value = text;
        };
      });
      $("answerBtn").dataset.question = q.question_id;
    } else {
      $("jobQuestion").classList.add("hidden");
    }

    if (job.error) {
      $("jobError").classList.remove("hidden");
      $("jobError").innerHTML = "<strong>" + esc(job.error.code) + "</strong>：" +
        esc(job.error.user_message || "") + (job.error.stage ? ' <span class="small muted">阶段 ' +
        esc(job.error.stage) + "</span>" : "");
    } else {
      $("jobError").classList.add("hidden");
    }

    if (job.draft_preview) {
      $("jobDraft").classList.remove("hidden");
      $("draftBody").textContent = job.draft_preview.title + "\n\n" + job.draft_preview.body +
        (job.draft_preview.partial ? "\n\n……（预览截断）" : "");
    } else {
      $("jobDraft").classList.add("hidden");
    }

    if (job.delivery) {
      var d = job.delivery;
      S.currentChapterNo = d.chapter_no;
      $("deliveryCard").style.display = "";
      $("deliveryTitle").textContent = "第" + d.chapter_no + "章 · " + d.title;
      $("deliveryMeta").textContent = "字数 " + (d.counts && d.counts.body_char_count || 0) +
        " · 记忆版本 " + d.memory_version + " · 正文哈希 " + (d.body_hash || "").slice(0, 10) +
        " · 下一步：" + (d.next_action === "wait_for_user_guidance" ? "等待你的新指引（不会自动续写）" : d.next_action);
      $("deliveryBody").textContent = d.body;
      $("continuityNote").textContent = formatNote(d.continuity_note);
    } else {
      $("deliveryCard").style.display = "none";
    }
  }

  function refreshCurrent() {
    if (!S.bookId) return;
    api("GET", "/api/books/" + encodeURIComponent(S.bookId)).then(function (data) {
      S.overview = data;
      S.book = data.book;
      renderBook(data);
      renderStyle(data.style);
      renderChapters(data.chapters);
      renderFeedback(data.feedback);
      return api("GET", "/api/books/" + encodeURIComponent(S.bookId) + "/style/snapshots");
    }).then(function (snaps) { renderSnapshots(snaps.snapshots); })
      .then(function () { return api("GET", "/api/books"); })
      .then(function (data) { renderBooks(data.books); })
      .catch(fail);
  }

  /* ---------- 写作动作 ---------- */
  function submitChapter() {
    var text = $("directive").value.trim();
    if (!text) { toast("请先写本章指引", true); return; }
    $("submitChapterBtn").disabled = true;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/jobs", {
      user_text: text,
      expected_memory_version: S.book ? S.book.memory_version : null
    }).then(function (data) {
      $("directive").value = "";
      startPoll(data.job.job_id);
      toast("已开始本章；完成后会停下等待下一条指引");
    }).catch(function (err) {
      fail(err);
      $("submitChapterBtn").disabled = false;
    });
  }

  function answerQuestion() {
    var text = $("answerInput").value.trim();
    if (!text) { toast("请填写回答", true); return; }
    api("POST", "/api/jobs/" + encodeURIComponent(S.jobId) + "/answer", {
      question_id: $("answerBtn").dataset.question, answer_text: text
    }).then(function () {
      $("answerInput").value = "";
      startPoll(S.jobId);
    }).catch(fail);
  }

  function cancelJob() {
    api("POST", "/api/jobs/" + encodeURIComponent(S.jobId) + "/cancel", {}).then(function (data) {
      renderJob(data.job);
      toast(data.note || "已请求取消");
      refreshCurrent();
    }).catch(fail);
  }

  function resumeJob() {
    api("POST", "/api/jobs/" + encodeURIComponent(S.jobId) + "/resume", {}).then(function (data) {
      renderJob(data.job);
      startPoll(S.jobId);
      toast(data.note || "已恢复断点");
    }).catch(fail);
  }

  function exportChapter(fmt) {
    var no = S.currentChapterNo;
    if (!no) { toast("请先在章节列表选择一章", true); return; }
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/chapters/" + no + "/export",
      { format: fmt }).then(function (data) {
      var name = data.path.split(/[\\/]/).pop();
      window.location = "/api/exports/" + encodeURIComponent(name);
      toast("已导出 " + name);
    }).catch(fail);
  }

  function exportBook(fmt) {
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/export", { format: fmt })
      .then(function (data) {
        window.location = "/api/exports/" + encodeURIComponent(data.filename);
        toast("已导出整本 " + data.chapter_count + " 章");
      }).catch(fail);
  }

  /* ---------- 样文与文风 ---------- */
  function uploadSamples() {
    var input = $("sampleFiles");
    if (!input.files || !input.files.length) { toast("请选择样文文件", true); return; }
    var form = new FormData();
    Array.prototype.forEach.call(input.files, function (f) { form.append("files", f, f.name); });
    form.append("note", $("sampleNote").value.trim());
    $("uploadSamplesBtn").disabled = true;
    upload("/api/books/" + encodeURIComponent(S.bookId) + "/samples", form).then(function (data) {
      var okCount = data.imported.length;
      $("importResult").innerHTML = (okCount ? '<span class="pill ok">成功 ' + okCount +
        " 个</span> " : "") + (data.failed.length ? '<span class="pill bad">失败 ' +
        data.failed.length + " 个</span>" : "") +
        data.failed.map(function (f) { return '<div class="small">' + esc(f.file) + "：" +
          esc(f.error.user_message) + "</div>"; }).join("");
      input.value = "";
      refreshCurrent();
    }).catch(fail).then(function () { $("uploadSamplesBtn").disabled = false; });
  }

  function revokeSource(revisionId) {
    if (!window.confirm("撤回该样文？撤回后当前及后续章节检索将立即剔除，不复活缓存。")) return;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/samples/" +
      encodeURIComponent(revisionId) + "/revoke", {}).then(function () {
      toast("已撤回，撤回代次已更新");
      refreshCurrent();
    }).catch(fail);
  }

  function renderFeedback(data) {
    if (!data) return;
    var items = data.feedback || [];
    var prefs = data.preferences || [];
    $("feedbackList").innerHTML = (items.length || prefs.length) ? items.slice(0, 8).map(function (f) {
      return "<div>" + esc(f.text) + ' <span class="pill">' + esc(f.dimension) + " · " +
        esc(f.status) + "</span></div>";
    }).join("") + prefs.filter(function (p) { return p.status === "active"; }).map(function (p) {
      return '<div><span class="pill ok">长期偏好</span> ' + esc(p.instruction) +
        '</div>';
    }).join("") : "暂无反馈记录。";
  }

  function submitFeedback() {
    var text = $("feedbackText").value.trim();
    if (!text) { toast("请先写反馈内容", true); return; }
    var chapterNo = S.currentChapterNo ||
      (S.overview && S.overview.chapters && S.overview.chapters.length
        ? Math.max.apply(null, S.overview.chapters.map(function (c) { return c.chapter_no; })) : null);
    $("feedbackBtn").disabled = true;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/feedback",
      { text: text, chapter_no: chapterNo }).then(function (data) {
      $("feedbackText").value = "";
      toast(data.message || "反馈已记录");
      refreshCurrent();
    }).catch(fail).then(function () { $("feedbackBtn").disabled = false; });
  }

  function rebuildStyle() {
    $("rebuildBtn").disabled = true;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/style/rebuild", {})
      .then(function (data) {
        toast("候选档案 v" + data.profile.version + " 已生成；索引 " + (data.index.status || ""));
        refreshCurrent();
      }).catch(fail).then(function () { $("rebuildBtn").disabled = false; });
  }

  function trialStyle() {
    var version = S.overview && S.overview.style.candidate_profile
      ? S.overview.style.candidate_profile.version : null;
    $("trialBtn").disabled = true;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/style/trial",
      { profile_version: version }).then(function (data) {
      return api("GET", "/api/books/" + encodeURIComponent(S.bookId) + "/style");
    }).then(function (style) {
      renderStyle(style);
    }).catch(fail).then(function () { $("trialBtn").disabled = false; });
  }

  function confirmStyle() {
    var btn = $("confirmStyleBtn");
    var kind = btn.dataset.kind || "";
    if (!kind || btn.disabled) return;
    if (kind === "author" && (!S.styleTrial || S.styleTrial.bookId !== S.bookId ||
        S.styleTrial.profileVersion !== Number(btn.dataset.version) || S.styleTrial.trialId !== btn.dataset.trialId)) {
      toast("当前候选缺少匹配试写，请刷新后查看。", true);
      return;
    }
    var prompt = kind === "author"
      ? "确认后正式写作将使用该档案；是否继续？"
      : "开发模拟确认只写入 development_test 数据根，不视为作者认可；是否继续？";
    if (!window.confirm(prompt)) return;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/style/confirm-candidate", {
      profile_version: Number(btn.dataset.version),
      candidate_hash: btn.dataset.hash,
      confirmation_kind: kind,
      trial_id: kind === "author" ? btn.dataset.trialId : null,
      operation_id: "op-ui-" + Date.now()
    }).then(function () {
      toast(kind === "author" ? "文风已整体确认" : "已记录开发模拟确认");
      refreshCurrent();
    }).catch(fail);
  }

  function rollbackSnapshot(snapshotId) {
    if (!window.confirm("回滚到该快照？已撤回来源不会被复活。")) return;
    api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/style/rollback",
      { snapshot_id: snapshotId }).then(function () {
      toast("已回滚");
      refreshCurrent();
    }).catch(fail);
  }

  /* ---------- 设置 ---------- */
  function fillRoleThinking(gen) {
    var role = $("genRole").value || "writer";
    var map = gen.role_thinking || {};
    var item = map[role] || {};
    $("genThinking").value = item.thinking || "disabled";
    $("genEffort").value = item.reasoning_effort || "none";
  }

  function fillSettings(cfg) {
    var gen = cfg.generation || {};
    var emb = cfg.embedding || {};
    var chapter = cfg.chapter || {};
    $("genAdapter").value = gen.adapter || "mock";
    $("genEndpoint").value = gen.endpoint || "";
    $("genModel").value = gen.model || "";
    $("genLocation").value = gen.execution_location || "local";
    $("genTested").value = gen.tested_context_tokens || 8192;
    $("genMaxOut").value = gen.max_output_tokens || 2048;
    $("genMockMode").value = gen.mock_mode || "normal";
    $("genThinkingProtocol").value = gen.thinking_protocol || "none";
    fillRoleThinking(gen);
    $("embAdapter").value = emb.adapter || "none";
    $("embEndpoint").value = emb.endpoint || "";
    $("embModel").value = emb.model || "";
    $("embLocation").value = emb.execution_location || "local";
    $("privacyMode").value = (cfg.privacy || {}).mode || "local_only";
    $("chapTarget").value = chapter.target_chars || 2500;
    $("chapMin").value = chapter.soft_min_chars || 2000;
    $("chapMax").value = chapter.soft_max_chars || 3000;
    $("chapCalls").value = chapter.max_calls || 18;
    $("chapRounds").value = chapter.max_revision_rounds == null ? 2 : chapter.max_revision_rounds;
    $("privacyBadge").textContent = (cfg.privacy || {}).mode || "local_only";
  }

  function saveGeneration() {
    var proto = $("genThinkingProtocol").value;
    var role = $("genRole").value || "writer";
    var previous = ((S.settings && S.settings.config && S.settings.config.generation || {}).role_thinking) || {};
    var roleThinking = JSON.parse(JSON.stringify(previous));
    roleThinking[role] = { thinking: $("genThinking").value, reasoning_effort: $("genEffort").value };
    var gen = {
      adapter: $("genAdapter").value, endpoint: $("genEndpoint").value.trim(),
      model: $("genModel").value.trim(), execution_location: $("genLocation").value,
      tested_context_tokens: Number($("genTested").value),
      max_output_tokens: Number($("genMaxOut").value),
      mock_mode: $("genMockMode").value,
      thinking_protocol: proto === "deepseek" ? "deepseek" : "",
      supports_thinking: proto === "deepseek",
      role_thinking: roleThinking
    };
    var key = $("genApiKey").value;
    if (key) gen.api_key = key;
    api("PUT", "/api/settings", { generation: gen }).then(function (data) {
      S.settings = data.config;
      fillSettings(data.config.config);
      $("genApiKey").value = "";
      $("mockBadge").classList.toggle("hidden", !data.config.mock);
      toast("已保存生成设置");
    }).catch(fail);
  }

  function saveEmbedding() {
    api("PUT", "/api/settings", {
      embedding: {
        adapter: $("embAdapter").value, endpoint: $("embEndpoint").value.trim(),
        model: $("embModel").value.trim(), execution_location: $("embLocation").value
      }
    }).then(function (data) {
      fillSettings(data.config.config);
      toast("已保存嵌入设置；重建档案后生效");
    }).catch(fail);
  }

  function savePrivacy() {
    api("PUT", "/api/settings", {
      privacy: { mode: $("privacyMode").value },
      chapter: {
        target_chars: Number($("chapTarget").value),
        soft_min_chars: Number($("chapMin").value),
        soft_max_chars: Number($("chapMax").value),
        max_calls: Number($("chapCalls").value),
        max_revision_rounds: Number($("chapRounds").value)
      }
    }).then(function (data) {
      fillSettings(data.config.config);
      toast("已保存");
    }).catch(fail);
  }

  function probe() {
    $("probeBtn").disabled = true;
    $("probeResult").textContent = "正在探测……";
    api("POST", "/api/providers/probe", {}).then(function (data) {
      renderProbe(data);
    }).catch(fail).then(function () { $("probeBtn").disabled = false; });
  }

  function renderProbe(data) {
    var gen = data.generation || {};
    var emb = data.embedding || {};
    function line(caps, label) {
      var ok = caps.health === "ready" || caps.health === "degraded";
      return '<div class="small"><span class="pill ' + (ok ? "ok" : "bad") + '">' + label + "</span> " +
        esc(caps.provider_id || "") + " · " + esc(caps.model_id || "") +
        " · " + esc(caps.execution_location || "") +
        (caps.error ? ' <span class="muted">' + esc(caps.error) + "</span>" : "") +
        (caps.installed_models ? ' <span class="muted">已安装：' +
          esc((caps.installed_models || []).slice(0, 8).join(", ")) + "</span>" : "") + "</div>";
    }
    $("probeResult").innerHTML = line(gen, "生成") +
      (emb.available === false ? '<div class="small"><span class="pill warn">嵌入</span> ' +
        esc(emb.error || "未配置") + "</div>" : line(emb, "嵌入")) +
      '<div class="small muted">隐私模式：' + esc(data.privacy_mode || "") + "</div>";
  }

  function resetSettings() {
    if (!window.confirm("恢复推荐设置？模型适配器会回到 mock。")) return;
    api("POST", "/api/settings/reset", {}).then(function (data) {
      fillSettings(data.config.config);
      $("mockBadge").classList.remove("hidden");
      toast("已恢复推荐设置，重启服务后端口/数据设置生效");
    }).catch(fail);
  }

  function createConsent() {
    api("POST", "/api/consents", {
      provider_id: $("consentProvider").value.trim(),
      model_id: $("consentModel").value.trim(),
      endpoint: $("consentEndpoint").value.trim(),
      stages: $("consentStages").value.split(",").map(function (s) { return s.trim(); }).filter(Boolean),
      data_categories: $("consentCategories").value.split(",").map(function (s) { return s.trim(); }).filter(Boolean),
      allow_raw_excerpt: $("consentRaw").value === "1"
    }).then(function () {
      toast("授权已创建");
      loadConsents();
    }).catch(fail);
  }

  function loadConsents() {
    api("GET", "/api/consents").then(function (data) {
      $("consentList").innerHTML = data.consents.length ? data.consents.map(function (c) {
        return '<div class="list-item small"><strong>' + esc(c.provider_id) + " / " + esc(c.model_id) +
          "</strong> · " + esc(c.endpoint) + "<br>阶段 " + esc((c.stages || []).join(",")) +
          " · 类别 " + esc((c.data_categories || []).join(",")) +
          " · 样文原文 " + (c.allow_raw_excerpt ? "是" : "否") +
          (c.revoked_at ? ' <span class="pill bad">已撤销</span>' :
            ' <button class="small warn" data-revoke-consent="' + esc(c.consent_id) + '">撤销</button>') +
          "</div>";
      }).join("") : '<span class="muted">无授权</span>';
      Array.prototype.forEach.call($("consentList").querySelectorAll("[data-revoke-consent]"), function (btn) {
        btn.onclick = function () {
          api("POST", "/api/consents/" + encodeURIComponent(btn.getAttribute("data-revoke-consent")) +
            "/revoke", {}).then(function () { toast("已撤销"); loadConsents(); }).catch(fail);
        };
      });
    }).catch(fail);
  }

  /* ---------- 备份与隐私 ---------- */
  function loadBackups() {
    api("GET", "/api/backups").then(function (data) {
      $("backupRows").innerHTML = data.backups.length ? data.backups.map(function (b) {
        return "<tr><td>" + esc(b.file) + '</td><td class="small">' + esc(b.created_at) +
          "</td><td>" + Math.round(b.size / 1024) + " KB</td><td>" +
          '<button class="small" data-verify="' + esc(b.file) + '">校验</button> ' +
          '<button class="small warn" data-restore="' + esc(b.file) + '">恢复</button></td></tr>';
      }).join("") : '<tr><td colspan="4" class="muted">无备份</td></tr>';
      Array.prototype.forEach.call($("backupRows").querySelectorAll("[data-verify]"), function (btn) {
        btn.onclick = function () {
          api("POST", "/api/backups/verify", { file: btn.getAttribute("data-verify") })
            .then(function (info) {
              toast(info.valid ? "备份校验通过" : "备份校验失败", !info.valid);
            }).catch(fail);
        };
      });
      Array.prototype.forEach.call($("backupRows").querySelectorAll("[data-restore]"), function (btn) {
        btn.onclick = function () {
          if (!window.confirm("恢复将在重启服务后生效，当前数据会保留为 .pre-restore。继续？")) return;
          api("POST", "/api/backups/restore", { file: btn.getAttribute("data-restore") })
            .then(function (data) { toast(data.message); }).catch(fail);
        };
      });
    }).catch(fail);
  }

  function loadEgress() {
    api("GET", "/api/privacy/egress").then(function (data) {
      $("egressRows").innerHTML = data.events.length ? data.events.map(function (e) {
        return '<tr><td class="small">' + esc(e.created_at) + "</td><td>" + esc(e.provider_id) +
          "</td><td>" + esc(e.stage) + '</td><td><span class="pill ' +
          (e.decision === "allow" ? "ok" : "bad") + '">' + esc(e.decision) + "</span></td><td class=\"small\">" +
          esc((e.data_categories || []).join(",")) + "</td></tr>";
      }).join("") : '<tr><td colspan="5" class="muted">无记录</td></tr>';
    }).catch(fail);
  }

  /* ---------- 事件 ---------- */
  function bind() {
    $("createBookBtn").onclick = function () {
      var text = $("newBookText").value.trim();
      if (!text) { toast("请描述作品方向", true); return; }
      api("POST", "/api/books", { user_text: text, title: $("newBookTitle").value.trim() })
        .then(function (data) {
          $("newBookText").value = "";
          $("newBookTitle").value = "";
          toast("作品已创建");
          return api("GET", "/api/books");
        }).then(function (data) {
          renderBooks(data.books);
          selectBook(data.books[0].book_id);
          $("emptyState").classList.add("hidden");
        }).catch(fail);
    };
    $("submitChapterBtn").onclick = submitChapter;
    $("cancelJobBtn").onclick = cancelJob;
    $("resumeJobBtn").onclick = resumeJob;
    $("answerBtn").onclick = answerQuestion;
    $("exportTxtBtn").onclick = function () { exportChapter("txt"); };
    $("exportMdBtn").onclick = function () { exportChapter("md"); };
    $("chapterExportTxt").onclick = function () { exportChapter("txt"); };
    $("exportBookTxt").onclick = function () { exportBook("txt"); };
    $("exportBookMd").onclick = function () { exportBook("md"); };
    $("uploadSamplesBtn").onclick = uploadSamples;
    $("rebuildBtn").onclick = rebuildStyle;
    $("trialBtn").onclick = trialStyle;
    $("confirmStyleBtn").onclick = confirmStyle;
    $("feedbackBtn").onclick = submitFeedback;
    $("genRole").onchange = function () {
      if (S.settings && S.settings.config) fillRoleThinking(S.settings.config.generation || {});
    };
    $("saveGenBtn").onclick = saveGeneration;
    $("saveEmbBtn").onclick = saveEmbedding;
    $("savePrivacyBtn").onclick = savePrivacy;
    $("resetSettingsBtn").onclick = resetSettings;
    $("probeBtn").onclick = probe;
    $("createConsentBtn").onclick = createConsent;
    $("backupBtn").onclick = function () {
      api("POST", "/api/backups", {}).then(function (data) {
        toast("备份完成：" + data.backup_file);
        loadBackups();
      }).catch(fail);
    };
    $("refreshEgressBtn").onclick = loadEgress;
    $("correctionBtn").onclick = function () {
      var text = $("correctionText").value.trim();
      if (!text) { toast("请填写修正内容", true); return; }
      api("POST", "/api/books/" + encodeURIComponent(S.bookId) + "/corrections", { user_text: text })
        .then(function (data) {
          $("correctionHint").textContent = "已记录，记忆版本 " + data.memory_version;
          $("correctionText").value = "";
          refreshCurrent();
        }).catch(fail);
    };

    Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (tab) {
      tab.onclick = function () {
        Array.prototype.forEach.call(document.querySelectorAll(".tab"), function (t) {
          t.classList.remove("active");
        });
        tab.classList.add("active");
        ["write", "style", "chapters", "settings", "ops"].forEach(function (name) {
          $("tab-" + name).classList.toggle("hidden", name !== tab.dataset.tab);
        });
        S.tab = tab.dataset.tab;
        if (S.tab === "ops") { loadBackups(); loadEgress(); }
        if (S.tab === "settings") { loadConsents(); }
      };
    });
  }

  bind();
  if (location.hash) {
    var deepTab = document.querySelector('.tab[data-tab="' + location.hash.slice(1) + '"]');
    if (deepTab) deepTab.click();
  }
  bootstrap().then(function () {
    $("dataRoot").textContent = "";
    return api("GET", "/api/health");
  }).then(function (h) {
    if (h) {
      $("dataRoot").textContent = h.data_root;
      $("privacyBadge").textContent = h.privacy_mode;
      $("mockBadge").classList.toggle("hidden", !h.mock);
    }
  }).catch(function () { });
})();
