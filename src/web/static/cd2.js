(() => {
  const App = window.DedupApp;
  const { $, $$, esc, fmtBytes, toast, api } = App;

  function syncMoveDefaults(st, prevSession) {
    const sess = st.session;
    if (!sess) {
      st.deletePendingPaths.clear();
      st.deleteLibraryIds.clear();
      st.movePendingPaths.clear();
      return;
    }
    const validPending = new Set((sess.all_pending || []).map((x) => x.full_path));
    const validLibIds = new Set(
      (sess.duplicate_groups || []).flatMap((g) => (g.library_records || []).map((r) => r.id))
    );

    for (const p of Array.from(st.deletePendingPaths)) {
      if (!validPending.has(p)) st.deletePendingPaths.delete(p);
    }
    for (const id of Array.from(st.deleteLibraryIds)) {
      if (!validLibIds.has(id)) st.deleteLibraryIds.delete(id);
    }
    for (const p of Array.from(st.movePendingPaths)) {
      if (!validPending.has(p)) st.movePendingPaths.delete(p);
    }

    const prevNew = new Set((prevSession?.new_items || []).map((x) => x.full_path));
    const isFreshScan = !prevSession || prevSession.session_id !== sess.session_id;
    for (const item of sess.new_items || []) {
      if (isFreshScan || !prevNew.has(item.full_path)) {
        if (!st.deletePendingPaths.has(item.full_path)) {
          st.movePendingPaths.add(item.full_path);
        }
      }
    }
    // Never keep a file marked for both delete and move
    for (const p of st.deletePendingPaths) {
      st.movePendingPaths.delete(p);
    }
  }

  function applySmartDuplicateSelection(st, strategy) {
    const sess = st.session;
    if (!sess) return;
    st.deletePendingPaths.clear();
    st.deleteLibraryIds.clear();
    if (strategy === "clear") return;

    for (const grp of sess.duplicate_groups || []) {
      if (grp.is_possible_multipart && (strategy === "best_tag" || strategy === "largest")) {
        continue;
      }
      const pending = grp.pending_items || [];
      const library = grp.library_records || [];
      if (!pending.length || !library.length) continue;

      if (strategy === "delete_pending") {
        pending.forEach((p) => st.deletePendingPaths.add(p.full_path));
      } else if (strategy === "delete_library") {
        library.forEach((r) => st.deleteLibraryIds.add(r.id));
      } else if (strategy === "best_tag" || strategy === "largest") {
        const candidates = [
          ...pending.map((p) => ({
            side: "pending",
            key: p.full_path,
            score: Number(p.tag_score || 0),
            size: Number(p.file_size || 0),
          })),
          ...library.map((r) => ({
            side: "library",
            key: r.id,
            score: Number(r.tag_score || 0),
            size: Number(r.file_size || 0),
          })),
        ];
        candidates.sort((a, b) => {
          if (strategy === "best_tag") {
            if (b.score !== a.score) return b.score - a.score;
            if (b.size !== a.size) return b.size - a.size;
            return a.side === "library" ? -1 : 1;
          }
          if (b.size !== a.size) return b.size - a.size;
          if (b.score !== a.score) return b.score - a.score;
          return a.side === "library" ? -1 : 1;
        });
        const keep = candidates[0];
        for (const c of candidates.slice(1)) {
          if (c.side === "pending") st.deletePendingPaths.add(c.key);
          else st.deleteLibraryIds.add(c.key);
        }
        if (keep.side === "pending") st.deletePendingPaths.delete(keep.key);
        else st.deleteLibraryIds.delete(keep.key);
      }
    }

    for (const p of st.deletePendingPaths) {
      st.movePendingPaths.delete(p);
    }
  }

  function openCd2DirPicker(initialPath, onSelect) {
    let current = initialPath || "/";
    const loadDir = async (targetPath, bodyEl) => {
      const q = `?path=${encodeURIComponent(targetPath || "/")}`;
      const data = await api(`/api/cd2/browse${q}`);
      current = data.current || "/";
      $("#cd2BrowseCur", bodyEl).textContent = current;
      $("#cd2BrowseUp", bodyEl).disabled = !data.parent;
      $("#cd2BrowseUp", bodyEl).onclick = () => loadDir(data.parent || "/", bodyEl);
      $("#cd2BrowseList", bodyEl).innerHTML =
        (data.dirs || [])
          .map((d) => `<button type="button" class="menu-item" data-dir="${esc(d.path)}">📁 ${esc(d.name)}</button>`)
          .join("") || `<div class="empty-box" style="padding:16px">无子目录（当前文件 ${data.file_count || 0} 个）</div>`;
      $$("[data-dir]", bodyEl).forEach((btn) => {
        btn.onclick = () => loadDir(btn.dataset.dir, bodyEl);
      });
    };

    App.openModal({
      title: "选择网盘目录",
      bodyHtml: `
        <div class="toolbar">
          <button id="cd2BrowseUp" class="btn btn-sm" type="button">上级</button>
          <span id="cd2BrowseCur" style="font-family:var(--font-mono);font-size:12px;word-break:break-all"></span>
        </div>
        <div id="cd2BrowseList" style="max-height:280px;overflow-y:auto;border:1px solid var(--border-default);border-radius:6px;padding:4px"></div>
      `,
      footHtml: `<button class="btn" id="cd2BrowseCancel" type="button">取消</button><button class="btn btn-primary" id="cd2BrowseOk" type="button">选定此目录</button>`,
      onOpen: async (bodyEl) => {
        $("#cd2BrowseCancel").onclick = App.closeModal;
        $("#cd2BrowseOk").onclick = () => {
          onSelect(current);
          App.closeModal();
        };
        try {
          await loadDir(current, bodyEl);
        } catch (err) {
          toast(err.message, "error");
        }
      },
    });
  }

  App.views.cd2 = () => {
    const st = App.state.cd2;
    const cfg = st.config || App.state.bootstrap?.cd2 || {
      has_url: false,
      has_token: false,
      pending_dir: "",
      library_dir: "",
      library_synced_at: "",
      missing_path_count: 0,
      total_records: 0,
    };

    const sess = st.session;
    const totalDeleteCount = st.deletePendingPaths.size + st.deleteLibraryIds.size;
    const totalMoveCount = st.movePendingPaths.size;

    const metaPills = [];
    if (st.connStatus?.connected) {
      metaPills.push(`<span class="pill pill-success">已连通 ${st.connStatus.latency_ms}ms</span>`);
    }
    if (cfg.missing_path_count > 0) {
      metaPills.push(`<span class="pill pill-warning">缺路径 ${cfg.missing_path_count} 条</span>`);
    } else if (cfg.total_records > 0) {
      metaPills.push(`<span class="pill pill-muted">路径完整</span>`);
    }
    if (st.afterDeleteNotice) {
      metaPills.push(`<span class="pill pill-accent">${esc(st.afterDeleteNotice)}</span>`);
    }

    App.setHeader(
      "网盘入库",
      metaPills.join(""),
      `<button id="cd2ToggleCfgBtn" class="btn" type="button">${st.configExpanded ? "收起配置" : "连接配置"}</button>`
    );

    const urlPlaceholder = cfg.has_url ? "已保存" : "输入 CloudDrive2 地址";
    const tokenPlaceholder = cfg.has_token ? "已保存" : "输入 API Token";

    const cfgSectionHtml = st.configExpanded
      ? `
        <div class="card" style="display:flex;flex-direction:column;gap:12px">
          <div class="cd2-config-grid">
            <div class="cd2-field">
              <label for="cd2Url">CloudDrive2 地址</label>
              <input id="cd2Url" type="password" class="input" placeholder="${esc(urlPlaceholder)}" value="" autocomplete="off" />
            </div>
            <div class="cd2-field">
              <label for="cd2Token">API Token</label>
              <input id="cd2Token" type="password" class="input" placeholder="${esc(tokenPlaceholder)}" value="" autocomplete="off" />
            </div>
            <div class="cd2-field">
              <label for="cd2PendingDir">待入库路径</label>
              <div class="cd2-input-row">
                <input id="cd2PendingDir" class="input" placeholder="/115open/本地上传/av" value="${esc(cfg.pending_dir)}" />
                <button id="cd2PickPendingBtn" class="btn btn-sm" type="button" title="浏览目录">…</button>
              </div>
            </div>
            <div class="cd2-field">
              <label for="cd2LibraryDir">媒体库路径</label>
              <div class="cd2-input-row">
                <input id="cd2LibraryDir" class="input" placeholder="/115open/embymedia/xjj" value="${esc(cfg.library_dir)}" />
                <button id="cd2PickLibraryBtn" class="btn btn-sm" type="button" title="浏览目录">…</button>
              </div>
            </div>
          </div>
          <div class="toolbar">
            <button id="cd2TestBtn" class="btn" type="button">测试连接</button>
            <button id="cd2SaveCfgBtn" class="btn btn-primary" type="button">保存配置</button>
            <div style="flex:1"></div>
            ${cfg.library_synced_at ? `<span class="pill pill-muted">上次同步 ${esc(cfg.library_synced_at)}</span>` : ""}
            <button id="cd2BackfillBtn" class="btn" type="button" ${cfg.missing_path_count <= 0 ? "disabled" : ""}>补全空路径 (${cfg.missing_path_count || 0})</button>
            <button id="cd2SyncLibBtn" class="btn" type="button">同步一次媒体库</button>
          </div>
        </div>
      `
      : "";

    const stepBarHtml = `
      <div class="toolbar">
        <button id="cd2ScanBtn" class="btn btn-primary" type="button">${sess ? "刷新待入库" : "扫描待入库"}</button>
        <label class="toolbar" style="gap:4px;cursor:pointer">
          <input id="cd2ForceRefresh" type="checkbox" ${st.forceRefresh ? "checked" : ""} />
          <span>强制刷新</span>
        </label>
        <div style="flex:1"></div>
        <button id="cd2DeleteBtn" class="btn btn-danger" type="button" ${totalDeleteCount === 0 ? "disabled" : ""}>删除所选 (${totalDeleteCount})</button>
        <button id="cd2MoveBtn" class="btn btn-primary" type="button" ${!sess || totalMoveCount === 0 ? "disabled" : ""}>一键入库 (${totalMoveCount})</button>
      </div>
    `;

    let bodyHtml = "";
    if (!sess) {
      bodyHtml = `<div class="card"><div class="empty-box">配置完成后点击「扫描待入库」</div></div>`;
    } else {
      const s = sess.summary || {};
      const tabs = [
        ["duplicates", `库内重复 (${s.duplicate_group_count || 0})`],
        ["new", `全新待入库 (${s.new_count || 0})`],
        ["batch_dup", `待入库重复 (${s.batch_duplicate_group_count || 0})`],
        ["unrec", `未识别 (${s.unrecognized_count || 0})`],
      ];

      let contentHtml = "";
      if (st.tab === "duplicates") {
        const groups = sess.duplicate_groups || [];
        const dupToolbar = `
          <div class="toolbar">
            <div class="dropdown">
              <button id="cd2SmartBtn" class="btn btn-sm" type="button">批量预选 ▾</button>
              <div id="cd2SmartMenu" class="dropdown-menu align-left hidden">
                <button class="menu-item" type="button" data-cd2-strat="best_tag">保留高画质/字幕</button>
                <button class="menu-item" type="button" data-cd2-strat="largest">保留较大文件</button>
                <button class="menu-item" type="button" data-cd2-strat="delete_pending">全部删待入库</button>
                <button class="menu-item" type="button" data-cd2-strat="delete_library">全部删库中旧版</button>
                <div class="menu-divider"></div>
                <button class="menu-item" type="button" data-cd2-strat="clear">清空勾选</button>
              </div>
            </div>
            <span class="pill pill-muted">勾选即标记删除</span>
          </div>
        `;
        if (!groups.length) {
          contentHtml = `${dupToolbar}<div class="card"><div class="empty-box">无库内重复项</div></div>`;
        } else {
          contentHtml = `
            ${dupToolbar}
            <div class="cd2-group-list">
              ${groups
                .map((g) => {
                  const pRows = (g.pending_items || [])
                    .map((p) => {
                      const marked = st.deletePendingPaths.has(p.full_path);
                      return `
                        <label class="cd2-item-row ${marked ? "marked-delete" : ""}">
                          <input type="checkbox" class="cd2-del-pending" data-path="${esc(p.full_path)}" ${marked ? "checked" : ""} />
                          <div class="cd2-item-body">
                            <div class="cd2-item-name" title="${esc(p.full_path)}">${esc(p.file_name)}</div>
                            <div class="cd2-item-meta">
                              <span>${fmtBytes(p.file_size)}</span>
                              ${p.tags_str ? `<span class="pill pill-accent">${esc(p.tags_str)}</span>` : ""}
                              ${p.part ? `<span class="pill pill-muted">${esc(p.part)}</span>` : ""}
                              ${marked ? `<span class="pill pill-danger">待删除</span>` : `<span class="pill pill-success">保留</span>`}
                            </div>
                          </div>
                        </label>
                      `;
                    })
                    .join("");

                  const lRows = (g.library_records || [])
                    .map((r) => {
                      const marked = st.deleteLibraryIds.has(r.id);
                      return `
                        <label class="cd2-item-row ${marked ? "marked-delete" : ""}">
                          <input type="checkbox" class="cd2-del-lib" data-id="${r.id}" ${marked ? "checked" : ""} />
                          <div class="cd2-item-body">
                            <div class="cd2-item-name" title="${esc(r.cd2_path || r.file_name)}">${esc(r.file_name)}</div>
                            <div class="cd2-item-meta">
                              <span>${fmtBytes(r.file_size)}</span>
                              ${r.tags_str ? `<span class="pill pill-accent">${esc(r.tags_str)}</span>` : ""}
                              ${r.part ? `<span class="pill pill-muted">${esc(r.part)}</span>` : ""}
                              ${!r.path_stored ? `<span class="pill pill-warning">推导路径</span>` : ""}
                              ${marked ? `<span class="pill pill-danger">待删除</span>` : `<span class="pill pill-success">保留</span>`}
                            </div>
                          </div>
                        </label>
                      `;
                    })
                    .join("");

                  return `
                    <div class="cd2-group-card">
                      <div class="cd2-group-head">
                        <div class="toolbar" style="gap:6px">
                          <span class="code-text">${esc(g.canonical_code)}</span>
                          <button type="button" class="copy-inline copy-visible" data-copy-code="${esc(g.canonical_code)}">复制</button>
                          ${g.is_possible_multipart ? `<span class="pill pill-accent">疑似分集</span>` : ""}
                        </div>
                        <div class="toolbar" style="gap:6px">
                          <button type="button" class="btn btn-sm cd2-keep-new" data-code="${esc(g.canonical_code)}">留新版</button>
                          <button type="button" class="btn btn-sm cd2-keep-old" data-code="${esc(g.canonical_code)}">留旧版</button>
                          <button type="button" class="btn btn-sm btn-ghost cd2-keep-both" data-code="${esc(g.canonical_code)}">都不删</button>
                        </div>
                      </div>
                      <div class="cd2-compare-grid">
                        <div class="cd2-side">
                          <div class="cd2-side-title"><span>待入库 (${(g.pending_items || []).length})</span></div>
                          ${pRows}
                        </div>
                        <div class="cd2-side">
                          <div class="cd2-side-title"><span>媒体库 (${(g.library_records || []).length})</span></div>
                          ${lRows}
                        </div>
                      </div>
                    </div>
                  `;
                })
                .join("")}
            </div>
          `;
        }
      } else if (st.tab === "new") {
        const items = sess.new_items || [];
        if (!items.length) {
          contentHtml = `<div class="card"><div class="empty-box">暂无全新待入库文件</div></div>`;
        } else {
          const allChecked = items.every((it) => st.movePendingPaths.has(it.full_path));
          contentHtml = `
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th style="width:36px"><input id="cd2MoveAllNew" type="checkbox" ${allChecked ? "checked" : ""} title="全选入库" /></th>
                    <th>标准编码</th>
                    <th>标签</th>
                    <th>文件名</th>
                    <th style="width:90px">大小</th>
                    <th style="width:70px">删待入库</th>
                  </tr>
                </thead>
                <tbody>
                  ${items
                    .map((it) => {
                      const moveOn = st.movePendingPaths.has(it.full_path);
                      const delOn = st.deletePendingPaths.has(it.full_path);
                      return `
                        <tr>
                          <td><input type="checkbox" class="cd2-move-chk" data-path="${esc(it.full_path)}" ${moveOn ? "checked" : ""} /></td>
                          <td><span class="code-text">${esc(it.canonical_code)}</span></td>
                          <td>${esc(it.tags_str)}</td>
                          <td title="${esc(it.full_path)}">${esc(it.file_name)}</td>
                          <td>${fmtBytes(it.file_size)}</td>
                          <td><input type="checkbox" class="cd2-del-pending" data-path="${esc(it.full_path)}" ${delOn ? "checked" : ""} /></td>
                        </tr>
                      `;
                    })
                    .join("")}
                </tbody>
              </table>
            </div>
          `;
        }
      } else if (st.tab === "batch_dup") {
        const groups = sess.batch_duplicate_groups || [];
        if (!groups.length) {
          contentHtml = `<div class="card"><div class="empty-box">待入库目录内无重复项</div></div>`;
        } else {
          contentHtml = `
            <div class="cd2-group-list">
              ${groups
                .map(
                  (g) => `
                  <div class="cd2-group-card">
                    <div class="cd2-group-head">
                      <div class="toolbar" style="gap:6px">
                        <span class="code-text">${esc(g.canonical_code)}</span>
                        <span class="pill pill-warning">${(g.pending_items || []).length} 个</span>
                        ${g.is_possible_multipart ? `<span class="pill pill-accent">疑似分集</span>` : ""}
                      </div>
                    </div>
                    <div class="cd2-side">
                      ${(g.pending_items || [])
                        .map((p) => {
                          const marked = st.deletePendingPaths.has(p.full_path);
                          const moveOn = st.movePendingPaths.has(p.full_path);
                          return `
                            <div class="cd2-item-row ${marked ? "marked-delete" : ""}">
                              <label class="toolbar" style="gap:4px;cursor:pointer">
                                <input type="checkbox" class="cd2-del-pending" data-path="${esc(p.full_path)}" ${marked ? "checked" : ""} />
                                <span>删</span>
                              </label>
                              <label class="toolbar" style="gap:4px;cursor:pointer">
                                <input type="checkbox" class="cd2-move-chk" data-path="${esc(p.full_path)}" ${moveOn ? "checked" : ""} />
                                <span>移</span>
                              </label>
                              <div class="cd2-item-body">
                                <div class="cd2-item-name" title="${esc(p.full_path)}">${esc(p.file_name)}</div>
                                <div class="cd2-item-meta">
                                  <span>${fmtBytes(p.file_size)}</span>
                                  ${p.tags_str ? `<span class="pill pill-accent">${esc(p.tags_str)}</span>` : ""}
                                </div>
                              </div>
                            </div>
                          `;
                        })
                        .join("")}
                    </div>
                  </div>
                `
                )
                .join("")}
            </div>
          `;
        }
      } else {
        const items = sess.unrecognized_items || [];
        if (!items.length) {
          contentHtml = `<div class="card"><div class="empty-box">无未识别文件</div></div>`;
        } else {
          contentHtml = `
            <div class="table-wrap">
              <table class="data-table">
                <thead>
                  <tr>
                    <th style="width:64px">入库</th>
                    <th style="width:64px">删除</th>
                    <th>文件名</th>
                    <th style="width:90px">大小</th>
                  </tr>
                </thead>
                <tbody>
                  ${items
                    .map((it) => {
                      const moveOn = st.movePendingPaths.has(it.full_path);
                      const delOn = st.deletePendingPaths.has(it.full_path);
                      return `
                        <tr>
                          <td><input type="checkbox" class="cd2-move-chk" data-path="${esc(it.full_path)}" ${moveOn ? "checked" : ""} /></td>
                          <td><input type="checkbox" class="cd2-del-pending" data-path="${esc(it.full_path)}" ${delOn ? "checked" : ""} /></td>
                          <td title="${esc(it.full_path)}">${esc(it.file_name)}</td>
                          <td>${fmtBytes(it.file_size)}</td>
                        </tr>
                      `;
                    })
                    .join("")}
                </tbody>
              </table>
            </div>
          `;
        }
      }

      bodyHtml = `
        <div class="tabs">
          ${tabs
            .map(
              ([k, lbl]) =>
                `<button type="button" class="tab-btn ${st.tab === k ? "active" : ""}" data-cd2-tab="${k}">${lbl}</button>`
            )
            .join("")}
        </div>
        <div id="cd2TabBody" style="display:flex;flex-direction:column;gap:10px;flex:1;min-height:0">
          ${contentHtml}
        </div>
      `;
    }

    $("#viewContainer").innerHTML = `${cfgSectionHtml}${stepBarHtml}${bodyHtml}`;

    const readFormPayload = () => {
      if (!st.configExpanded) return {};
      const payload = {
        pending_dir: ($("#cd2PendingDir")?.value || "").trim(),
        library_dir: ($("#cd2LibraryDir")?.value || "").trim(),
      };
      const urlVal = ($("#cd2Url")?.value || "").trim();
      if (urlVal) payload.url = urlVal;
      const tok = ($("#cd2Token")?.value || "").trim();
      if (tok) payload.token = tok;
      return payload;
    };

    const saveConfigIfExpanded = async (silent = false) => {
      if (!st.configExpanded) return cfg;
      const payload = readFormPayload();
      const saved = await api("/api/cd2/config", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      st.config = saved;
      if (App.state.bootstrap) App.state.bootstrap.cd2 = saved;
      if (!silent) toast("已保存", "success");
      return saved;
    };

    $("#cd2ToggleCfgBtn").onclick = () => {
      st.configExpanded = !st.configExpanded;
      App.views.cd2();
    };

    if (st.configExpanded) {
      $("#cd2SaveCfgBtn").onclick = async () => {
        try {
          await saveConfigIfExpanded(false);
          App.views.cd2();
        } catch (err) {
          toast(err.message, "error");
        }
      };

      $("#cd2TestBtn").onclick = async () => {
        try {
          const payload = readFormPayload();
          const res = await api("/api/cd2/test", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url: payload.url || undefined, token: payload.token || undefined }),
          });
          st.connStatus = res;
          const missing = [];
          if (!res.allow_list) missing.push("列目录");
          if (!res.allow_delete) missing.push("删除");
          if (!res.allow_move) missing.push("移动");
          if (res.token_valid && missing.length) {
            toast(`已连通 ${res.latency_ms}ms，缺少权限：${missing.join("、")}`, "error");
          } else {
            toast(`已连通 ${res.latency_ms}ms`, "success");
          }
          App.views.cd2();
        } catch (err) {
          st.connStatus = null;
          toast(err.message, "error");
        }
      };

      $("#cd2PickPendingBtn").onclick = async () => {
        try {
          await saveConfigIfExpanded(true);
          openCd2DirPicker($("#cd2PendingDir").value || "/", (picked) => {
            $("#cd2PendingDir").value = picked;
          });
        } catch (err) {
          toast(err.message, "error");
        }
      };

      $("#cd2PickLibraryBtn").onclick = async () => {
        try {
          await saveConfigIfExpanded(true);
          openCd2DirPicker($("#cd2LibraryDir").value || "/", (picked) => {
            $("#cd2LibraryDir").value = picked;
          });
        } catch (err) {
          toast(err.message, "error");
        }
      };

      $("#cd2BackfillBtn").onclick = async () => {
        try {
          const saved = await saveConfigIfExpanded(true);
          if (!saved.library_dir) {
            toast("请先填写媒体库路径", "error");
            return;
          }
          if (!confirm(`按 ${saved.library_dir}/<文件名> 补全库中 ${saved.missing_path_count} 条空路径？`)) return;
          const res = await api("/api/cd2/backfill-paths", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ base_dir: saved.library_dir }),
          });
          st.config = res.cd2;
          if (App.state.bootstrap) App.state.bootstrap.cd2 = res.cd2;
          toast(`已补全 ${res.updated} 条路径`, "success");
          if (st.session) {
            const refreshed = await api(`/api/cd2/session?session_id=${encodeURIComponent(st.session.session_id)}`);
            if (refreshed.session) st.session = refreshed.session;
          }
          App.views.cd2();
        } catch (err) {
          toast(err.message, "error");
        }
      };

      $("#cd2SyncLibBtn").onclick = async () => {
        try {
          const saved = await saveConfigIfExpanded(true);
          if (!saved.library_dir) {
            toast("请先填写媒体库路径", "error");
            return;
          }
          App.openModal({
            title: "同步一次媒体库",
            bodyHtml: `
              <div style="font-family:var(--font-mono);font-size:12px">${esc(saved.library_dir)}</div>
              <label class="toolbar" style="gap:6px;cursor:pointer">
                <input id="cd2SyncImpMissing" type="checkbox" />
                <span>同时将总库缺失的文件写入总库</span>
              </label>
              <label class="toolbar" style="gap:6px;cursor:pointer">
                <input id="cd2SyncForce" type="checkbox" />
                <span>强制刷新网盘目录缓存</span>
              </label>
            `,
            footHtml: `<button class="btn" id="cd2SyncCancel" type="button">取消</button><button class="btn btn-primary" id="cd2SyncRun" type="button">开始同步</button>`,
            onOpen: () => {
              $("#cd2SyncCancel").onclick = App.closeModal;
              $("#cd2SyncRun").onclick = async () => {
                const btn = $("#cd2SyncRun");
                btn.disabled = true;
                btn.textContent = "同步中...";
                try {
                  const res = await api("/api/cd2/sync-library", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                      library_dir: saved.library_dir,
                      import_missing: $("#cd2SyncImpMissing").checked,
                      force_refresh: $("#cd2SyncForce").checked,
                    }),
                  });
                  st.config = res.cd2;
                  App.closeModal();
                  toast(`已更新 ${res.updated_paths} 条路径，新增 ${res.imported_new} 条`, "success");
                  await App.refreshBootstrap();
                  if (st.session) {
                    const refreshed = await api(`/api/cd2/session?session_id=${encodeURIComponent(st.session.session_id)}`);
                    if (refreshed.session) st.session = refreshed.session;
                  }
                  App.views.cd2();
                } catch (err) {
                  btn.disabled = false;
                  btn.textContent = "开始同步";
                  toast(err.message, "error");
                }
              };
            },
          });
        } catch (err) {
          toast(err.message, "error");
        }
      };
    }

    $("#cd2ForceRefresh").onchange = (e) => {
      st.forceRefresh = e.target.checked;
    };

    $("#cd2ScanBtn").onclick = async () => {
      const btn = $("#cd2ScanBtn");
      btn.disabled = true;
      btn.textContent = "扫描中...";
      try {
        await saveConfigIfExpanded(true);
        const prev = st.session;
        const data = await api("/api/cd2/scan-pending", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ force_refresh: st.forceRefresh, recursive: false }),
        });
        st.session = data;
        st.config = data.cd2 || st.config;
        st.afterDeleteNotice = "";
        st.configExpanded = false;
        syncMoveDefaults(st, prev);
        if ((data.summary?.duplicate_group_count || 0) > 0) {
          st.tab = "duplicates";
        } else if ((data.summary?.new_count || 0) > 0) {
          st.tab = "new";
        }
        toast(`扫描完成：${data.summary?.remaining_pending || 0} 个文件`, "success");
        App.views.cd2();
      } catch (err) {
        toast(err.message, "error");
        App.views.cd2();
      }
    };

    $("#cd2DeleteBtn").onclick = () => {
      if (!sess || totalDeleteCount === 0) return;
      const pendingList = Array.from(st.deletePendingPaths);
      const libRecords = (sess.duplicate_groups || [])
        .flatMap((g) => g.library_records || [])
        .filter((r) => st.deleteLibraryIds.has(r.id));

      App.openModal({
        title: `确认删除 (${pendingList.length + libRecords.length})`,
        bodyHtml: `
          ${
            pendingList.length
              ? `<div><strong>待入库 (${pendingList.length})</strong></div>
                 <div class="cd2-path-list">${pendingList.map((p) => `<div>${esc(p)}</div>`).join("")}</div>`
              : ""
          }
          ${
            libRecords.length
              ? `<div><strong>媒体库 (${libRecords.length}，同时删除总库记录)</strong></div>
                 <div class="cd2-path-list">${libRecords
                   .map((r) => `<div>${esc(r.cd2_path || r.file_name)}</div>`)
                   .join("")}</div>`
              : ""
          }
        `,
        footHtml: `<button class="btn" id="cd2DelCancel" type="button">取消</button><button class="btn btn-danger" id="cd2DelConfirm" type="button">确认删除</button>`,
        onOpen: () => {
          $("#cd2DelCancel").onclick = App.closeModal;
          $("#cd2DelConfirm").onclick = async () => {
            const btn = $("#cd2DelConfirm");
            btn.disabled = true;
            btn.textContent = "删除中...";
            try {
              const prev = st.session;
              const res = await api("/api/cd2/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  session_id: sess.session_id,
                  pending_paths: pendingList,
                  library_record_ids: libRecords.map((r) => r.id),
                }),
              });
              st.session = res.session;
              st.config = res.cd2 || st.config;
              syncMoveDefaults(st, prev);
              App.closeModal();
              const pCnt = (res.deleted_pending_paths || []).length;
              const lCnt = (res.deleted_library_paths || []).length;
              if (res.errors && res.errors.length) {
                toast(`删除完成（待入库 ${pCnt} / 媒体库 ${lCnt}），${res.errors[0]}`, "error");
              } else {
                st.afterDeleteNotice = "已删除，CMS 同步后可一键入库";
                toast(`已删除 待入库 ${pCnt} / 媒体库 ${lCnt}`, "success");
              }
              await App.refreshBootstrap();
              App.views.cd2();
            } catch (err) {
              btn.disabled = false;
              btn.textContent = "确认删除";
              toast(err.message, "error");
            }
          };
        },
      });
    };

    $("#cd2MoveBtn").onclick = () => {
      if (!sess || totalMoveCount === 0) return;
      const movePaths = Array.from(st.movePendingPaths);
      App.openModal({
        title: `一键入库 (${movePaths.length})`,
        bodyHtml: `
          <div class="form-grid">
            <label>目标目录</label>
            <div style="font-family:var(--font-mono);font-size:12px;word-break:break-all">${esc(sess.library_dir || cfg.library_dir)}</div>
            <label>同名处理</label>
            <select id="cd2ConflictPolicy" class="select">
              <option value="skip" selected>跳过同名</option>
              <option value="rename">自动重命名</option>
              <option value="overwrite">覆盖目标</option>
            </select>
          </div>
          <div class="cd2-path-list">${movePaths.map((p) => `<div>${esc(p)}</div>`).join("")}</div>
        `,
        footHtml: `<button class="btn" id="cd2MoveCancel" type="button">取消</button><button class="btn btn-primary" id="cd2MoveConfirm" type="button">开始入库</button>`,
        onOpen: () => {
          $("#cd2MoveCancel").onclick = App.closeModal;
          $("#cd2MoveConfirm").onclick = async () => {
            const btn = $("#cd2MoveConfirm");
            btn.disabled = true;
            btn.textContent = "移动中...";
            try {
              const prev = st.session;
              const res = await api("/api/cd2/move", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  session_id: sess.session_id,
                  pending_paths: movePaths,
                  conflict_policy: $("#cd2ConflictPolicy").value,
                }),
              });
              st.session = res.session;
              st.config = res.cd2 || st.config;
              st.afterDeleteNotice = "";
              syncMoveDefaults(st, prev);
              App.closeModal();
              const mCnt = (res.moved_paths || []).length;
              if (res.errors && res.errors.length) {
                toast(`已移入 ${mCnt} 个，部分异常：${res.errors[0]}`, "error");
              } else {
                toast(`已移入媒体库 ${mCnt} 个并更新总库`, "success");
              }
              await App.refreshBootstrap();
              App.views.cd2();
            } catch (err) {
              btn.disabled = false;
              btn.textContent = "开始入库";
              toast(err.message, "error");
            }
          };
        },
      });
    };

    if (sess) {
      $$("[data-cd2-tab]").forEach((btn) => {
        btn.onclick = () => {
          st.tab = btn.dataset.cd2Tab;
          App.views.cd2();
        };
      });

      const tabBody = $("#cd2TabBody");
      if (tabBody) {
        if ($("#cd2SmartBtn", tabBody) && $("#cd2SmartMenu", tabBody)) {
          App.bindDropdown($("#cd2SmartBtn", tabBody), $("#cd2SmartMenu", tabBody));
          $$("[data-cd2-strat]", tabBody).forEach((b) => {
            b.onclick = () => {
              $("#cd2SmartMenu", tabBody).classList.add("hidden");
              applySmartDuplicateSelection(st, b.dataset.cd2Strat);
              App.views.cd2();
            };
          });
        }

        $$("[data-copy-code]", tabBody).forEach((btn) => {
          btn.onclick = (e) => {
            e.stopPropagation();
            App.copyText(btn.dataset.copyCode, "编码");
          };
        });

        $$(".cd2-keep-new", tabBody).forEach((btn) => {
          btn.onclick = () => {
            const grp = (sess.duplicate_groups || []).find((g) => g.canonical_code === btn.dataset.code);
            if (!grp) return;
            (grp.pending_items || []).forEach((p) => st.deletePendingPaths.delete(p.full_path));
            (grp.library_records || []).forEach((r) => st.deleteLibraryIds.add(r.id));
            App.views.cd2();
          };
        });

        $$(".cd2-keep-old", tabBody).forEach((btn) => {
          btn.onclick = () => {
            const grp = (sess.duplicate_groups || []).find((g) => g.canonical_code === btn.dataset.code);
            if (!grp) return;
            (grp.pending_items || []).forEach((p) => {
              st.deletePendingPaths.add(p.full_path);
              st.movePendingPaths.delete(p.full_path);
            });
            (grp.library_records || []).forEach((r) => st.deleteLibraryIds.delete(r.id));
            App.views.cd2();
          };
        });

        $$(".cd2-keep-both", tabBody).forEach((btn) => {
          btn.onclick = () => {
            const grp = (sess.duplicate_groups || []).find((g) => g.canonical_code === btn.dataset.code);
            if (!grp) return;
            (grp.pending_items || []).forEach((p) => st.deletePendingPaths.delete(p.full_path));
            (grp.library_records || []).forEach((r) => st.deleteLibraryIds.delete(r.id));
            App.views.cd2();
          };
        });

        $$(".cd2-del-pending", tabBody).forEach((cb) => {
          cb.onchange = () => {
            const p = cb.dataset.path;
            if (cb.checked) {
              st.deletePendingPaths.add(p);
              st.movePendingPaths.delete(p);
            } else {
              st.deletePendingPaths.delete(p);
            }
            App.views.cd2();
          };
        });

        $$(".cd2-del-lib", tabBody).forEach((cb) => {
          cb.onchange = () => {
            const id = Number(cb.dataset.id);
            if (cb.checked) st.deleteLibraryIds.add(id);
            else st.deleteLibraryIds.delete(id);
            App.views.cd2();
          };
        });

        $$(".cd2-move-chk", tabBody).forEach((cb) => {
          cb.onchange = () => {
            const p = cb.dataset.path;
            if (cb.checked) {
              st.movePendingPaths.add(p);
              st.deletePendingPaths.delete(p);
            } else {
              st.movePendingPaths.delete(p);
            }
            App.views.cd2();
          };
        });

        const moveAllNew = $("#cd2MoveAllNew", tabBody);
        if (moveAllNew) {
          moveAllNew.onchange = (e) => {
            const on = e.target.checked;
            for (const it of sess.new_items || []) {
              if (on) {
                st.movePendingPaths.add(it.full_path);
                st.deletePendingPaths.delete(it.full_path);
              } else {
                st.movePendingPaths.delete(it.full_path);
              }
            }
            App.views.cd2();
          };
        }
      }
    } else if (!st._hydrated) {
      st._hydrated = true;
      api("/api/cd2/session")
        .then((res) => {
          if (res.cd2) st.config = res.cd2;
          if (res.session) {
            st.session = res.session;
            st.configExpanded = false;
            syncMoveDefaults(st, null);
            App.views.cd2();
          }
        })
        .catch(() => {});
    }
  };
})();
