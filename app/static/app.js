(function () {
  "use strict";

  const DATA = window.RECOVERY_DATA || { files: [], maxSelection: 8 };
  const FILES = new Map(DATA.files.map((f) => [f.id, f]));
  const MAX_SELECTION = DATA.maxSelection || 8;

  const state = {
    queue: [],
    plan: null,
    planKey: null,
    runRecord: null,
  };

  const $ = (id) => document.getElementById(id);
  const queueEl = $("queue");
  const queueCountEl = $("queue-count");
  const queueEmptyEl = $("queue-empty");
  const clearBtn = $("clear-queue");
  const planBtn = $("plan-btn");
  const selectionError = $("selection-error");
  const planPanel = $("plan-panel");
  const planSummary = $("plan-summary");
  const planBody = $("plan-body");
  const runBtn = $("run-btn");
  const runError = $("run-error");
  const faultEnabled = $("fault-enabled");
  const faultTargetWrap = $("fault-target-wrap");
  const faultFile = $("fault-file");
  const resultPanel = $("result-panel");
  const resultSummary = $("result-summary");
  const resultBody = $("result-body");
  const downloads = $("downloads");
  const maxMountsEl = $("max-mounts");
  const stagingLimitEl = $("staging-limit");

  const fmtBytes = (n) => {
    if (n == null) return "—";
    if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(2) + " MiB";
    if (n >= 1024) return (n / 1024).toFixed(1) + " KiB";
    return n + " B";
  };
  const fmtInt = (n) => (n == null ? "—" : Number(n).toLocaleString("en-US"));

  function escapeHtml(value) {
    return String(value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function renderQueue() {
    queueEl.innerHTML = "";
    state.queue.forEach((id, index) => {
      const file = FILES.get(id);
      if (!file) return;
      const li = document.createElement("li");
      li.innerHTML =
        '<span class="ord">' + (index + 1) + "</span>" +
        '<span class="q-main"><span class="q-name">' + escapeHtml(file.name) + "</span>" +
        '<span class="q-meta">' + escapeHtml(file.volume_label) + " · " + fmtBytes(file.size) + " · 偏移 " + fmtInt(file.offset) + " B</span></span>" +
        '<span class="q-tools">' +
        '<button type="button" data-act="up" data-idx="' + index + '" title="上移">↑</button>' +
        '<button type="button" data-act="down" data-idx="' + index + '" title="下移">↓</button>' +
        '<button type="button" data-act="remove" data-idx="' + index + '" title="移除">✕</button>' +
        "</span>";
      queueEl.appendChild(li);
    });
    queueCountEl.textContent = String(state.queue.length);
    queueEmptyEl.classList.toggle("hidden", state.queue.length > 0);
    document.querySelectorAll(".file-row").forEach((row) => {
      const id = row.dataset.fileId;
      const selected = state.queue.includes(id);
      row.classList.toggle("selected", selected);
      const btn = row.querySelector(".add-btn");
      if (btn) {
        btn.disabled = selected || state.queue.length >= MAX_SELECTION;
        btn.textContent = selected ? "已加入" : "加入";
      }
    });
    refreshFaultOptions();
    invalidatePlan();
  }

  function addFile(id) {
    if (state.queue.includes(id)) return;
    if (state.queue.length >= MAX_SELECTION) {
      selectionError.textContent = "最多只能选择 " + MAX_SELECTION + " 个文件。";
      return;
    }
    selectionError.textContent = "";
    state.queue.push(id);
    renderQueue();
  }

  queueEl.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-act]");
    if (!btn) return;
    const index = Number(btn.dataset.idx);
    const act = btn.dataset.act;
    if (act === "up" && index > 0) {
      [state.queue[index - 1], state.queue[index]] = [state.queue[index], state.queue[index - 1]];
    } else if (act === "down" && index < state.queue.length - 1) {
      [state.queue[index + 1], state.queue[index]] = [state.queue[index], state.queue[index + 1]];
    } else if (act === "remove") {
      state.queue.splice(index, 1);
    }
    renderQueue();
  });

  document.querySelectorAll(".add-btn").forEach((btn) => {
    btn.addEventListener("click", () => addFile(btn.dataset.id));
  });

  clearBtn.addEventListener("click", () => {
    state.queue = [];
    selectionError.textContent = "";
    renderQueue();
  });

  function invalidatePlan() {
    state.plan = null;
    state.planKey = null;
    planPanel.classList.add("hidden");
    resultPanel.classList.add("hidden");
    runError.textContent = "";
  }

  function currentLimits() {
    return {
      max_mounts: maxMountsEl.value.trim(),
      staging_limit: stagingLimitEl.value.trim(),
    };
  }

  [maxMountsEl, stagingLimitEl].forEach((el) => el.addEventListener("input", invalidatePlan));

  async function postJSON(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = null;
    try {
      data = await response.json();
    } catch (err) {
      data = { error: "服务器返回了无法解析的响应（HTTP " + response.status + "）。" };
    }
    return { ok: response.ok, status: response.status, data };
  }

  planBtn.addEventListener("click", async () => {
    selectionError.textContent = "";
    runError.textContent = "";
    if (state.queue.length === 0) {
      selectionError.textContent = "请至少选择一个文件。";
      return;
    }
    const limits = currentLimits();
    if (!limits.max_mounts || !limits.staging_limit) {
      selectionError.textContent = "请填写挂载次数上限和暂存字节上限。";
      return;
    }
    planBtn.disabled = true;
    planBtn.textContent = "计算中…";
    try {
      const { ok, data } = await postJSON("/api/plan", {
        order: state.queue,
        max_mounts: limits.max_mounts,
        staging_limit: limits.staging_limit,
      });
      if (!ok) {
        selectionError.textContent = formatApiError(data);
        return;
      }
      state.plan = data;
      state.planKey = JSON.stringify({ order: state.queue, limits });
      renderPlan(data);
      planPanel.classList.remove("hidden");
      if (data.feasible) {
        planPanel.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } catch (err) {
      selectionError.textContent = "请求失败：" + err.message;
    } finally {
      planBtn.disabled = false;
      planBtn.textContent = "生成恢复方案";
    }
  });

  function formatApiError(data) {
    if (!data) return "未知错误。";
    if (data.field_errors) {
      const parts = Object.values(data.field_errors).filter(Boolean);
      if (parts.length) return parts.join(" ");
    }
    return data.error || data.message || "请求失败。";
  }

  function renderPlan(data) {
    const plan = data.plan || null;
    const mountLimit = Number(data.max_mounts);
    const stagingLimit = Number(data.staging_limit);
    planSummary.textContent =
      "暂存上限 " + fmtBytes(stagingLimit) + " · 挂载上限 " + mountLimit + " 次";

    if (!data.feasible) {
      planBody.innerHTML = renderInfeasible(data);
      runBtn.disabled = true;
      runBtn.classList.add("hidden");
      return;
    }

    const planMounts = data.min_mounts ?? plan.mounts;
    const peak = data.peak_staging ?? plan.peak_staging;
    const statClass = planMounts > mountLimit ? "bad" : "good";
    const peakClass = peak > stagingLimit ? "bad" : "good";

    let html = '<div class="plan-meta">' +
      '<div class="stat ' + statClass + '"><div class="k">计划挂载次数</div><div class="v">' + planMounts + " / " + mountLimit + "</div></div>" +
      '<div class="stat ' + peakClass + '"><div class="k">峰值暂存</div><div class="v">' + fmtBytes(peak) + " / " + fmtBytes(stagingLimit) + "</div></div>" +
      '<div class="stat"><div class="k">文件数据合计</div><div class="v">' + fmtBytes(data.total_bytes) + "</div></div>" +
      '<div class="stat"><div class="k">涉及卷数</div><div class="v">' + (plan.sessions ? plan.sessions.length : "—") + "</div></div>" +
      "</div>";

    if (planMounts > mountLimit) {
      html += '<div class="infeasible"><h3>挂载次数超限</h3>' +
        "<p>" + escapeHtml(data.message || "最少挂载次数超过上限。") + "</p>" +
        "<p>可以放宽挂载次数上限，或在暂存上限允许的前提下减少文件 / 调整顺序。</p></div>";
      planBody.innerHTML = html;
      runBtn.disabled = true;
      runBtn.classList.add("hidden");
      return;
    }

    html += '<div class="plan-flow">';
    plan.sessions.forEach((session) => {
      const reads = session.reads.map((read) => {
        return "<li>读取 <span class=\"read-name\">" + escapeHtml(read.name) + "</span>" +
          " <span class=\"sub-line\">偏移 " + fmtInt(read.offset) + " B，前移 " + fmtInt(read.seek_bytes) +
          " B，读 " + fmtBytes(read.size) + "；读完后暂存 " + fmtBytes(read.staging_after) + "</span></li>";
      }).join("");
      const deliveries = session.deliveries.map((item) => {
        return "<li>交付第 " + item.delivery_index + " 个文件 <span class=\"read-name\">" +
          escapeHtml(item.name) + "</span> <span class=\"sub-line\">释放 " + fmtBytes(item.released_bytes) + "</span></li>";
      }).join("");
      html += '<article class="session"><div class="session-head"><span>第 <strong>' + session.mount_no +
        '</strong> 次挂载 · ' + escapeHtml(session.volume_label) + "</span>" +
        '<span class="kv">' + escapeHtml(session.volume_id) + " · 结束位置 " + fmtInt(session.end_position) + " B</span></div>" +
        "<ol>" + reads + deliveries + "</ol></article>";
    });
    html += "</div>";

    html += '<details><summary class="hint">查看逐步时间线（共 ' + plan.steps.length + " 步）</summary>" +
      '<table class="plan-table"><thead><tr><th>#</th><th>动作</th><th>卷</th><th>文件</th><th>偏移 / 字节</th><th>暂存后</th></tr></thead><tbody>';
    plan.steps.forEach((step) => {
      let action = step.type;
      let file = "";
      let amount = "";
      if (step.type === "mount") { action = "挂载"; amount = "从卷首开始"; }
      if (step.type === "unmount") { action = "卸载"; }
      if (step.type === "read") {
        action = "读取";
        file = step.name;
        amount = fmtInt(step.offset) + " B / " + fmtBytes(step.size);
      }
      if (step.type === "deliver") {
        action = "交付";
        file = step.name;
        amount = fmtBytes(step.size);
      }
      html += "<tr><td>" + step.step + "</td><td>" + action + "</td><td class=\"mono\">" +
        escapeHtml(step.volume_id || "") + "</td><td class=\"mono\">" + escapeHtml(file) + "</td><td class=\"mono\">" +
        escapeHtml(amount) + "</td><td class=\"mono\">" + fmtBytes(step.staging_after) + "</td></tr>";
    });
    html += "</tbody></table></details>";

    planBody.innerHTML = html;
    runBtn.disabled = false;
    runBtn.classList.remove("hidden");
  }

  function renderInfeasible(data) {
    let html = '<div class="infeasible"><h3>在这些上限内无解</h3><p>' +
      escapeHtml(data.message || "未找到可行方案。") + "</p>";
    const sug = data.suggestion || {};
    const tips = [];
    if (sug.min_staging != null) {
      tips.push("所选文件中最大者需要至少 <b>" + fmtInt(sug.min_staging) + " B</b>（" +
        fmtBytes(sug.min_staging) + "）暂存空间。");
    }
    if (sug.min_mounts_unbounded != null) {
      tips.push("若暂存足够放下全部所选文件，最少需要 <b>" + sug.min_mounts_unbounded + "</b> 次挂载。");
    }
    if (sug.min_mounts_at_min_staging != null && sug.min_staging != null) {
      tips.push("若暂存上限恰为最大文件大小（" + fmtBytes(sug.min_staging) + "），最少需要 <b>" +
        sug.min_mounts_at_min_staging + "</b> 次挂载。");
    }
    if (tips.length) {
      html += "<p>可调整的方向：</p><ul>" + tips.map((t) => "<li>" + t + "</li>").join("") + "</ul>";
    }
    html += "</div>";
    return html;
  }

  function refreshFaultOptions() {
    const previous = faultFile.value;
    faultFile.innerHTML = "";
    state.queue.forEach((id) => {
      const file = FILES.get(id);
      if (!file) return;
      const option = document.createElement("option");
      option.value = id;
      option.textContent = file.name + "（" + fmtBytes(file.size) + "）";
      faultFile.appendChild(option);
    });
    if (state.queue.includes(previous)) faultFile.value = previous;
    faultTargetWrap.classList.toggle("hidden", !faultEnabled.checked);
    if (!faultEnabled.checked) faultFile.value = faultFile.value || "";
  }

  faultEnabled.addEventListener("change", () => {
    faultTargetWrap.classList.toggle("hidden", !faultEnabled.checked);
  });

  runBtn.addEventListener("click", async () => {
    runError.textContent = "";
    if (!state.plan || !state.plan.feasible) {
      runError.textContent = "请先生成可行方案。";
      return;
    }
    const limits = currentLimits();
    const key = JSON.stringify({ order: state.queue, limits });
    if (key !== state.planKey) {
      runError.textContent = "选择或上限已变更，请重新生成方案。";
      return;
    }
    if (faultEnabled.checked && !faultFile.value) {
      runError.textContent = "请选择要模拟出错的文件。";
      return;
    }
    const faultAfterRaw = $("fault-after").value.trim();
    if (faultEnabled.checked && faultAfterRaw && !/^\d+$/.test(faultAfterRaw)) {
      runError.textContent = "模拟错误位置必须是非负整数。";
      return;
    }
    if (faultEnabled.checked && faultAfterRaw) {
      const target = FILES.get(faultFile.value);
      const position = Number(faultAfterRaw);
      if (target && (position < 1 || position >= target.size)) {
        runError.textContent =
          "模拟错误位置必须落在文件内部（1 到 " + (target.size - 1) + " 字节之间）。";
        return;
      }
    }
    runBtn.disabled = true;
    runBtn.textContent = "执行中…";
    try {
      const { ok, data } = await postJSON("/api/run", {
        order: state.queue,
        plan: state.plan.plan,
        max_mounts: limits.max_mounts,
        staging_limit: limits.staging_limit,
        fault_enabled: faultEnabled.checked,
        fault_file_id: faultEnabled.checked ? faultFile.value : null,
        fault_after_bytes: faultEnabled.checked && faultAfterRaw ? faultAfterRaw : null,
      });
      if (!ok) {
        runError.textContent = formatApiError(data);
        return;
      }
      state.runRecord = data;
      renderResult(data);
      resultPanel.classList.remove("hidden");
      resultPanel.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      runError.textContent = "执行请求失败：" + err.message;
    } finally {
      runBtn.disabled = false;
      runBtn.textContent = "按方案执行";
    }
  });

  function renderResult(record) {
    const ok = record.status === "delivered";
    resultSummary.textContent =
      "挂载 " + record.mounts_used + "/" + record.max_mounts + " 次 · 峰值暂存 " +
      fmtBytes(record.peak_staging) + " / " + fmtBytes(record.staging_limit) +
      " · 已交付 " + record.delivered.length + " 个文件";

    resultBody.innerHTML = "";

    const status = document.createElement("div");
    status.className = "run-status " + (ok ? "ok" : "bad");
    if (ok) {
      status.innerHTML = "<strong>恢复完成。</strong> 所有文件均按交付顺序读取、校验并交付，暂存占用已全部释放。";
    } else {
      const failure = record.failure || {};
      status.innerHTML = "<strong>本轮已停止。</strong> " + escapeHtml(failure.message || "执行中断。") +
        '<div class="kv" style="margin-top:6px">原因：' + escapeHtml(failure.reason || "unknown") +
        " · 已交付 " + record.delivered.length + " 个文件 · 丢弃未完成暂存 " +
        fmtBytes(failure.staged_discarded || 0) + "</div>";
    }
    resultBody.appendChild(status);

    const list = document.createElement("div");
    list.className = "result-list";
    record.steps.forEach((step) => {
      const row = document.createElement("div");
      row.className = "result-step" + (step.type === "abort" ? " abort" : "");
      const labels = {
        mount: "挂载", unmount: "卸载", read_start: "开始读", read_done: "读完",
        deliver: "交付", abort: "中断",
      };
      let detail = "";
      if (step.type === "mount") detail = escapeHtml(step.volume_label || step.volume_id) + " · 从卷首开始";
      else if (step.type === "unmount") detail = escapeHtml(step.volume_id || "") + " · 停在偏移 " + fmtInt(step.position) + " B";
      else if (step.type === "read_start") detail = escapeHtml(step.name) + " · 偏移 " + fmtInt(step.from) + " B · " + fmtBytes(step.size);
      else if (step.type === "read_done") detail = escapeHtml(step.name) + " · 已完整读入暂存";
      else if (step.type === "deliver") detail = escapeHtml(step.name) + " · 按序交付并释放暂存";
      else if (step.type === "abort") detail = escapeHtml(step.message || "中断");
      row.innerHTML =
        '<span class="idx">' + step.step + "</span>" +
        '<span class="badge ' + step.type + '">' + (labels[step.type] || step.type) + "</span>" +
        '<span class="detail">' + detail + "</span>" +
        '<span class="aside">暂存 ' + fmtBytes(step.staging_bytes) + "</span>";
      list.appendChild(row);
    });
    resultBody.appendChild(list);

    downloads.innerHTML = "";
    const heading = document.createElement("h3");
    heading.textContent = ok ? "已交付文件（可下载）" : "仅已交付文件可下载";
    downloads.appendChild(heading);
    if (record.delivered.length === 0) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "本轮没有文件完成交付，因此没有可下载的内容。";
      downloads.appendChild(p);
    } else {
      record.delivered.forEach((item) => {
        const row = document.createElement("div");
        row.className = "download-item";
        row.innerHTML =
          '<span><span class="mono">' + escapeHtml(item.name) + "</span>" +
          '<span class="kv"> · ' + escapeHtml(item.volume_id) + " · " + fmtBytes(item.size) +
          " · SHA-256 已校验</span></span>" +
          '<a href="' + escapeHtml(item.download) + '" download>下载</a>';
        downloads.appendChild(row);
      });
    }
    if (!ok) {
      const note = document.createElement("p");
      note.className = "hint";
      note.textContent = "未完成交付的文件不会被开放下载；修复磁带后可重新执行。";
      downloads.appendChild(note);
    }
  }

  renderQueue();
})();
