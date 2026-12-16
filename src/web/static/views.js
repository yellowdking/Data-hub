(() => {
  const App = window.DedupApp;
  const { $, $$, esc, api, toast, copyText, formatCodes, openModal, closeModal } = App;

  // ------------------------------------------------------------------
  // View 4: 查重对比
  // ------------------------------------------------------------------
  App.views.compare = () => {
    const st = App.state.compare;
    App.setHeader(
      "查重对比",
      `<div class="segmented" id="cmpModeSeg">
         <button class="seg-btn ${st.mode === "db" ? "active" : ""}" data-m="db">查当前总库</button>
         <button class="seg-btn ${st.mode === "ab" ? "active" : ""}" data-m="ab">双列表对比</button>
       </div>`
    );

    $$("#cmpModeSeg .seg-btn").forEach((b) => {
      b.onclick = () => {
        st.mode = b.dataset.m;
        App.views.compare();
      };
    });

    if (st.mode === "db") renderCompareDb();
    else renderCompareAb();
  };

  function renderCompareDb() {
    const st = App.state.compare;
    const res = st.dbResult;
    $("#viewContainer").innerHTML = `
      <div class="card">
        <div style="display:flex;flex-direction:column;gap:8px">
          <textarea id="cmpDbText" class="textarea" rows="4" placeholder="粘贴待查编码、文件名或路径">${esc(st.dbText || "")}</textarea>
          <div class="toolbar">
            <input id="cmpDbFiles" type="file" multiple accept=".txt,.log,.csv,.tsv,.efu,.docx,.xlsx,.xlsm" class="hidden" />
            <button id="cmpDbPickBtn" class="btn">选择文件</button>
            <span id="cmpDbFileLbl" style="color:var(--text-secondary);font-size:12px">${st.dbFiles.length ? `已选 ${st.dbFiles.length} 个文件` : ""}</span>
            <div style="flex:1"></div>
            <button id="cmpDbRunBtn" class="btn btn-primary">开始比对</button>
          </div>
        </div>
      </div>
      ${
        res
          ? `
        <div class="toolbar">
          <span class="pill pill-success">未入库 ${res.summary.new_count}</span>
          <span class="pill pill-muted">已存在 ${res.summary.matched_count}</span>
          <span class="pill pill-warning">未识别 ${res.summary.unrecognized_count}</span>
          <div style="flex:1"></div>
          <button id="cmpDbCopyNew" class="btn btn-sm">复制未入库</button>
          <button id="cmpDbImportNew" class="btn btn-sm btn-primary" ${res.summary.new_count === 0 ? "disabled" : ""}>一键入库</button>
          <div class="dropdown">
            <button id="cmpDbExportBtn" class="btn btn-sm">导出 ▾</button>
            <div id="cmpDbExportMenu" class="dropdown-menu hidden">
              <button class="menu-item" data-fmt="xlsx">导出 Excel</button>
              <button class="menu-item" data-fmt="csv">导出 CSV</button>
              <button class="menu-item" data-fmt="txt">导出新编码 TXT</button>
            </div>
          </div>
        </div>
        <div class="tabs">
          <button class="tab-btn ${st.dbTab === "new" ? "active" : ""}" data-t="new">未入库 (${res.summary.new_count})</button>
          <button class="tab-btn ${st.dbTab === "matched" ? "active" : ""}" data-t="matched">已存在 (${res.summary.matched_count})</button>
          <button class="tab-btn ${st.dbTab === "unrec" ? "active" : ""}" data-t="unrec">未识别 (${res.summary.unrecognized_count})</button>
        </div>
        <div id="cmpDbTableWrap" class="table-wrap"></div>
      `
          : ""
      }
    `;

    $("#cmpDbText").oninput = (e) => {
      st.dbText = e.target.value;
    };
    $("#cmpDbPickBtn").onclick = () => $("#cmpDbFiles").click();
    $("#cmpDbFiles").onchange = (e) => {
      st.dbFiles = Array.from(e.target.files || []);
      $("#cmpDbFileLbl").textContent = st.dbFiles.length ? `已选 ${st.dbFiles.length} 个文件` : "";
    };
    $("#cmpDbRunBtn").onclick = async () => {
      const fd = new FormData();
      fd.append("text", $("#cmpDbText").value);
      for (const f of st.dbFiles) fd.append("files", f);
      try {
        st.dbResult = await api("/api/compare/db", { method: "POST", body: fd });
        st.dbTab = "new";
        App.views.compare();
      } catch (err) {
        toast(err.message, "error");
      }
    };

    if (res) {
      $$("[data-t]").forEach((b) => {
        b.onclick = () => {
          st.dbTab = b.dataset.t;
          renderCompareDb();
        };
      });
      const rows =
        st.dbTab === "new"
          ? res.not_in_db
          : st.dbTab === "matched"
          ? res.matched_in_db
          : res.unrecognized;
      $("#cmpDbTableWrap").innerHTML = rows.length
        ? `<table class="data-table"><thead><tr>
             <th>标准编码</th><th>标签</th><th>原始文件名</th>
             ${st.dbTab === "matched" ? "<th>库内匹配</th>" : "<th>来源</th>"}
           </tr></thead><tbody>
             ${rows
               .slice(0, 500)
               .map(
                 (r) => `<tr>
                   <td><span class="code-text">${esc(r.canonical_code || "-")}</span></td>
                   <td>${esc(r.tags_str)}</td>
                   <td>${esc(r.file_name || r.raw_text)}</td>
                   <td>${esc(st.dbTab === "matched" ? `${r.db_count} 条 · ${r.db_names}` : r.source_name)}</td>
                 </tr>`
               )
               .join("")}
           </tbody></table>`
        : `<div class="empty-box">暂无记录</div>`;

      $("#cmpDbCopyNew").onclick = () =>
        copyText(formatCodes(res.not_in_db.map((i) => i.canonical_code), "lines"), "未入库编码");

      $("#cmpDbImportNew").onclick = async () => {
        try {
          const r = await api(`/api/compare/${res.compare_id}/import-new`, { method: "POST" });
          toast(`已入库 ${r.added_count} 条`, "success");
          await App.refreshBootstrap();
        } catch (err) {
          toast(err.message, "error");
        }
      };

      App.bindDropdown($("#cmpDbExportBtn"), $("#cmpDbExportMenu"));
      $$("#cmpDbExportMenu [data-fmt]").forEach((b) => {
        b.onclick = () => {
          $("#cmpDbExportMenu").classList.add("hidden");
          window.location.href = `/api/compare/${res.compare_id}/export?fmt=${b.dataset.fmt}&scope=new`;
        };
      });
    }
  }

  function renderCompareAb() {
    const st = App.state.compare;
    const res = st.abResult;
    const renderPane = (side, srcType, files) => `
      <div class="card" style="display:flex;flex-direction:column;gap:8px">
        <div class="toolbar" style="justify-content:space-between">
          <strong>${side === "A" ? "基准清单 A" : "目标清单 B"}</strong>
          <div class="segmented">
            ${[
              ["db", "总库"],
              ["text", "文本"],
              ["files", "文件"],
            ]
              .map(
                ([k, lbl]) =>
                  `<button class="seg-btn ${srcType === k ? "active" : ""}" data-ab-src="${side}:${k}">${lbl}</button>`
              )
              .join("")}
          </div>
        </div>
        ${
          srcType === "db"
            ? `<div style="padding:18px;text-align:center;color:var(--text-secondary)">使用当前总库</div>`
            : srcType === "files"
            ? `<div class="toolbar">
                 <input id="abFile${side}" type="file" multiple accept=".txt,.log,.csv,.tsv,.efu,.docx,.xlsx,.xlsm" class="hidden" />
                 <button id="abPick${side}" class="btn">选择文件</button>
                 <span style="color:var(--text-secondary);font-size:12px">${files.length ? `已选 ${files.length} 个` : ""}</span>
               </div>`
            : `<textarea id="abText${side}" class="textarea" rows="4" placeholder="每行一条">${esc(side === "A" ? st.abTextA || "" : st.abTextB || "")}</textarea>`
        }
      </div>
    `;

    $("#viewContainer").innerHTML = `
      <div class="split-2">
        ${renderPane("A", st.abSourceA, st.abFilesA)}
        ${renderPane("B", st.abSourceB, st.abFilesB)}
      </div>
      <div class="toolbar">
        <div class="segmented">
          <button class="seg-btn ${st.abMatchMode === "smart_code" ? "active" : ""}" data-ab-mode="smart_code">智能编码</button>
          <button class="seg-btn ${st.abMatchMode === "exact_line" ? "active" : ""}" data-ab-mode="exact_line">精确行</button>
        </div>
        <button id="abSwapBtn" class="btn">A/B 互换</button>
        <div style="flex:1"></div>
        <button id="abRunBtn" class="btn btn-primary">开始对比</button>
      </div>
      ${
        res
          ? `
        <div class="card" style="display:flex;flex-direction:column;gap:8px">
          <div class="toolbar" style="justify-content:space-between">
            <span>覆盖率 ${res.summary.coverage_rate}% · 命中 ${res.summary.hit_b_count} / ${res.summary.unique_b_count} · 缺失 ${res.summary.missing_b_count}</span>
            <div class="toolbar">
              <button id="abCopyMissingBtn" class="btn btn-sm">复制缺失</button>
              <div class="dropdown">
                <button id="abExportBtn" class="btn btn-sm btn-primary">导出报告 ▾</button>
                <div id="abExportMenu" class="dropdown-menu hidden">
                  <button class="menu-item" data-exp="xlsx:all">导出 Excel</button>
                  <button class="menu-item" data-exp="csv:missing">导出缺失 CSV</button>
                  <button class="menu-item" data-exp="txt:missing">导出缺失 TXT</button>
                </div>
              </div>
            </div>
          </div>
          <div class="progress-track"><div class="progress-fill" style="width:${res.summary.coverage_rate}%"></div></div>
        </div>
        <div class="toolbar">
          <div class="segmented">
            ${[
              ["all", "全部"],
              ["missing", `缺失 (${res.summary.missing_b_count})`],
              ["matched", `已包含 (${res.summary.hit_b_count})`],
            ]
              .map(
                ([k, lbl]) =>
                  `<button class="seg-btn ${st.abFilter === k ? "active" : ""}" data-ab-flt="${k}">${lbl}</button>`
              )
              .join("")}
          </div>
          <input id="abSearchInp" class="input" placeholder="过滤..." value="${esc(st.abSearch)}" />
        </div>
        <div id="abTableWrap" class="table-wrap"></div>
      `
          : ""
      }
    `;

    $$("[data-ab-src]").forEach((b) => {
      b.onclick = () => {
        const [side, kind] = b.dataset.abSrc.split(":");
        if (side === "A") st.abSourceA = kind;
        else st.abSourceB = kind;
        renderCompareAb();
      };
    });
    if ($("#abTextA")) $("#abTextA").oninput = (e) => (st.abTextA = e.target.value);
    if ($("#abTextB")) $("#abTextB").oninput = (e) => (st.abTextB = e.target.value);
    if ($("#abPickA")) {
      $("#abPickA").onclick = () => $("#abFileA").click();
      $("#abFileA").onchange = (e) => {
        st.abFilesA = Array.from(e.target.files || []);
        renderCompareAb();
      };
    }
    if ($("#abPickB")) {
      $("#abPickB").onclick = () => $("#abFileB").click();
      $("#abFileB").onchange = (e) => {
        st.abFilesB = Array.from(e.target.files || []);
        renderCompareAb();
      };
    }
    $$("[data-ab-mode]").forEach((b) => {
      b.onclick = () => {
        st.abMatchMode = b.dataset.abMode;
        renderCompareAb();
      };
    });
    $("#abSwapBtn").onclick = () => {
      [st.abSourceA, st.abSourceB] = [st.abSourceB, st.abSourceA];
      [st.abTextA, st.abTextB] = [st.abTextB, st.abTextA];
      [st.abFilesA, st.abFilesB] = [st.abFilesB, st.abFilesA];
      renderCompareAb();
    };
    $("#abRunBtn").onclick = async () => {
      const fd = new FormData();
      fd.append("source_a_type", st.abSourceA);
      fd.append("text_a", $("#abTextA") ? $("#abTextA").value : "");
      for (const f of st.abFilesA) fd.append("files_a", f);
      fd.append("source_b_type", st.abSourceB);
      fd.append("text_b", $("#abTextB") ? $("#abTextB").value : "");
      for (const f of st.abFilesB) fd.append("files_b", f);
      fd.append("match_mode", st.abMatchMode);
      try {
        st.abResult = await api("/api/compare/ab", { method: "POST", body: fd });
        renderCompareAb();
      } catch (err) {
        toast(err.message, "error");
      }
    };

    if (res) {
      const renderChecklist = () => {
        const q = st.abSearch.trim().toLowerCase();
        const rows = (res.checklist || []).filter((e) => {
          if (st.abFilter !== "all" && e.status !== st.abFilter) return false;
          if (!q) return true;
          return (
            e.canonical_code.toLowerCase().includes(q) ||
            e.target_text.toLowerCase().includes(q) ||
            e.matched_a_names.toLowerCase().includes(q)
          );
        });
        $("#abTableWrap").innerHTML = rows.length
          ? `<table class="data-table"><thead><tr>
               <th>#</th><th>状态</th><th>标准编码</th><th>目标文本</th><th>基准A匹配</th>
             </tr></thead><tbody>
               ${rows
                 .slice(0, 600)
                 .map(
                   (e) => `<tr>
                     <td>${e.order_index}</td>
                     <td>${e.status === "matched" ? `<span class="pill pill-success">已包含</span>` : `<span class="pill pill-danger">缺失</span>`}</td>
                     <td><span class="code-text">${esc(e.canonical_code)}</span></td>
                     <td title="${esc(e.target_text)}">${esc(e.target_text)}</td>
                     <td title="${esc(e.matched_a_names)}">${esc(e.matched_a_names || "-")}</td>
                   </tr>`
                 )
                 .join("")}
             </tbody></table>`
          : `<div class="empty-box">暂无匹配项</div>`;
      };
      renderChecklist();

      $$("[data-ab-flt]").forEach((b) => {
        b.onclick = () => {
          st.abFilter = b.dataset.abFlt;
          $$("[data-ab-flt]").forEach((x) => x.classList.toggle("active", x === b));
          renderChecklist();
        };
      });
      $("#abSearchInp").oninput = (e) => {
        st.abSearch = e.target.value;
        renderChecklist();
      };
      $("#abCopyMissingBtn").onclick = () =>
        copyText(formatCodes(res.missing_b_codes || [], "lines"), "缺失编码");
      App.bindDropdown($("#abExportBtn"), $("#abExportMenu"));
      $$("#abExportMenu [data-exp]").forEach((b) => {
        b.onclick = () => {
          $("#abExportMenu").classList.add("hidden");
          const [fmt, scope] = b.dataset.exp.split(":");
          window.location.href = `/api/compare/${res.compare_id}/export?fmt=${fmt}&scope=${scope}`;
        };
      });
    }
  }

  // ------------------------------------------------------------------
  // View 5: 多表处理
  // ------------------------------------------------------------------
  App.views.tables = async () => {
    const st = App.state.tables;
    App.setHeader(
      "多表处理",
      "",
      `<button id="tblUploadBtn" class="btn btn-primary">上传表格</button>
       <button id="tblLoadDbBtn" class="btn">载入总库</button>
       <button id="tblClearBtn" class="btn btn-ghost">清空</button>
       <input id="tblFileInp" type="file" accept=".xlsx,.xlsm,.docx,.csv,.tsv,.txt,.log" class="hidden" />`
    );

    const refreshList = async () => {
      const data = await api("/api/tables");
      st.list = data.tables || [];
      if (st.list.length && !st.list.some((t) => t.table_id === st.activeId)) {
        st.activeId = st.list[0].table_id;
      }
      if (!st.list.length) st.activeId = null;
    };
    await refreshList();

    $("#viewContainer").innerHTML = `
      <div class="studio-layout">
        <div class="studio-left card">
          <div style="font-weight:600;font-size:13px">已加载表格 (${st.list.length})</div>
          <div id="tblListBox" class="table-list"></div>
        </div>
        <div class="studio-right">
          <div class="tabs">
            <button class="tab-btn ${st.subTab === "preview" ? "active" : ""}" data-tt="preview">表格预览</button>
            <button class="tab-btn ${st.subTab === "dedup" ? "active" : ""}" data-tt="dedup">跨表查重</button>
            <button class="tab-btn ${st.subTab === "merge" ? "active" : ""}" data-tt="merge">多表合并</button>
          </div>
          <div id="tblRightPane" style="flex:1;min-height:0;display:flex;flex-direction:column;gap:10px"></div>
        </div>
      </div>
    `;

    const listBox = $("#tblListBox");
    listBox.innerHTML = st.list.length
      ? st.list
          .map(
            (t) => `<div class="table-list-item ${t.table_id === st.activeId ? "active" : ""}" data-tid="${t.table_id}">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
                <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(t.name)}</strong>
                <button class="icon-btn tbl-del-one" data-del="${t.table_id}" title="移除">✕</button>
              </div>
              <div style="font-size:11px;color:var(--text-secondary)">${t.row_count} 行 · ${t.col_count} 列</div>
            </div>`
          )
          .join("")
      : `<div class="empty-box">暂无表格</div>`;

    $$(".table-list-item", listBox).forEach((el) => {
      el.onclick = () => {
        st.activeId = el.dataset.tid;
        st.previewPage = 1;
        App.views.tables();
      };
    });
    $$(".tbl-del-one", listBox).forEach((btn) => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        await api(`/api/tables/${btn.dataset.del}`, { method: "DELETE" });
        App.views.tables();
      };
    });

    $("#tblUploadBtn").onclick = () => $("#tblFileInp").click();
    $("#tblFileInp").onchange = async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      const fd = new FormData();
      fd.append("file", f);
      try {
        const ins = await api("/api/tables/inspect", { method: "POST", body: fd });
        if (!ins.needs_options) {
          toast("已加载表格", "success");
          App.views.tables();
          return;
        }
        const isExcel = ins.ext === ".xlsx" || ins.ext === ".xlsm";
        openModal({
          title: `选择导入项 - ${ins.file_name}`,
          bodyHtml: `
            <label class="toolbar" style="gap:6px"><input id="tblHasHdr" type="checkbox" checked /> <span>首行为表头</span></label>
            <div style="max-height:220px;overflow-y:auto;display:flex;flex-direction:column;gap:4px">
              ${
                isExcel
                  ? ins.sheets
                      .map(
                        (s) => `<label class="toolbar" style="gap:6px"><input class="tbl-sheet-chk" type="checkbox" value="${esc(s)}" checked /> <span>${esc(s)}</span></label>`
                      )
                      .join("")
                  : (ins.word_tables || [])
                      .map(
                        (wt) => `<label class="toolbar" style="gap:6px"><input class="tbl-word-chk" type="checkbox" value="${wt.index}" checked /> <span>${esc(wt.label)} (${wt.rows}x${wt.cols})</span></label>`
                      )
                      .join("") +
                    `<label class="toolbar" style="gap:6px"><input id="tblWordPara" type="checkbox" ${ins.word_tables?.length ? "" : "checked"} /> <span>提取正文段落</span></label>`
              }
            </div>
          `,
          footHtml: `<button class="btn" id="tblOptCancel">取消</button><button class="btn btn-primary" id="tblOptOk">导入</button>`,
          onOpen: (body) => {
            $("#tblOptCancel").onclick = closeModal;
            $("#tblOptOk").onclick = async () => {
              const payload = {
                token: ins.token,
                has_header: $("#tblHasHdr", body).checked,
                header_row: 0,
                sheet_names: isExcel
                  ? $$(".tbl-sheet-chk:checked", body).map((x) => x.value)
                  : null,
                table_indices: !isExcel
                  ? $$(".tbl-word-chk:checked", body).map((x) => Number(x.value))
                  : null,
                include_paragraphs_as_table: !isExcel && $("#tblWordPara", body)?.checked,
              };
              try {
                await api("/api/tables/upload", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify(payload),
                });
                closeModal();
                toast("已加载表格", "success");
                App.views.tables();
              } catch (err) {
                toast(err.message, "error");
              }
            };
          },
        });
      } catch (err) {
        toast(err.message, "error");
      }
    };

    $("#tblLoadDbBtn").onclick = async () => {
      try {
        await api("/api/tables/load-db", { method: "POST" });
        toast("已载入总库", "success");
        App.views.tables();
      } catch (err) {
        toast(err.message, "error");
      }
    };
    $("#tblClearBtn").onclick = async () => {
      await api("/api/tables/clear", { method: "POST" });
      st.dedupResult = null;
      st.mergeResult = null;
      App.views.tables();
    };

    $$("[data-tt]").forEach((b) => {
      b.onclick = () => {
        st.subTab = b.dataset.tt;
        App.views.tables();
      };
    });

    const pane = $("#tblRightPane");
    if (st.subTab === "preview") {
      if (!st.activeId) {
        pane.innerHTML = `<div class="empty-box">请先上传或载入表格</div>`;
        return;
      }
      const data = await api(
        `/api/tables/${st.activeId}?search=${encodeURIComponent(st.previewSearch)}&page=${st.previewPage}&page_size=100`
      );
      const tbl = data.table;
      pane.innerHTML = `
        <div class="toolbar">
          <input id="tblPrevSearch" class="input" placeholder="搜索当前表..." value="${esc(st.previewSearch)}" />
          <button id="tblDedupSingleBtn" class="btn">单表去重</button>
          <button id="tblRenameBtn" class="btn">重命名</button>
          <span style="color:var(--text-secondary);font-size:12px">第 ${data.page}/${data.total_pages} 页 (${data.total_matching} 行)</span>
          <div style="flex:1"></div>
          <button id="tblPrevP" class="btn btn-sm" ${data.page <= 1 ? "disabled" : ""}>上一页</button>
          <button id="tblNextP" class="btn btn-sm" ${data.page >= data.total_pages ? "disabled" : ""}>下一页</button>
        </div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>#</th>${tbl.headers.map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead>
            <tbody>
              ${data.rows
                .map(
                  (r) => `<tr><td>${r.row_index}</td>${r.cells.map((c) => `<td title="${esc(c)}">${esc(c)}</td>`).join("")}</tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `;
      let tmr = null;
      $("#tblPrevSearch").oninput = (e) => {
        st.previewSearch = e.target.value;
        st.previewPage = 1;
        clearTimeout(tmr);
        tmr = setTimeout(App.views.tables, 200);
      };
      $("#tblPrevP").onclick = () => {
        st.previewPage -= 1;
        App.views.tables();
      };
      $("#tblNextP").onclick = () => {
        st.previewPage += 1;
        App.views.tables();
      };
      $("#tblRenameBtn").onclick = () => {
        const next = prompt("新表名", tbl.name);
        if (!next) return;
        api(`/api/tables/${tbl.table_id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: next }),
        }).then(() => App.views.tables());
      };
      $("#tblDedupSingleBtn").onclick = async () => {
        try {
          await api(`/api/tables/${tbl.table_id}/dedup-single`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ mode: "smart_code", keep_strategy: "first" }),
          });
          toast("已生成去重表", "success");
          App.views.tables();
        } catch (err) {
          toast(err.message, "error");
        }
      };
    } else if (st.subTab === "dedup") {
      const commonCols = st.list.length
        ? st.list[0].headers.filter((h) => st.list.every((t) => t.headers.includes(h)))
        : [];
      pane.innerHTML = `
        <div class="toolbar">
          <select id="tdMode" class="select">
            <option value="smart_code">智能编码</option>
            <option value="column_value">指定列值</option>
          </select>
          <select id="tdKeyCol" class="select">
            <option value="">自动识别列</option>
            ${commonCols.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("")}
          </select>
          <button id="tdRunBtn" class="btn btn-primary" ${st.list.length ? "" : "disabled"}>运行查重</button>
          ${
            st.dedupResult
              ? `<button id="tdExpXlsx" class="btn">导出 Excel</button>
                 <button id="tdExpDocx" class="btn">导出 Word</button>`
              : ""
          }
        </div>
        <div id="tdResultBox" style="flex:1;min-height:0;display:flex;flex-direction:column;gap:8px"></div>
      `;
      $("#tdRunBtn").onclick = async () => {
        const mode = $("#tdMode").value;
        const col = $("#tdKeyCol").value;
        try {
          st.dedupResult = await api("/api/tables/dedup", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              mode,
              key_columns: col ? { "*": [col] } : {},
            }),
          });
          App.views.tables();
        } catch (err) {
          toast(err.message, "error");
        }
      };
      if (st.dedupResult) {
        $("#tdExpXlsx").onclick = () => (window.location.href = "/api/tables/dedup/export?fmt=xlsx");
        $("#tdExpDocx").onclick = () => (window.location.href = "/api/tables/dedup/export?fmt=docx");
        const dr = st.dedupResult;
        const box = $("#tdResultBox");
        box.innerHTML = `
          <div class="tabs">
            <button class="tab-btn ${st.dedupTab === "cross" ? "active" : ""}" data-dt="cross">跨表重复 (${dr.summary.cross_group_count})</button>
            <button class="tab-btn ${st.dedupTab === "intra" ? "active" : ""}" data-dt="intra">表内重复 (${dr.summary.intra_group_count})</button>
            <button class="tab-btn ${st.dedupTab === "inter" ? "active" : ""}" data-dt="inter">共同交集 (${dr.summary.intersection_count})</button>
            <button class="tab-btn ${st.dedupTab === "unrec" ? "active" : ""}" data-dt="unrec">未识别 (${dr.summary.unrecognized_count})</button>
          </div>
          <div id="tdTableWrap" class="table-wrap"></div>
        `;
        $$("[data-dt]", box).forEach((b) => {
          b.onclick = () => {
            st.dedupTab = b.dataset.dt;
            App.views.tables();
          };
        });
        const wrap = $("#tdTableWrap", box);
        if (st.dedupTab === "cross" || st.dedupTab === "intra") {
          const groups = st.dedupTab === "cross" ? dr.cross_table_groups : dr.intra_table_groups;
          wrap.innerHTML = groups.length
            ? `<table class="data-table"><thead><tr><th>键值</th><th>行数</th><th>涉及表</th><th>行内容</th></tr></thead><tbody>
                ${groups
                  .map(
                    (g) => `<tr>
                      <td><span class="code-text">${esc(g.key_value)}</span></td>
                      <td>${g.total_rows}</td>
                      <td>${esc(g.table_names.join(", "))}</td>
                      <td>${esc(g.rows.slice(0, 3).map((r) => `${r.table_name}#${r.row_index}`).join(" | "))}</td>
                    </tr>`
                  )
                  .join("")}
               </tbody></table>`
            : `<div class="empty-box">无重复</div>`;
        } else {
          const refs = st.dedupTab === "inter" ? dr.intersection_rows : dr.unrecognized_rows;
          wrap.innerHTML = refs.length
            ? `<table class="data-table"><thead><tr><th>来源表</th><th>行号</th><th>键值</th><th>内容</th></tr></thead><tbody>
                ${refs
                  .map(
                    (r) => `<tr><td>${esc(r.table_name)}</td><td>${r.row_index}</td><td>${esc(r.key_value)}</td><td>${esc(r.row_data.join(" | "))}</td></tr>`
                  )
                  .join("")}
               </tbody></table>`
            : `<div class="empty-box">暂无记录</div>`;
        }
      }
    } else {
      pane.innerHTML = `
        <div class="toolbar">
          <select id="tmMode" class="select">
            <option value="union_dedup">合并去重</option>
            <option value="union_all">全量追加</option>
            <option value="join">主键关联</option>
          </select>
          <select id="tmKeep" class="select">
            <option value="first">保留首条</option>
            <option value="last">保留末条</option>
            <option value="most_complete">保留字段最全</option>
            <option value="highest_tag_score">保留最高评分</option>
            <option value="coalesce">字段互补融合</option>
          </select>
          <button id="tmRunBtn" class="btn btn-primary" ${st.list.length ? "" : "disabled"}>执行合并</button>
          ${
            st.mergeResult
              ? `<button id="tmImportDbBtn" class="btn">写入总库</button>
                 <div class="dropdown">
                   <button id="tmExpBtn" class="btn">导出 ▾</button>
                   <div id="tmExpMenu" class="dropdown-menu hidden">
                     <button class="menu-item" data-fmt="xlsx">Excel</button>
                     <button class="menu-item" data-fmt="docx">Word</button>
                     <button class="menu-item" data-fmt="csv">CSV</button>
                     <button class="menu-item" data-fmt="txt">TXT</button>
                   </div>
                 </div>`
              : ""
          }
        </div>
        <div id="tmResultBox" class="table-wrap"></div>
      `;
      $("#tmRunBtn").onclick = async () => {
        try {
          st.mergeResult = await api("/api/tables/merge", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              mode: $("#tmMode").value,
              keep_strategy: $("#tmKeep").value,
            }),
          });
          App.views.tables();
        } catch (err) {
          toast(err.message, "error");
        }
      };
      if (st.mergeResult) {
        $("#tmImportDbBtn").onclick = async () => {
          try {
            const r = await api("/api/tables/merge/import-db", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ skip_existing: true }),
            });
            toast(`已写入 ${r.added} 条`, "success");
            await App.refreshBootstrap();
          } catch (err) {
            toast(err.message, "error");
          }
        };
        App.bindDropdown($("#tmExpBtn"), $("#tmExpMenu"));
        $$("#tmExpMenu [data-fmt]").forEach((b) => {
          b.onclick = () => {
            $("#tmExpMenu").classList.add("hidden");
            window.location.href = `/api/tables/merge/export?fmt=${b.dataset.fmt}`;
          };
        });
        const tbl = st.mergeResult.merged_table;
        const rows = st.mergeResult.preview_rows || [];
        $("#tmResultBox").innerHTML = rows.length
          ? `<table class="data-table"><thead><tr>${tbl.headers.map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>
              ${rows.map((r) => `<tr>${r.map((c) => `<td title="${esc(c)}">${esc(c)}</td>`).join("")}</tr>`).join("")}
             </tbody></table>`
          : `<div class="empty-box">结果为空</div>`;
      }
    }
  };

  // ------------------------------------------------------------------
  // View 6: 规则设置
  // ------------------------------------------------------------------
  App.views.settings = async () => {
    const st = App.state.settings;
    const cfg = App.state.bootstrap?.config || {};
    App.setHeader("规则设置");

    $("#viewContainer").innerHTML = `
      <div class="tabs">
        <button class="tab-btn ${st.tab === "tester" ? "active" : ""}" data-st="tester">解析测试</button>
        <button class="tab-btn ${st.tab === "rules" ? "active" : ""}" data-st="rules">规则</button>
        <button class="tab-btn ${st.tab === "general" ? "active" : ""}" data-st="general">常规与备份</button>
      </div>
      <div id="settingsPane" style="flex:1;min-height:0;display:flex;flex-direction:column;gap:10px"></div>
    `;

    $$("[data-st]").forEach((b) => {
      b.onclick = () => {
        st.tab = b.dataset.st;
        App.views.settings();
      };
    });

    const pane = $("#settingsPane");
    if (st.tab === "tester") {
      pane.innerHTML = `
        <textarea id="setTestInp" class="textarea" rows="5" placeholder="输入文本测试解析"></textarea>
        <div class="toolbar"><button id="setTestRun" class="btn btn-primary">测试</button></div>
        <div id="setTestOut" class="table-wrap"></div>
      `;
      const runTest = async () => {
        const res = await api("/api/settings/test-parse", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: $("#setTestInp").value }),
        });
        st.testRows = res.rows || [];
        $("#setTestOut").innerHTML = st.testRows.length
          ? `<table class="data-table"><thead><tr><th>标准编码</th><th>前缀</th><th>标签</th><th>分集</th><th>规则</th><th>原始文本</th></tr></thead><tbody>
              ${st.testRows
                .map(
                  (r) => `<tr><td><span class="code-text">${esc(r.canonical_code || "-")}</span></td><td>${esc(r.prefix)}</td><td>${esc(r.tags_str)}</td><td>${esc(r.part)}</td><td>${esc(r.matched_rule)}</td><td>${esc(r.raw_text)}</td></tr>`
                )
                .join("")}
             </tbody></table>`
          : `<div class="empty-box">暂无结果</div>`;
      };
      $("#setTestRun").onclick = runTest;
    } else if (st.tab === "rules") {
      const data = await api("/api/settings/rules");
      st.rules = data.rules || [];
      pane.innerHTML = `
        <div class="toolbar"><button id="ruleAddBtn" class="btn btn-primary">新增规则</button></div>
        <div class="table-wrap">
          <table class="data-table">
            <thead><tr><th>启用</th><th>名称</th><th>优先级</th><th>模板</th><th>正则</th><th>操作</th></tr></thead>
            <tbody>
              ${st.rules
                .map(
                  (r) => `<tr>
                    <td><input class="rule-tgl" type="checkbox" data-id="${esc(r.id)}" ${r.enabled ? "checked" : ""} /></td>
                    <td>${esc(r.name)}</td>
                    <td>${r.priority}</td>
                    <td>${esc(r.format_template)}</td>
                    <td style="font-family:var(--font-mono)">${esc(r.pattern)}</td>
                    <td>${r.is_builtin ? "内置" : `<button class="btn btn-sm btn-danger rule-del" data-id="${esc(r.id)}">删除</button>`}</td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `;
      $$(".rule-tgl", pane).forEach((cb) => {
        cb.onchange = async () => {
          await api(`/api/settings/rules/${cb.dataset.id}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: cb.checked }),
          });
          toast("已更新", "success");
        };
      });
      $$(".rule-del", pane).forEach((b) => {
        b.onclick = async () => {
          await api(`/api/settings/rules/${b.dataset.id}`, { method: "DELETE" });
          App.views.settings();
        };
      });
      $("#ruleAddBtn").onclick = () => {
        openModal({
          title: "新增规则",
          bodyHtml: `
            <div class="form-grid">
              <label>名称</label><input id="rName" class="input" />
              <label>正则</label><input id="rPat" class="input" style="font-family:var(--font-mono)" />
              <label>模板</label><input id="rTpl" class="input" placeholder="{1}-{2}" />
              <label>优先级</label><input id="rPri" class="input" type="number" value="5" />
            </div>
          `,
          footHtml: `<button class="btn" id="rCancel">取消</button><button class="btn btn-primary" id="rSave">保存</button>`,
          onOpen: () => {
            $("#rCancel").onclick = closeModal;
            $("#rSave").onclick = async () => {
              try {
                await api("/api/settings/rules", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    name: $("#rName").value,
                    pattern: $("#rPat").value,
                    format_template: $("#rTpl").value,
                    priority: Number($("#rPri").value || 5),
                  }),
                });
                closeModal();
                toast("已保存", "success");
                App.views.settings();
              } catch (err) {
                toast(err.message, "error");
              }
            };
          },
        });
      };
    } else {
      const baks = (await api("/api/settings/backups")).backups || [];
      pane.innerHTML = `
        <div class="card form-grid">
          <label>主题</label>
          <select id="cfgTheme" class="select">
            <option value="light" ${cfg.theme === "light" ? "selected" : ""}>浅色</option>
            <option value="dark" ${cfg.theme === "dark" ? "selected" : ""}>深色</option>
          </select>
          <label>表格密度</label>
          <select id="cfgDensity" class="select">
            <option value="comfortable" ${cfg.table_density === "comfortable" ? "selected" : ""}>标准</option>
            <option value="compact" ${cfg.table_density === "compact" ? "selected" : ""}>紧凑</option>
          </select>
          <label>伴随扩展名</label>
          <input id="cfgExts" class="input" value="${esc((cfg.companion_extensions || []).join(", "))}" />
          <label>自动备份</label>
          <input id="cfgAutoBak" type="checkbox" ${cfg.auto_backup ? "checked" : ""} />
        </div>
        <div class="toolbar">
          <button id="cfgSaveBtn" class="btn btn-primary">保存设置</button>
          <button id="bakCreateBtn" class="btn">立即备份</button>
          <button id="dbClearBtn" class="btn btn-danger">清空当前库</button>
        </div>
        <div class="table-wrap">
          ${
            baks.length
              ? `<table class="data-table"><thead><tr><th>备份文件</th><th>大小</th><th>时间</th><th>操作</th></tr></thead><tbody>
                  ${baks
                    .map(
                      (b) => `<tr><td>${esc(b.name)}</td><td>${App.fmtBytes(b.size)}</td><td>${esc(b.modified_at)}</td><td><button class="btn btn-sm bak-restore" data-name="${esc(b.name)}">恢复</button></td></tr>`
                    )
                    .join("")}
                 </tbody></table>`
              : `<div class="empty-box">暂无备份</div>`
          }
        </div>
      `;
      $("#cfgSaveBtn").onclick = async () => {
        await api("/api/settings/config", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            theme: $("#cfgTheme").value,
            table_density: $("#cfgDensity").value,
            companion_extensions: $("#cfgExts").value,
            auto_backup: $("#cfgAutoBak").checked,
          }),
        });
        await App.refreshBootstrap();
        toast("已保存", "success");
      };
      $("#bakCreateBtn").onclick = async () => {
        await api("/api/settings/backups/create", { method: "POST" });
        toast("已备份", "success");
        App.views.settings();
      };
      $("#dbClearBtn").onclick = async () => {
        if (!confirm("确认清空当前数据库全部记录？")) return;
        await api("/api/library/clear", { method: "POST" });
        await App.refreshBootstrap();
        toast("已清空", "success");
      };
      $$(".bak-restore", pane).forEach((b) => {
        b.onclick = async () => {
          if (!confirm(`确认从 ${b.dataset.name} 恢复？`)) return;
          const res = await api("/api/settings/backups/restore", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ backup_name: b.dataset.name }),
          });
          App.applyBootstrap(res.bootstrap);
          toast("已恢复", "success");
          App.views.settings();
        };
      });
    }
  };

  // ------------------------------------------------------------------
  // App Initialization & Global Controls
  // ------------------------------------------------------------------
  async function init() {
    $("#modalCloseBtn").onclick = closeModal;
    $("#modalBackdrop").onclick = (e) => {
      if (e.target === $("#modalBackdrop")) closeModal();
    };
    document.addEventListener("click", () => {
      $$(".popover-menu, .dropdown-menu").forEach((m) => m.classList.add("hidden"));
    });

    $("#mobileNavBtn").onclick = () => $(".sidebar").classList.toggle("open");
    $("#dbSwitcherBtn").onclick = (e) => {
      e.stopPropagation();
      $("#dbMenu").classList.toggle("hidden");
    };

    $$("[data-db-action]").forEach((btn) => {
      btn.onclick = () => {
        $("#dbMenu").classList.add("hidden");
        const act = btn.dataset.dbAction;
        if (act === "download") {
          window.location.href = "/api/databases/download";
          return;
        }
        if (act === "upload") {
          $("#dbUploadInput").click();
          return;
        }
        if (act === "create") {
          openModal({
            title: "新建库",
            bodyHtml: `
              <div class="form-grid">
                <label>文件名</label><input id="newDbFile" class="input" placeholder="例如 work" />
                <label>显示名称</label><input id="newDbAlias" class="input" placeholder="可选" />
              </div>
            `,
            footHtml: `<button class="btn" id="ndCancel">取消</button><button class="btn btn-primary" id="ndSave">创建</button>`,
            onOpen: () => {
              $("#ndCancel").onclick = closeModal;
              $("#ndSave").onclick = async () => {
                try {
                  const res = await api("/api/databases/create", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                      name: $("#newDbFile").value,
                      display_name: $("#newDbAlias").value,
                    }),
                  });
                  closeModal();
                  App.applyBootstrap(res);
                  App.renderCurrentView();
                  toast("已创建", "success");
                } catch (err) {
                  toast(err.message, "error");
                }
              };
            },
          });
        } else if (act === "rename") {
          const cur = App.state.bootstrap?.active_db?.name || "";
          openModal({
            title: "重命名",
            bodyHtml: `<input id="rnDbName" class="input" value="${esc(cur)}" />`,
            footHtml: `<button class="btn" id="rnCancel">取消</button><button class="btn btn-primary" id="rnSave">确认</button>`,
            onOpen: () => {
              $("#rnCancel").onclick = closeModal;
              $("#rnSave").onclick = async () => {
                try {
                  const res = await api("/api/databases/rename", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ new_name: $("#rnDbName").value }),
                  });
                  closeModal();
                  App.applyBootstrap(res);
                  toast("已重命名", "success");
                } catch (err) {
                  toast(err.message, "error");
                }
              };
            },
          });
        }
      };
    });

    $("#dbUploadInput").onchange = async (e) => {
      const f = e.target.files?.[0];
      if (!f) return;
      const fd = new FormData();
      fd.append("file", f);
      try {
        const res = await api("/api/databases/upload", { method: "POST", body: fd });
        App.applyBootstrap(res);
        App.renderCurrentView();
        toast("已导入数据库", "success");
      } catch (err) {
        toast(err.message, "error");
      }
    };

    $$(".nav-item[data-view]").forEach((btn) => {
      btn.onclick = () => App.switchView(btn.dataset.view);
    });

    $("#themeToggleBtn").onclick = async () => {
      const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
      const next = cur === "dark" ? "light" : "dark";
      await api("/api/settings/config", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ theme: next }),
      });
      await App.refreshBootstrap();
    };

    $("#authPassword").onkeydown = (e) => {
      if (e.key === "Enter") $("#authSubmitBtn").click();
    };
    $("#authSubmitBtn").onclick = async () => {
      try {
        await api("/api/auth/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ password: $("#authPassword").value }),
        });
        App.showAuthGate(false);
        await App.refreshBootstrap();
        App.renderCurrentView();
      } catch (err) {
        toast(err.message, "error");
      }
    };

    $("#logoutBtn").onclick = async () => {
      await api("/api/auth/logout", { method: "POST" });
      App.showAuthGate(true);
    };

    const auth = await api("/api/auth/status");
    $("#logoutBtn").classList.toggle("hidden", !auth.required);
    if (auth.required && !auth.authenticated) {
      App.showAuthGate(true);
      return;
    }

    await App.refreshBootstrap();
    App.switchView("library");
  }

  init().catch((err) => toast(err.message, "error"));
})();
