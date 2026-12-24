/* 邮件助手网页端：左栏会话记录，中间时间线 + 输入框。原生 JS，无构建步骤。 */
(() => {
  const $ = (id) => document.getElementById(id);
  const state = { current: null, attach: [], intent: "draft", lastKey: "", sending: false };

  const GATE = { draft_review: "待你审核草稿", send: "待你确认发送", send_approval: "待你确认发送" };
  const STATUS = {
    running: "进行中", sent: "已发送", aborted: "已放弃", rejected: "已驳回，重写中", refused: "已拒答",
    needs_clarification: "需要补充信息", failed: "失败", digest_done: "简报已生成", crashed: "异常终止",
  };

  async function api(path, opts = {}) {
    const init = { headers: { "Content-Type": "application/json" }, ...opts };
    if (opts.body && typeof opts.body !== "string") init.body = JSON.stringify(opts.body);
    if (opts.form) { delete init.headers; init.body = opts.form; }
    const res = await fetch(path, init);
    if (!res.ok) {
      let msg = `${res.status} ${res.statusText}`;
      try { msg = (await res.json()).detail || msg; } catch (_) { /* 非 JSON 错误体 */ }
      throw new Error(msg);
    }
    return res.json();
  }

  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };
  let toastTimer = null;
  const toast = (msg) => {  // 不用 alert：它会卡住整个页面
    const hint = $("hint");
    clearTimeout(toastTimer);
    hint.textContent = msg;
    hint.classList.add("err");
    toastTimer = setTimeout(() => { hint.textContent = "Ctrl + Enter 发送"; hint.classList.remove("err"); }, 6000);
  };

  const relTime = (ts) => {
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 60) return "刚刚";
    if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
    return new Date(ts * 1000).toLocaleDateString("zh-CN");
  };

  // ---------- 左栏 ----------
  async function refreshList() {
    let rows;
    try { rows = await api("/api/threads"); } catch (_) { return; }
    const list = $("thread-list");
    list.textContent = "";
    if (!rows.length) list.appendChild(el("div", "list-empty", "还没有会话，在右侧输入需求开始。"));
    for (const r of rows) {
      const item = el("div", "thread-item" + (r.thread === state.current ? " active" : ""));
      item.appendChild(el("div", "t", r.title));
      const sub = el("div", "s");
      const label = r.busy ? "运行中" : (r.gate ? (GATE[r.gate] || r.gate) : (STATUS[r.status] || r.status));
      const kind = r.busy ? "" : (r.gate ? "gate" : r.status);
      sub.appendChild(el("span", "pill " + kind, label));
      sub.appendChild(el("span", "", relTime(r.updated_at)));
      item.appendChild(sub);
      item.onclick = () => openThread(r.thread);
      list.appendChild(item);
    }
  }

  async function openThread(id) {
    state.current = id;
    state.lastKey = "";
    await refreshDetail(true);
    refreshList();
  }

  // ---------- 中间：时间线 ----------
  async function refreshDetail(force) {
    if (!state.current) return;
    const d = await api(`/api/threads/${state.current}`);
    const msgs = d.messages || [];  // 线程刚建、还没落第一个检查点时还没有 messages
    const key = JSON.stringify([d.exists, d.busy, d.gate, d.status, d.step, d.error,
                                msgs.map((m) => m.role + (m.version || ""))]);
    if (force || key !== state.lastKey) {
      state.lastKey = key;
      render(d);
      refreshList();  // 状态或闸门变了，左栏标签同步
    }
  }

  function withAvatar(name, node) {
    const m = el("div", "msg");
    m.appendChild(el("div", "avatar", name));
    m.appendChild(node);
    return m;
  }

  function renderMsg(m) {
    switch (m.role) {
      case "user":
      case "human": {
        const w = el("div", `msg ${m.role}`);
        w.appendChild(el("div", "bubble", (m.role === "human" ? "" : "") + m.text));
        return w;
      }
      case "step": return withAvatar("工具", el("div", "step", m.text));
      case "system": return el("div", `notice ${m.kind || ""}`, m.text);
      case "brief": return withAvatar("总结员", briefCard(m.brief));
      case "draft": return withAvatar("编写员", draftCard(m));
      case "digest": return withAvatar("总结员", card("收件箱简报", m.text));
      case "gate_draft": return withAvatar("闸门", gateDraft(m));
      case "gate_send": return withAvatar("闸门", gateSend(m));
      case "final": {
        const ok = m.status === "sent" || m.status === "digest_done";
        return el("div", `notice ${ok ? "ok" : "warn"}`, m.text);
      }
      default: return withAvatar("", el("div", "card", JSON.stringify(m)));
    }
  }

  const card = (title, text, extra) => {
    const c = el("div", "card");
    c.appendChild(el("h4", "", title));
    c.appendChild(el("div", "body", text));
    if (extra) c.appendChild(extra);
    return c;
  };

  function briefCard(b) {
    const c = el("div", "card");
    c.appendChild(el("h4", "", "总结员 · Brief（交给编写员的要点）"));
    const rec = b.recipient || {};
    const meta = [`收件人：${rec.to || "（未确定）"}${rec.confidence === "inferred" ? "（推断）" : ""}`,
      `主题建议：${b.subject || "—"}`, `风格：${b.style || "—"}`];
    c.appendChild(el("div", "meta", meta.join("\n")));
    if (b.must_include && b.must_include.length) {
      c.appendChild(el("div", "", "必写要点："));
      const ul = el("ul", "tight");
      b.must_include.forEach((p) => ul.appendChild(el("li", "", p)));
      c.appendChild(ul);
    }
    if (b.facts && b.facts.length) {
      c.appendChild(el("div", "", "来自材料的事实："));
      const ul = el("ul", "tight");
      b.facts.forEach((f) => ul.appendChild(el("li", "", `${f.point}  [来源：${f.source}]`)));
      c.appendChild(ul);
    }
    if (b.missing_info && b.missing_info.length) c.appendChild(el("div", "meta", `缺失：${b.missing_info.join("；")}`));
    const more = el("details", "brief-more");
    more.appendChild(el("summary", "", "完整 JSON"));
    more.appendChild(el("pre", "", JSON.stringify(b, null, 2)));
    c.appendChild(more);
    return c;
  }

  function draftCard(m) {
    const c = card(`编写员 · 草稿 v${m.version}`, m.text);
    c.insertBefore(el("div", "meta", m.head), c.children[1]);
    return c;
  }

  async function submitDecision(action, comment, gateEl, label) {
    gateEl.querySelectorAll("button, textarea").forEach((n) => { n.disabled = true; });
    try {
      await api(`/api/threads/${state.current}/decision`, { method: "POST", body: { action, comment } });
      const done = el("div", "done", `已提交：${label}`);
      gateEl.querySelector(".actions").replaceWith(done);
      await refreshDetail(true);
      refreshList();  // 左栏的状态标签立刻跟着变
    } catch (e) {
      toast(`提交失败：${e.message}`);
      gateEl.querySelectorAll("button, textarea").forEach((n) => { n.disabled = false; });
    }
  }

  function gateActions(gate, items) {
    const actions = el("div", "actions");
    items.forEach(({ label, cls, action, commentOf }) => {
      const b = el("button", `btn ${cls || ""}`, label);
      b.onclick = () => submitDecision(action, commentOf ? commentOf() : "", gate, label);
      actions.appendChild(b);
    });
    return actions;
  }

  function gateDraft(m) {
    const g = el("div", "gate");
    const d = m.draft || {};
    g.appendChild(el("h4", "", "① 草稿审核 — 发送前请先过目"));
    g.appendChild(el("div", "sub", `收件人：${d.to}　主题：${d.subject}　附件：${(d.attachments || []).length ? d.attachments.map((a) => a.split(/[\\/]/).pop()).join("、") : "无"}`));
    g.appendChild(el("div", "preview", d.body || ""));
    const ta = el("textarea");
    ta.placeholder = "修改意见（选填）：写明要改什么，编写员会带着意见重写";
    g.appendChild(ta);
    g.appendChild(gateActions(g, [
      { label: "放弃", cls: "danger", action: "abort" },
      { label: "按意见修改", action: "revise", commentOf: () => ta.value.trim() },
      { label: "草稿通过，进入发送确认", cls: "primary", action: "send" },
    ]));
    return g;
  }

  function gateSend(m) {
    const g = el("div", "gate send");
    g.appendChild(el("h4", "", "② 发送确认 — 即将调用发送工具"));
    g.appendChild(el("div", "sub", "下面是结构化参数（不是模型写的摘要）。确认后才会真正发出。"));
    const pre = el("pre", "params", JSON.stringify({ ...m.params, body: `${m.params.body.length} 字（见上方草稿）` }, null, 2));
    g.appendChild(pre);
    const ta = el("textarea");
    ta.placeholder = "驳回意见：写明原因，流程会退回编写员重写";
    g.appendChild(ta);
    g.appendChild(gateActions(g, [
      { label: "放弃", cls: "danger", action: "abort" },
      { label: "驳回并退回重写", action: "reject", commentOf: () => ta.value.trim() },
      { label: "确认发送", cls: "primary", action: "approve" },
    ]));
    return g;
  }

  function render(d) {
    const stream = $("stream");
    stream.textContent = "";
    const col = el("div", "col");
    (d.messages || []).forEach((m) => col.appendChild(renderMsg(m)));
    if (d.busy) {
      const run = el("div", "step");
      run.appendChild(el("span", "spinner"));
      run.appendChild(el("span", "", "运行中，每一步都会落检查点…"));
      col.appendChild(withAvatar("", run));
    }
    if (d.error) col.appendChild(el("div", "notice warn", `运行异常：${d.error}`));
    if (!(d.messages || []).length && !d.busy) col.appendChild(el("div", "notice", "等待开始…"));
    stream.appendChild(col);
    const title = (d.messages || []).find((m) => m.role === "user");
    $("thread-title").textContent = title ? title.text.split("\n")[0].slice(0, 60) : "新的邮件";
    $("thread-meta").textContent = d.exists
      ? `第 ${Math.max(d.step, 0)} 步 · 下一步：${d.next.length ? d.next.join(", ") : (d.gate ? "等待你的决定" : "已结束")} · 上一步：${d.last_actor} · 轮次 ${d.rounds}`
      : "";
    stream.scrollTop = stream.scrollHeight;
  }

  // ---------- 输入框 ----------
  function renderChips() {
    const box = $("chips");
    box.textContent = "";
    state.attach.forEach((a, i) => {
      const chip = el("span", "chip");
      chip.appendChild(el("span", "", a.name));
      const lab = el("label");
      const cb = el("input");
      cb.type = "checkbox";
      cb.checked = a.send;
      cb.title = "随邮件发送";
      cb.onchange = () => { a.send = cb.checked; };
      lab.appendChild(cb);
      lab.appendChild(el("span", "", "随信发送"));
      chip.appendChild(lab);
      const x = el("button", "", "×");
      x.title = "移除";
      x.onclick = () => { state.attach.splice(i, 1); renderChips(); };
      chip.appendChild(x);
      box.appendChild(chip);
    });
  }

  async function uploadFiles(files) {
    if (!files.length) return;
    const form = new FormData();
    for (const f of files) form.append("files", f);
    try {
      const r = await api("/api/upload", { method: "POST", form });
      r.files.forEach((f) => state.attach.push({ path: f.path, name: f.name, send: state.intent === "draft" }));
      renderChips();
    } catch (e) {
      toast(`上传失败：${e.message}`);
    }
  }

  async function sendRequest() {
    if (state.sending) return;
    const text = $("text").value.trim();
    if (state.intent === "draft" && !text) { $("text").focus(); return; }
    state.sending = true;
    $("send").disabled = true;
    try {
      const body = {
        intent: state.intent, text, to: $("to").value.trim(), style: $("style").value.trim(),
        files: state.attach.map((a) => a.path), attach: state.attach.filter((a) => a.send).map((a) => a.path),
        days: 7, limit: 20, points: [],
      };
      const r = await api("/api/threads", { method: "POST", body });
      $("text").value = "";
      state.attach = [];
      renderChips();
      await openThread(r.thread);
    } catch (e) {
      toast(`提交失败：${e.message}`);
    } finally {
      state.sending = false;
      $("send").disabled = false;
    }
  }

  // ---------- 轮询 ----------
  setInterval(() => { if (state.current) refreshDetail(false).catch(() => {}); }, 1200);
  setInterval(refreshList, 5000);

  function bind() {
    $("new-thread").onclick = () => {
      state.current = null;
      const col = el("div", "col");
      col.appendChild(card("新的邮件", "在下方输入需求开始。总结员读材料、编写员起草；草稿和发送都要经过你确认。"));
      $("stream").textContent = "";
      $("stream").appendChild(col);
      $("thread-title").textContent = "新的邮件";
      $("thread-meta").textContent = "";
      refreshList();
      $("text").focus();
    };
    $("send").onclick = sendRequest;
    $("text").addEventListener("keydown", (e) => {
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); sendRequest(); }
    });
    $("file").onchange = (e) => { uploadFiles([...e.target.files]); e.target.value = ""; };
    document.querySelectorAll("#intent-seg button").forEach((b) => {
      b.onclick = () => {
        state.intent = b.dataset.intent;
        document.querySelectorAll("#intent-seg button").forEach((x) => x.classList.toggle("on", x === b));
        $("draft-row").style.display = state.intent === "digest" ? "none" : "";
        $("send").textContent = state.intent === "digest" ? "生成总结" : "发送需求";
        $("text").placeholder = state.intent === "digest"
          ? "直接点击生成，会读取最近的收件箱并归纳成简报"
          : "描述你的需求，例如：根据报价单给客户写一封报价说明邮件，说明总价和交付周期，附件带上报价单";
      };
    });
  }

  async function start() {
    bind();
    try {
      const c = await api("/api/config");
      $("env-badge").textContent = `${c.llm_mode === "mock" ? "离线桩" : c.model} · ${c.mail_mode === "imap" ? "真实邮箱" : "样例邮箱"} · ${c.mail_send_mode === "smtp" ? "真实发送" : "不外发"}`;
    } catch (_) { $("env-badge").textContent = "无法连接后端"; }
    await refreshList();
  }

  start();
})();
