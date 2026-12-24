(() => {
  const App = {
    state: {
      view: "library",
      bootstrap: null,
      authRequired: false,
      library: {
        search: "",
        filter_mode: "all",
        prefix: "",
        source_name: "",
        batch_id: null,
        sort_by: "id",
        sort_desc: true,
        page: 1,
        page_size: 100,
        selectedIds: new Set(),
        data: null,
      },
      duplicates: {
        viewMode: "flat",
        includeMultipart: true,
        search: "",
        selectedIds: new Set(),
        data: null,
      },
      importState: {
        preview: null,
        tab: "new",
        ignoreCompanion: true,
        includeMultiparts: true,
        includeDbDup: true,
        includeBatchDup: true,
        basePath: "",
        basePathTouched: false,
        lastBatch: null,
      },
      cd2: {
        config: null,
        configExpanded: true,
        connStatus: null,
        session: null,
        tab: "duplicates",
        forceRefresh: false,
        deletePendingPaths: new Set(),
        deleteLibraryIds: new Set(),
        movePendingPaths: new Set(),
        afterDeleteNotice: "",
      },
      compare: {
        mode: "db",
        dbResult: null,
        dbTab: "new",
        dbText: "",
        dbFiles: [],
        abResult: null,
        abFilter: "all",
        abSearch: "",
        abTab: "checklist",
        abSourceA: "db",
        abSourceB: "text",
        abMatchMode: "smart_code",
        abTextA: "",
        abTextB: "",
        abFilesA: [],
        abFilesB: [],
      },
      tables: {
        list: [],
        activeId: null,
        subTab: "preview",
        previewSearch: "",
        previewPage: 1,
        previewData: null,
        dedupResult: null,
        dedupTab: "cross",
        mergeResult: null,
        mergeTab: "result",
      },
      settings: {
        tab: "tester",
        rules: [],
        backups: [],
        testRows: [],
      },
    },
    views: {},
  };

  window.DedupApp = App;

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  App.$ = $;
  App.$$ = $$;

  App.esc = (val) =>
    String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");

  App.fmtBytes = (n) => {
    const v = Number(n || 0);
    if (v <= 0) return "-";
    if (v < 1024) return `${v} B`;
    if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
    if (v < 1024 * 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(2)} MB`;
    return `${(v / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  };

  App.applyTheme = (theme, { persistLocal = true, syncServer = false } = {}) => {
    const next = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", next);
    document.documentElement.classList.toggle("dark", next === "dark");
    if (persistLocal) {
      try {
        localStorage.setItem("theme", next);
      } catch (_) {}
    }
    if (App.state.bootstrap?.config) {
      App.state.bootstrap.config.theme = next;
    }
    if (syncServer) {
      App.api("/api/settings/config", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ theme: next }),
      }).catch(() => {});
    }
    return next;
  };

  App.toggleTheme = () => {
    const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    return App.applyTheme(cur === "dark" ? "light" : "dark", { persistLocal: true, syncServer: true });
  };

  App.toast = (msg, type = "info") => {
    const box = $("#toastContainer");
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => el.remove(), 2800);
  };

  App.copyText = async (text, label = "内容") => {
    const payload = String(text ?? "");
    if (!payload) {
      App.toast("无可复制内容");
      return;
    }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(payload);
        App.toast(`已复制${label}`, "success");
        return;
      }
    } catch (_) {}
    const ta = document.createElement("textarea");
    ta.value = payload;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    try {
      document.execCommand("copy");
      App.toast(`已复制${label}`, "success");
    } catch (_) {
      App.toast("复制失败", "error");
    } finally {
      ta.remove();
    }
  };

  App.formatCodes = (codes, fmt) => {
    const uniq = [...new Set(codes.map((c) => String(c || "").trim()).filter(Boolean))];
    if (fmt === "space") return uniq.join(" ");
    if (fmt === "comma") return uniq.join(", ");
    if (fmt === "regex") return uniq.join("|");
    return uniq.join("\n");
  };

  App.api = async (url, options = {}) => {
    const res = await fetch(url, options);
    if (res.status === 401) {
      App.showAuthGate(true);
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || "未登录");
    }
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.detail || `请求失败 (${res.status})`);
    }
    const ct = res.headers.get("content-type") || "";
    if (ct.includes("application/json")) return res.json();
    return res;
  };

  App.openModal = ({ title, bodyHtml, footHtml = "", onOpen = null }) => {
    $("#modalTitle").textContent = title;
    $("#modalBody").innerHTML = bodyHtml;
    $("#modalFoot").innerHTML = footHtml;
    $("#modalBackdrop").classList.remove("hidden");
    if (onOpen) onOpen($("#modalBody"), $("#modalFoot"));
  };

  App.closeModal = () => {
    $("#modalBackdrop").classList.add("hidden");
    $("#modalBody").innerHTML = "";
    $("#modalFoot").innerHTML = "";
  };

  App.showAuthGate = (show) => {
    $("#authGate").classList.toggle("hidden", !show);
  };

  App.applyBootstrap = (data) => {
    App.state.bootstrap = data;
    const cfg = data.config || {};
    let savedTheme = null;
    try {
      savedTheme = localStorage.getItem("theme");
    } catch (_) {}
    const effectiveTheme =
      savedTheme === "dark" || savedTheme === "light"
        ? savedTheme
        : cfg.theme === "dark"
          ? "dark"
          : "light";
    App.applyTheme(effectiveTheme, { persistLocal: false, syncServer: false });
    document.documentElement.setAttribute(
      "data-density",
      cfg.table_density === "compact" ? "compact" : "comfortable"
    );
    App.state.importState.ignoreCompanion = !!cfg.ignore_companion_files;
    if (data.cd2) {
      App.state.cd2.config = data.cd2;
      if (!App.state.importState.basePathTouched && !App.state.importState.basePath && data.cd2.library_dir) {
        App.state.importState.basePath = data.cd2.library_dir;
      }
      if (data.cd2.url && data.cd2.pending_dir && data.cd2.library_dir && App.state.cd2.session) {
        App.state.cd2.configExpanded = false;
      }
    }
    if (cfg.duplicates_view_mode) {
      App.state.duplicates.viewMode = cfg.duplicates_view_mode;
    }

    $("#appVersionBadge").textContent = `v${data.version || "1.0.0"}`;
    $("#dbActiveName").textContent = data.active_db?.name || "默认总库";
    const total = data.stats?.total_records || 0;
    const dupGroups = data.stats?.duplicate_groups || 0;
    $("#dbActiveCount").textContent = total;
    const bLib = $("#badgeLibrary");
    bLib.textContent = total > 9999 ? "9999+" : total;
    bLib.classList.toggle("hidden", total <= 0);
    const bDup = $("#badgeDuplicates");
    bDup.textContent = dupGroups > 9999 ? "9999+" : dupGroups;
    bDup.classList.toggle("hidden", dupGroups <= 0);

    const listEl = $("#dbList");
    listEl.innerHTML = (data.databases || [])
      .map(
        (db) => `<button class="menu-item ${db.active ? "active" : ""}" data-db-key="${App.esc(
          db.key
        )}"><span>${App.esc(db.name)}</span><span class="pill pill-muted">${App.fmtBytes(
          db.size
        )}</span></button>`
      )
      .join("");
    $$("[data-db-key]", listEl).forEach((btn) => {
      btn.addEventListener("click", async () => {
        $("#dbMenu").classList.add("hidden");
        try {
          const next = await App.api("/api/databases/switch", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key: btn.dataset.dbKey }),
          });
          App.applyBootstrap(next);
          App.toast("已切换数据库", "success");
          App.renderCurrentView();
        } catch (err) {
          App.toast(err.message, "error");
        }
      });
    });
  };

  App.refreshBootstrap = async () => {
    const data = await App.api("/api/bootstrap");
    App.applyBootstrap(data);
    return data;
  };

  App.switchView = (viewName) => {
    App.state.view = viewName;
    $$(".nav-item[data-view]").forEach((b) =>
      b.classList.toggle("active", b.dataset.view === viewName)
    );
    $(".sidebar").classList.remove("open");
    App.renderCurrentView();
  };

  App.renderCurrentView = () => {
    const fn = App.views[App.state.view];
    if (fn) fn();
  };

  App.setHeader = (title, metaHtml = "", actionsHtml = "") => {
    $("#pageTitle").textContent = title;
    $("#pageMeta").innerHTML = metaHtml;
    $("#pageActions").innerHTML = actionsHtml;
  };

  App.bindDropdown = (btn, menu) => {
    if (!btn || !menu) return;
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      $$(".dropdown-menu").forEach((m) => m !== menu && m.classList.add("hidden"));
      const willOpen = menu.classList.contains("hidden");
      menu.classList.toggle("hidden", !willOpen);
      if (!willOpen) return;

      const wrapRect = $(".main-wrap")?.getBoundingClientRect();
      const boundLeft = wrapRect ? wrapRect.left : 0;
      const boundRight = wrapRect ? wrapRect.right : window.innerWidth;
      const btnRect = btn.getBoundingClientRect();
      const menuW = menu.offsetWidth || 160;

      const preferLeft = menu.classList.contains("align-left");
      if (preferLeft) {
        if (btnRect.left + menuW > boundRight - 8 && btnRect.right - menuW >= boundLeft + 8) {
          menu.classList.remove("align-left");
        }
      } else if (btnRect.right - menuW < boundLeft + 8 && btnRect.left + menuW <= boundRight - 8) {
        menu.classList.add("align-left");
      }
    });
  };

  // ------------------------------------------------------------------
  // View 1: 数据总库
  // ------------------------------------------------------------------
  App.views.library = async () => {
    const st = App.state.library;
    const bs = App.state.bootstrap || {};
    App.setHeader(
      "数据总库",
      st.batch_id ? `<span class="pill pill-accent">批次 #${st.batch_id} <button id="clearBatchFilter" class="icon-btn" style="height:16px;min-width:16px">✕</button></span>` : "",
      `<button id="libBatchesBtn" class="btn btn-ghost">批次历史</button>
       <button id="libRefreshBtn" class="btn btn-ghost">刷新</button>
       <div class="dropdown">
         <button id="libExportBtn" class="btn btn-primary">导出 ▾</button>
         <div id="libExportMenu" class="dropdown-menu hidden">
           <button class="menu-item" data-fmt="xlsx">导出 Excel</button>
           <button class="menu-item" data-fmt="csv">导出 CSV</button>
           <button class="menu-item" data-fmt="txt">导出编码清单</button>
         </div>
       </div>`
    );

    const container = $("#viewContainer");
    const prefixes = bs.prefixes || [];
    const sources = bs.sources || [];
    container.innerHTML = `
      <div class="toolbar">
        <input id="libSearch" class="input" style="flex:1;min-width:180px" placeholder="搜索..." value="${App.esc(st.search)}" />
        <div class="segmented" id="libFilterSeg">
          ${[
            ["all", "全部"],
            ["duplicates", "仅重复"],
            ["unique", "仅唯一"],
            ["multipart", "分集"],
          ]
            .map(
              ([k, lbl]) =>
                `<button class="seg-btn ${st.filter_mode === k ? "active" : ""}" data-filter="${k}">${lbl}</button>`
            )
            .join("")}
        </div>
        <select id="libPrefixSel" class="select">
          <option value="">全部前缀</option>
          ${prefixes.map((p) => `<option value="${App.esc(p)}" ${st.prefix === p ? "selected" : ""}>${App.esc(p)}</option>`).join("")}
        </select>
        <select id="libSourceSel" class="select" style="max-width:160px">
          <option value="">全部来源</option>
          ${sources.map((s) => `<option value="${App.esc(s)}" ${st.source_name === s ? "selected" : ""}>${App.esc(s)}</option>`).join("")}
        </select>
        <div class="dropdown">
          <button id="libCopyBtn" class="btn">复制编码 ▾</button>
          <div id="libCopyMenu" class="dropdown-menu hidden">
            <button class="menu-item" data-copy-fmt="lines">按行复制</button>
            <button class="menu-item" data-copy-fmt="space">空格分隔</button>
            <button class="menu-item" data-copy-fmt="comma">逗号分隔</button>
            <button class="menu-item" data-copy-fmt="regex">正则 OR</button>
          </div>
        </div>
        <button id="libDeleteSelBtn" class="btn btn-danger hidden">删除所选</button>
      </div>
      <div id="libTableWrap" class="table-wrap"></div>
      <div id="libPager" class="pagination"></div>
    `;

    const buildQuery = () => {
      const p = new URLSearchParams();
      if (st.search) p.set("search", st.search);
      p.set("filter_mode", st.filter_mode);
      if (st.prefix) p.set("prefix", st.prefix);
      if (st.source_name) p.set("source_name", st.source_name);
      if (st.batch_id) p.set("batch_id", String(st.batch_id));
      p.set("sort_by", st.sort_by);
      p.set("sort_desc", String(st.sort_desc));
      p.set("page", String(st.page));
      p.set("page_size", String(st.page_size));
      return p;
    };

    const loadRecords = async () => {
      const wrap = $("#libTableWrap");
      try {
        const res = await App.api(`/api/library/records?${buildQuery().toString()}`);
        st.data = res;
        if (App.state.bootstrap) {
          App.state.bootstrap.stats = res.stats;
          App.state.bootstrap.prefixes = res.prefixes;
          App.state.bootstrap.sources = res.sources;
          App.applyBootstrap(App.state.bootstrap);
        }
        renderTable(res);
      } catch (err) {
        wrap.innerHTML = `<div class="empty-box">${App.esc(err.message)}</div>`;
      }
    };

    const updateDelBtn = () => {
      const btn = $("#libDeleteSelBtn");
      const cnt = st.selectedIds.size;
      btn.classList.toggle("hidden", cnt === 0);
      btn.textContent = `删除所选 (${cnt})`;
    };

    const renderTable = (res) => {
      const wrap = $("#libTableWrap");
      const rows = res.records || [];
      if (!rows.length) {
        wrap.innerHTML = `<div class="empty-box">暂无数据</div>`;
        $("#libPager").innerHTML = "";
        return;
      }
      const sortArrow = (col) => (st.sort_by === col ? (st.sort_desc ? " ↓" : " ↑") : "");
      wrap.innerHTML = `
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:36px"><input id="libChkAll" type="checkbox" /></th>
              <th class="sortable" data-sort="canonical_code">标准编码${sortArrow("canonical_code")}</th>
              <th class="sortable" data-sort="duplicate_count">重复${sortArrow("duplicate_count")}</th>
              <th class="sortable" data-sort="prefix">前缀${sortArrow("prefix")}</th>
              <th>标签</th>
              <th class="sortable" data-sort="part">分集${sortArrow("part")}</th>
              <th class="sortable" data-sort="file_name">原始文件名${sortArrow("file_name")}</th>
              <th class="sortable" data-sort="source_name">来源${sortArrow("source_name")}</th>
              <th class="sortable" data-sort="file_size">大小${sortArrow("file_size")}</th>
              <th class="sortable" data-sort="created_at">入库时间${sortArrow("created_at")}</th>
              <th style="width:60px"></th>
            </tr>
          </thead>
          <tbody>
            ${rows
              .map(
                (r) => `<tr data-id="${r.id}">
                  <td><input class="lib-chk" type="checkbox" data-id="${r.id}" ${st.selectedIds.has(r.id) ? "checked" : ""} /></td>
                  <td>
                    <div class="code-cell">
                      <span class="code-text">${App.esc(r.canonical_code || "-")}</span>
                      ${r.canonical_code ? `<button class="copy-inline" data-copy-code="${App.esc(r.canonical_code)}">复制</button>` : ""}
                    </div>
                  </td>
                  <td>${r.duplicate_count > 1 ? `<span class="pill pill-warning">${r.duplicate_count}</span>` : "1"}</td>
                  <td>${App.esc(r.prefix)}</td>
                  <td>${App.esc(r.tags_str)}</td>
                  <td>${App.esc(r.part)}</td>
                  <td title="${App.esc(r.full_path || r.file_name)}">${App.esc(r.file_name || r.raw_text)}</td>
                  <td title="${App.esc(r.source_name)}">${App.esc(r.source_name)}</td>
                  <td>${App.fmtBytes(r.file_size)}</td>
                  <td>${App.esc(r.created_at)}</td>
                  <td><button class="btn btn-sm btn-ghost lib-edit-btn" data-id="${r.id}">编辑</button></td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>
      `;
      $$("th.sortable", wrap).forEach((th) => {
        th.addEventListener("click", () => {
          const col = th.dataset.sort;
          if (st.sort_by === col) st.sort_desc = !st.sort_desc;
          else {
            st.sort_by = col;
            st.sort_desc = true;
          }
          st.page = 1;
          loadRecords();
        });
      });
      $("#libChkAll", wrap).addEventListener("change", (e) => {
        const checked = e.target.checked;
        rows.forEach((r) => (checked ? st.selectedIds.add(r.id) : st.selectedIds.delete(r.id)));
        $$(".lib-chk", wrap).forEach((cb) => (cb.checked = checked));
        updateDelBtn();
      });
      $$(".lib-chk", wrap).forEach((cb) => {
        cb.addEventListener("change", () => {
          const id = Number(cb.dataset.id);
          if (cb.checked) st.selectedIds.add(id);
          else st.selectedIds.delete(id);
          updateDelBtn();
        });
      });
      $$("[data-copy-code]", wrap).forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          App.copyText(btn.dataset.copyCode, "编码");
        });
      });
      $$(".lib-edit-btn", wrap).forEach((btn) => {
        btn.addEventListener("click", () => {
          const rec = rows.find((x) => x.id === Number(btn.dataset.id));
          if (!rec) return;
          App.openModal({
            title: "编辑记录",
            bodyHtml: `
              <div class="form-grid">
                <label>标准编码</label><input id="edCode" class="input" value="${App.esc(rec.canonical_code)}" />
                <label>原始文件名</label><input id="edName" class="input" value="${App.esc(rec.file_name)}" />
                <label>文件路径</label><input id="edPath" class="input" placeholder="/115open/embymedia/xjj/..." value="${App.esc(rec.full_path)}" />
                <label>标签</label><input id="edTags" class="input" value="${App.esc(rec.tags_str)}" />
                <label>分集</label><input id="edPart" class="input" value="${App.esc(rec.part)}" />
                <label>备注</label><input id="edNote" class="input" value="${App.esc(rec.note)}" />
              </div>
            `,
            footHtml: `<button class="btn" id="edCancel">取消</button><button class="btn btn-primary" id="edSave">保存</button>`,
            onOpen: () => {
              $("#edCancel").onclick = App.closeModal;
              $("#edSave").onclick = async () => {
                try {
                  await App.api(`/api/library/records/${rec.id}`, {
                    method: "PUT",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                      canonical_code: $("#edCode").value,
                      file_name: $("#edName").value,
                      full_path: $("#edPath").value,
                      tags: $("#edTags").value,
                      part: $("#edPart").value,
                      note: $("#edNote").value,
                    }),
                  });
                  App.closeModal();
                  App.toast("已保存", "success");
                  loadRecords();
                } catch (err) {
                  App.toast(err.message, "error");
                }
              };
            },
          });
        });
      });

      $("#libPager").innerHTML = `
        <span>共 ${res.total_matching} 条 · 第 ${res.page} / ${res.total_pages} 页</span>
        <div class="toolbar">
          <button id="libPrevPage" class="btn btn-sm" ${res.page <= 1 ? "disabled" : ""}>上一页</button>
          <button id="libNextPage" class="btn btn-sm" ${res.page >= res.total_pages ? "disabled" : ""}>下一页</button>
        </div>
      `;
      $("#libPrevPage").onclick = () => {
        if (st.page > 1) {
          st.page -= 1;
          loadRecords();
        }
      };
      $("#libNextPage").onclick = () => {
        if (st.page < res.total_pages) {
          st.page += 1;
          loadRecords();
        }
      };
      updateDelBtn();
    };

    let timer = null;
    $("#libSearch").addEventListener("input", (e) => {
      st.search = e.target.value;
      st.page = 1;
      clearTimeout(timer);
      timer = setTimeout(loadRecords, 180);
    });
    $$("#libFilterSeg .seg-btn").forEach((b) => {
      b.addEventListener("click", () => {
        st.filter_mode = b.dataset.filter;
        st.page = 1;
        $$("#libFilterSeg .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
        loadRecords();
      });
    });
    $("#libPrefixSel").addEventListener("change", (e) => {
      st.prefix = e.target.value;
      st.page = 1;
      loadRecords();
    });
    $("#libSourceSel").addEventListener("change", (e) => {
      st.source_name = e.target.value;
      st.page = 1;
      loadRecords();
    });
    if ($("#clearBatchFilter")) {
      $("#clearBatchFilter").onclick = () => {
        st.batch_id = null;
        st.page = 1;
        App.views.library();
      };
    }

    App.bindDropdown($("#libCopyBtn"), $("#libCopyMenu"));
    $$("#libCopyMenu [data-copy-fmt]").forEach((b) => {
      b.onclick = async () => {
        $("#libCopyMenu").classList.add("hidden");
        try {
          let codes = [];
          if (st.selectedIds.size > 0 && st.data?.records) {
            codes = st.data.records
              .filter((r) => st.selectedIds.has(r.id) && r.canonical_code)
              .map((r) => r.canonical_code);
          } else {
            const p = buildQuery();
            p.delete("page");
            p.delete("page_size");
            const res = await App.api(`/api/library/codes?${p.toString()}`);
            codes = res.codes || [];
          }
          await App.copyText(App.formatCodes(codes, b.dataset.copyFmt), "编码");
        } catch (err) {
          App.toast(err.message, "error");
        }
      };
    });

    $("#libDeleteSelBtn").onclick = async () => {
      const ids = Array.from(st.selectedIds);
      if (!ids.length) return;
      if (!confirm(`确认删除选中的 ${ids.length} 条记录？`)) return;
      try {
        const res = await App.api("/api/library/records/delete", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids }),
        });
        st.selectedIds.clear();
        App.toast(`已删除 ${res.deleted} 条`, "success");
        loadRecords();
      } catch (err) {
        App.toast(err.message, "error");
      }
    };

    $("#libRefreshBtn").onclick = loadRecords;
    App.bindDropdown($("#libExportBtn"), $("#libExportMenu"));
    $$("#libExportMenu [data-fmt]").forEach((b) => {
      b.onclick = () => {
        $("#libExportMenu").classList.add("hidden");
        const p = buildQuery();
        p.delete("page");
        p.delete("page_size");
        p.set("fmt", b.dataset.fmt);
        window.location.href = `/api/library/export?${p.toString()}`;
      };
    });

    $("#libBatchesBtn").onclick = async () => {
      try {
        const res = await App.api("/api/library/batches");
        const batches = res.batches || [];
        App.openModal({
          title: "批次历史",
          bodyHtml: batches.length
            ? `<table class="data-table"><thead><tr><th>ID</th><th>来源</th><th>新增</th><th>时间</th><th>操作</th></tr></thead><tbody>
               ${batches
                 .map(
                   (b) => `<tr>
                     <td>#${b.id}</td>
                     <td title="${App.esc(b.source_name)}">${App.esc(b.source_name)}</td>
                     <td>${b.added_count}</td>
                     <td>${App.esc(b.created_at)}</td>
                     <td class="toolbar">
                       <button class="btn btn-sm" data-batch-filter="${b.id}">筛选</button>
                       <button class="btn btn-sm btn-danger" data-batch-undo="${b.id}">撤销</button>
                     </td>
                   </tr>`
                 )
                 .join("")}
               </tbody></table>`
            : `<div class="empty-box">暂无导入批次</div>`,
          onOpen: (body) => {
            $$("[data-batch-filter]", body).forEach((btn) => {
              btn.onclick = () => {
                st.batch_id = Number(btn.dataset.batchFilter);
                st.page = 1;
                App.closeModal();
                App.views.library();
              };
            });
            $$("[data-batch-undo]", body).forEach((btn) => {
              btn.onclick = async () => {
                const bid = Number(btn.dataset.batchUndo);
                if (!confirm(`确认撤销批次 #${bid}？`)) return;
                try {
                  const r = await App.api(`/api/library/batches/${bid}/undo`, { method: "POST" });
                  App.toast(`已撤销 ${r.deleted} 条`, "success");
                  if (st.batch_id === bid) st.batch_id = null;
                  App.closeModal();
                  await App.refreshBootstrap();
                  App.views.library();
                } catch (err) {
                  App.toast(err.message, "error");
                }
              };
            });
          },
        });
      } catch (err) {
        App.toast(err.message, "error");
      }
    };

    loadRecords();
  };

  // ------------------------------------------------------------------
  // View 2: 重复项
  // ------------------------------------------------------------------
  App.views.duplicates = async () => {
    const st = App.state.duplicates;
    App.setHeader(
      "重复项",
      "",
      `<button id="dupDeleteBtn" class="btn btn-danger" disabled>删除已选 (0)</button>
       <div class="dropdown">
         <button id="dupExportBtn" class="btn btn-primary">导出 ▾</button>
         <div id="dupExportMenu" class="dropdown-menu hidden">
           <button class="menu-item" data-fmt="xlsx">导出 Excel</button>
           <button class="menu-item" data-fmt="csv">导出 CSV</button>
         </div>
       </div>`
    );

    $("#viewContainer").innerHTML = `
      <div class="toolbar">
        <input id="dupSearch" class="input" style="flex:1;min-width:180px" placeholder="搜索..." value="${App.esc(st.search)}" />
        <div class="segmented" id="dupModeSeg">
          <button class="seg-btn ${st.viewMode === "flat" ? "active" : ""}" data-mode="flat">平铺</button>
          <button class="seg-btn ${st.viewMode === "grouped" ? "active" : ""}" data-mode="grouped">分组</button>
        </div>
        <label class="toolbar" style="gap:4px;cursor:pointer">
          <input id="dupShowMp" type="checkbox" ${st.includeMultipart ? "checked" : ""} /> <span>显示分集</span>
        </label>
        <div class="dropdown">
          <button id="dupSmartBtn" class="btn">智能勾选 ▾</button>
          <div id="dupSmartMenu" class="dropdown-menu hidden">
            <button class="menu-item" data-strat="keep_highest_tag_score">保留最高评分</button>
            <button class="menu-item" data-strat="keep_earliest">保留最早</button>
            <button class="menu-item" data-strat="keep_latest">保留最新</button>
            <button class="menu-item" data-strat="keep_longest_name">保留最长名称</button>
            <div class="menu-divider"></div>
            <button class="menu-item" data-strat="clear">清空勾选</button>
          </div>
        </div>
        <div class="dropdown">
          <button id="dupCopyBtn" class="btn" type="button">复制编码 ▾</button>
          <div id="dupCopyMenu" class="dropdown-menu hidden">
            <button class="menu-item" type="button" data-copy-fmt="lines">按行复制</button>
            <button class="menu-item" type="button" data-copy-fmt="space">空格分隔</button>
            <button class="menu-item" type="button" data-copy-fmt="comma">逗号分隔</button>
            <button class="menu-item" type="button" data-copy-fmt="regex">正则 OR</button>
            <div class="menu-divider"></div>
            <button class="menu-item" type="button" data-copy-fmt="filenames">复制文件名（按行）</button>
          </div>
        </div>
      </div>
      <div id="dupTableWrap" class="table-wrap"></div>
    `;

    const getVisibleRecords = () =>
      (st.data?.groups || []).flatMap((g) => g.records || []);

    const updateBtn = () => {
      const btn = $("#dupDeleteBtn");
      const cnt = st.selectedIds.size;
      btn.disabled = cnt === 0;
      btn.textContent = `删除已选 (${cnt})`;

      const copyBtn = $("#dupCopyBtn");
      if (copyBtn) {
        const visSel = getVisibleRecords().filter((r) => st.selectedIds.has(r.id)).length;
        copyBtn.textContent = visSel > 0 ? `复制已选 (${visSel}) ▾` : "复制编码 ▾";
      }
    };

    const render = () => {
      const wrap = $("#dupTableWrap");
      const groups = st.data?.groups || [];
      if (!groups.length) {
        wrap.innerHTML = `<div class="empty-box">暂无重复项</div>`;
        updateBtn();
        return;
      }
      const rowsHtml = [];
      for (const grp of groups) {
        if (st.viewMode === "grouped") {
          rowsHtml.push(`
            <tr style="background:var(--bg-surface-alt);font-weight:600">
              <td colspan="8">
                <div class="toolbar" style="gap:8px">
                  <span class="code-text">${App.esc(grp.canonical_code)}</span>
                  ${grp.canonical_code ? `<button type="button" class="copy-inline copy-visible" data-copy-code="${App.esc(grp.canonical_code)}" title="复制该组编码">复制</button>` : ""}
                  <span class="pill pill-warning">${grp.count} 条</span>
                  ${grp.is_possible_multipart ? `<span class="pill pill-accent">疑似分集</span>` : ""}
                </div>
              </td>
            </tr>
          `);
        }
        for (const r of grp.records) {
          const dispName = r.file_name || r.raw_text || "";
          rowsHtml.push(`
            <tr>
              <td><input class="dup-chk" type="checkbox" data-id="${r.id}" ${st.selectedIds.has(r.id) ? "checked" : ""} /></td>
              <td>
                <div class="code-cell">
                  <span class="code-text">${App.esc(r.canonical_code || "-")}</span>
                  ${r.canonical_code ? `<button type="button" class="copy-inline copy-visible" data-copy-code="${App.esc(r.canonical_code)}" title="复制编码">复制</button>` : ""}
                </div>
              </td>
              <td>${grp.count}</td>
              <td>${App.esc(r.tags_str)}</td>
              <td>${App.esc(r.part)}</td>
              <td title="${App.esc(r.full_path || dispName)}">
                <div class="code-cell">
                  <span class="cell-text-truncate">${App.esc(dispName)}</span>
                  ${dispName ? `<button type="button" class="copy-inline" data-copy-name="${App.esc(dispName)}" title="复制文件名">复制</button>` : ""}
                </div>
              </td>
              <td>${App.esc(r.source_name)}</td>
              <td><button class="btn btn-sm btn-ghost keep-only-btn" data-code="${App.esc(grp.canonical_code)}" data-keep="${r.id}">仅留此条</button></td>
            </tr>
          `);
        }
      }
      wrap.innerHTML = `
        <table class="data-table">
          <thead>
            <tr>
              <th style="width:36px"><input id="dupChkAll" type="checkbox" title="全选/取消全选" /></th>
              <th>标准编码</th>
              <th>重复数</th>
              <th>标签</th>
              <th>分集</th>
              <th>原始文件名</th>
              <th>来源</th>
              <th style="width:90px"></th>
            </tr>
          </thead>
          <tbody>${rowsHtml.join("")}</tbody>
        </table>
      `;
      const syncHeaderChk = () => {
        const hdr = $("#dupChkAll", wrap);
        if (!hdr) return;
        const recs = getVisibleRecords();
        const checkedCount = recs.filter((r) => st.selectedIds.has(r.id)).length;
        hdr.checked = recs.length > 0 && checkedCount === recs.length;
        hdr.indeterminate = checkedCount > 0 && checkedCount < recs.length;
      };
      const chkAll = $("#dupChkAll", wrap);
      if (chkAll) {
        chkAll.onchange = (e) => {
          const checked = e.target.checked;
          const recs = getVisibleRecords();
          recs.forEach((r) => (checked ? st.selectedIds.add(r.id) : st.selectedIds.delete(r.id)));
          $$(".dup-chk", wrap).forEach((cb) => (cb.checked = checked));
          syncHeaderChk();
          updateBtn();
        };
      }
      $$(".dup-chk", wrap).forEach((cb) => {
        cb.onchange = () => {
          const id = Number(cb.dataset.id);
          if (cb.checked) st.selectedIds.add(id);
          else st.selectedIds.delete(id);
          syncHeaderChk();
          updateBtn();
        };
      });
      $$("[data-copy-code]", wrap).forEach((btn) => {
        btn.onclick = (e) => {
          e.stopPropagation();
          App.copyText(btn.dataset.copyCode, "编码");
        };
      });
      $$("[data-copy-name]", wrap).forEach((btn) => {
        btn.onclick = (e) => {
          e.stopPropagation();
          App.copyText(btn.dataset.copyName, "文件名");
        };
      });
      $$(".keep-only-btn", wrap).forEach((btn) => {
        btn.onclick = () => {
          const grp = groups.find((g) => g.canonical_code === btn.dataset.code);
          if (!grp) return;
          const keepId = Number(btn.dataset.keep);
          for (const rec of grp.records) {
            if (rec.id === keepId) st.selectedIds.delete(rec.id);
            else st.selectedIds.add(rec.id);
          }
          render();
        };
      });
      syncHeaderChk();
      updateBtn();
    };

    const load = async () => {
      try {
        const p = new URLSearchParams({
          include_multipart: String(st.includeMultipart),
          search: st.search,
        });
        st.data = await App.api(`/api/duplicates?${p.toString()}`);
        render();
      } catch (err) {
        $("#dupTableWrap").innerHTML = `<div class="empty-box">${App.esc(err.message)}</div>`;
      }
    };

    let timer = null;
    $("#dupSearch").oninput = (e) => {
      st.search = e.target.value;
      clearTimeout(timer);
      timer = setTimeout(load, 180);
    };
    $$("#dupModeSeg .seg-btn").forEach((b) => {
      b.onclick = () => {
        st.viewMode = b.dataset.mode;
        $$("#dupModeSeg .seg-btn").forEach((x) => x.classList.toggle("active", x === b));
        render();
      };
    });
    $("#dupShowMp").onchange = (e) => {
      st.includeMultipart = e.target.checked;
      load();
    };

    App.bindDropdown($("#dupSmartBtn"), $("#dupSmartMenu"));
    $$("#dupSmartMenu [data-strat]").forEach((b) => {
      b.onclick = async () => {
        $("#dupSmartMenu").classList.add("hidden");
        const strat = b.dataset.strat;
        if (strat === "clear") {
          st.selectedIds.clear();
          render();
          return;
        }
        try {
          const res = await App.api("/api/duplicates/plan", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              strategy: strat,
              protect_multipart: true,
              include_multipart: st.includeMultipart,
              search: st.search,
            }),
          });
          st.selectedIds = new Set(res.delete_ids || []);
          App.toast(`已勾选 ${st.selectedIds.size} 条`, "success");
          render();
        } catch (err) {
          App.toast(err.message, "error");
        }
      };
    });

    App.bindDropdown($("#dupCopyBtn"), $("#dupCopyMenu"));
    $$("#dupCopyMenu [data-copy-fmt]").forEach((b) => {
      b.onclick = () => {
        $("#dupCopyMenu").classList.add("hidden");
        const allRecs = getVisibleRecords();
        const selRecs = allRecs.filter((r) => st.selectedIds.has(r.id));
        const targetRecs = selRecs.length > 0 ? selRecs : allRecs;
        const fmt = b.dataset.copyFmt;
        if (fmt === "filenames") {
          const names = [
            ...new Set(
              targetRecs
                .map((r) => String(r.file_name || r.raw_text || "").trim())
                .filter(Boolean)
            ),
          ];
          App.copyText(names.join("\n"), "文件名");
          return;
        }
        const codes =
          selRecs.length > 0
            ? selRecs.map((r) => r.canonical_code)
            : (st.data?.groups || []).map((g) => g.canonical_code);
        App.copyText(App.formatCodes(codes, fmt), "编码");
      };
    });

    $("#dupDeleteBtn").onclick = async () => {
      const ids = Array.from(st.selectedIds);
      if (!ids.length) return;
      if (!confirm(`确认删除选中的 ${ids.length} 条重复记录？`)) return;
      try {
        const res = await App.api("/api/duplicates/cleanup", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ delete_ids: ids }),
        });
        st.selectedIds.clear();
        App.toast(`已删除 ${res.deleted} 条`, "success");
        await App.refreshBootstrap();
        load();
      } catch (err) {
        App.toast(err.message, "error");
      }
    };

    App.bindDropdown($("#dupExportBtn"), $("#dupExportMenu"));
    $$("#dupExportMenu [data-fmt]").forEach((b) => {
      b.onclick = () => {
        $("#dupExportMenu").classList.add("hidden");
        const p = new URLSearchParams({
          fmt: b.dataset.fmt,
          include_multipart: String(st.includeMultipart),
          search: st.search,
        });
        window.location.href = `/api/duplicates/export?${p.toString()}`;
      };
    });

    load();
  };

  // ------------------------------------------------------------------
  // View 3: 批量导入
  // ------------------------------------------------------------------
  App.views.import = () => {
    const st = App.state.importState;
    const scanRoots = App.state.bootstrap?.scan_roots || [];
    App.setHeader(
      "批量导入",
      "",
      st.lastBatch
        ? `<button id="impUndoBatchBtn" class="btn btn-ghost">撤销本次入库 (#${st.lastBatch.id})</button>`
        : ""
    );

    const pv = st.preview;
    $("#viewContainer").innerHTML = `
      <div id="impDropzone" class="dropzone ${pv ? "compact" : ""}">
        <div>${pv ? `已解析：${App.esc(pv.source_name)}` : "拖入文件 (.docx / .xlsx / .csv / .tsv / .txt / .efu)"}</div>
        <div class="toolbar">
          <button id="impPickFilesBtn" class="btn btn-primary">选择文件</button>
          <button id="impPasteBtn" class="btn">粘贴文本</button>
          ${scanRoots.length ? `<button id="impFolderBtn" class="btn">服务器目录</button>` : ""}
          ${pv ? `<button id="impClearBtn" class="btn btn-ghost">清空</button>` : ""}
        </div>
        <input id="impFileInput" type="file" multiple accept=".txt,.log,.csv,.tsv,.efu,.docx,.xlsx,.xlsm" class="hidden" />
      </div>

      <div class="toolbar">
        <input id="impBasePath" class="input" style="min-width:240px;flex:0 1 320px" placeholder="路径前缀（可选，如 /115open/embymedia/xjj）" value="${App.esc(st.basePath)}" />
        <label class="toolbar" style="gap:4px;cursor:pointer"><input id="impIgnoreComp" type="checkbox" ${st.ignoreCompanion ? "checked" : ""} /> <span>忽略伴随文件</span></label>
        <label class="toolbar" style="gap:4px;cursor:pointer"><input id="impIncMp" type="checkbox" ${st.includeMultiparts ? "checked" : ""} /> <span>包含分集</span></label>
        <label class="toolbar" style="gap:4px;cursor:pointer"><input id="impIncDbDup" type="checkbox" ${st.includeDbDup ? "checked" : ""} /> <span>包含库内重复</span></label>
        <label class="toolbar" style="gap:4px;cursor:pointer"><input id="impIncBatchDup" type="checkbox" ${st.includeBatchDup ? "checked" : ""} /> <span>包含批内重复</span></label>
        <div style="flex:1"></div>
        ${pv ? `<button id="impCommitBtn" class="btn btn-primary">确认入库</button>` : ""}
      </div>

      ${pv ? `<div id="impPreviewArea" style="display:flex;flex-direction:column;gap:10px;flex:1;min-height:0"></div>` : ""}
    `;

    if ($("#impUndoBatchBtn")) {
      $("#impUndoBatchBtn").onclick = async () => {
        try {
          const r = await App.api(`/api/library/batches/${st.lastBatch.id}/undo`, { method: "POST" });
          st.lastBatch = null;
          App.toast(`已撤销 ${r.deleted} 条`, "success");
          await App.refreshBootstrap();
          App.views.import();
        } catch (err) {
          App.toast(err.message, "error");
        }
      };
    }

    const handleFiles = async (fileList) => {
      if (!fileList || !fileList.length) return;
      const fd = new FormData();
      for (const f of fileList) fd.append("files", f);
      fd.append("ignore_companion", String(st.ignoreCompanion));
      if (st.basePath.trim()) fd.append("base_path", st.basePath.trim());
      try {
        st.preview = await App.api("/api/import/preview-files", { method: "POST", body: fd });
        st.tab = "new";
        App.views.import();
      } catch (err) {
        App.toast(err.message, "error");
      }
    };

    const dz = $("#impDropzone");
    dz.ondragover = (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    };
    dz.ondragleave = () => dz.classList.remove("dragover");
    dz.ondrop = (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      handleFiles(e.dataTransfer.files);
    };

    $("#impPickFilesBtn").onclick = () => $("#impFileInput").click();
    $("#impFileInput").onchange = (e) => handleFiles(e.target.files);

    $("#impPasteBtn").onclick = () => {
      App.openModal({
        title: "粘贴文本",
        bodyHtml: `<textarea id="impPasteTxt" class="textarea" rows="10" placeholder="每行一条文本、文件名或路径"></textarea>`,
        footHtml: `<button class="btn" id="impPasteCancel">取消</button><button class="btn btn-primary" id="impPasteRun">解析预览</button>`,
        onOpen: () => {
          $("#impPasteCancel").onclick = App.closeModal;
          $("#impPasteRun").onclick = async () => {
            try {
              st.preview = await App.api("/api/import/preview-text", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  text: $("#impPasteTxt").value,
                  ignore_companion: st.ignoreCompanion,
                  base_path: st.basePath.trim(),
                }),
              });
              App.closeModal();
              st.tab = "new";
              App.views.import();
            } catch (err) {
              App.toast(err.message, "error");
            }
          };
        },
      });
    };

    if ($("#impFolderBtn")) {
      $("#impFolderBtn").onclick = () => {
        let currentPath = "";
        const loadDir = async (pathVal, bodyEl) => {
          const q = pathVal ? `?path=${encodeURIComponent(pathVal)}` : "";
          const data = await App.api(`/api/fs/browse${q}`);
          currentPath = data.current;
          $("#fsCurPath", bodyEl).textContent = currentPath || "根目录";
          $("#fsUpBtn", bodyEl).disabled = !data.parent && !currentPath;
          $("#fsUpBtn", bodyEl).onclick = () => loadDir(data.parent || "", bodyEl);
          $("#fsScanBtn", bodyEl).disabled = !currentPath;
          $("#fsDirList", bodyEl).innerHTML = (data.dirs || [])
            .map((d) => `<button class="menu-item" data-fs-dir="${App.esc(d.path)}">📁 ${App.esc(d.name)}</button>`)
            .join("") || `<div class="empty-box" style="padding:16px">无子目录（当前文件数：${data.file_count}）</div>`;
          $$("[data-fs-dir]", bodyEl).forEach((b) => {
            b.onclick = () => loadDir(b.dataset.fsDir, bodyEl);
          });
        };
        App.openModal({
          title: "选择服务器目录",
          bodyHtml: `
            <div class="toolbar">
              <button id="fsUpBtn" class="btn btn-sm">上级</button>
              <span id="fsCurPath" style="font-family:var(--font-mono);font-size:12px"></span>
            </div>
            <label class="toolbar" style="gap:4px"><input id="fsRecursive" type="checkbox" checked /> <span>递归子目录</span></label>
            <div id="fsDirList" style="max-height:260px;overflow-y:auto;border:1px solid var(--border-default);border-radius:6px;padding:4px"></div>
          `,
          footHtml: `<button class="btn" id="fsCancel">取消</button><button class="btn btn-primary" id="fsScanBtn" disabled>扫描导入</button>`,
          onOpen: async (bodyEl) => {
            $("#fsCancel").onclick = App.closeModal;
            $("#fsScanBtn").onclick = async () => {
              try {
                st.preview = await App.api("/api/import/preview-folder", {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({
                    folder_path: currentPath,
                    recursive: $("#fsRecursive").checked,
                    ignore_companion: st.ignoreCompanion,
                  }),
                });
                App.closeModal();
                st.tab = "new";
                App.views.import();
              } catch (err) {
                App.toast(err.message, "error");
              }
            };
            try {
              await loadDir("", bodyEl);
            } catch (err) {
              App.toast(err.message, "error");
            }
          },
        });
      };
    }

    if ($("#impClearBtn")) {
      $("#impClearBtn").onclick = () => {
        st.preview = null;
        App.views.import();
      };
    }
    $("#impBasePath").oninput = (e) => {
      st.basePath = e.target.value;
      st.basePathTouched = true;
    };
    $("#impIgnoreComp").onchange = (e) => (st.ignoreCompanion = e.target.checked);
    $("#impIncMp").onchange = (e) => (st.includeMultiparts = e.target.checked);
    $("#impIncDbDup").onchange = (e) => (st.includeDbDup = e.target.checked);
    $("#impIncBatchDup").onchange = (e) => (st.includeBatchDup = e.target.checked);

    if (pv) {
      const s = pv.summary;
      const area = $("#impPreviewArea");
      const tabs = [
        ["new", `新增 (${s.new_count + s.possible_multipart_count})`],
        ["db_dup", `库内重复 (${s.db_duplicate_count})`],
        ["batch_dup", `批内重复 (${s.batch_duplicate_count})`],
        ["unrec", `未识别 (${s.unrecognized_count})`],
      ];
      let rows = [];
      if (st.tab === "new") rows = [...pv.new_items, ...pv.possible_multiparts];
      else if (st.tab === "db_dup") rows = pv.db_duplicates;
      else if (st.tab === "batch_dup") rows = pv.batch_duplicates;
      else rows = pv.unrecognized;

      area.innerHTML = `
        <div class="tabs">
          ${tabs.map(([k, lbl]) => `<button class="tab-btn ${st.tab === k ? "active" : ""}" data-imp-tab="${k}">${lbl}</button>`).join("")}
        </div>
        <div class="table-wrap">
          ${
            rows.length
              ? `<table class="data-table">
                  <thead><tr>
                    <th>标准编码</th><th>标签</th><th>分集</th><th>原始文本</th><th>来源</th>
                    ${st.tab === "db_dup" ? "<th>库内已有</th>" : ""}
                    ${st.tab === "unrec" ? "<th>人工修正</th>" : ""}
                  </tr></thead>
                  <tbody>
                    ${rows
                      .slice(0, 500)
                      .map(
                        (r) => `<tr>
                          <td><span class="code-text">${App.esc(r.canonical_code || "-")}</span></td>
                          <td>${App.esc(r.tags_str)}</td>
                          <td>${App.esc(r.part)}</td>
                          <td title="${App.esc(r.raw_text)}">${App.esc(r.file_name || r.raw_text)}</td>
                          <td>${App.esc(r.source_name)}</td>
                          ${st.tab === "db_dup" ? `<td title="${App.esc(r.existing_names)}">${App.esc(r.existing_names)}</td>` : ""}
                          ${
                            st.tab === "unrec"
                              ? `<td><div class="toolbar"><input class="input fix-code-inp" data-idx="${r.index}" style="height:24px;width:130px" placeholder="输入编码" /><button class="btn btn-sm fix-code-btn" data-idx="${r.index}">确认</button></div></td>`
                              : ""
                          }
                        </tr>`
                      )
                      .join("")}
                  </tbody>
                </table>`
              : `<div class="empty-box">暂无记录</div>`
          }
        </div>
      `;

      $$("[data-imp-tab]", area).forEach((b) => {
        b.onclick = () => {
          st.tab = b.dataset.impTab;
          App.views.import();
        };
      });

      $$(".fix-code-btn", area).forEach((btn) => {
        btn.onclick = async () => {
          const idx = Number(btn.dataset.idx);
          const inp = $(`.fix-code-inp[data-idx="${idx}"]`, area);
          try {
            st.preview = await App.api(`/api/import/preview/${pv.preview_id}/fix`, {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ parsed_index: idx, canonical_code: inp.value }),
            });
            App.views.import();
          } catch (err) {
            App.toast(err.message, "error");
          }
        };
      });

      $("#impCommitBtn").onclick = async () => {
        try {
          const res = await App.api(`/api/import/preview/${pv.preview_id}/commit`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              include_multiparts: st.includeMultiparts,
              include_db_duplicates: st.includeDbDup,
              include_batch_duplicates: st.includeBatchDup,
            }),
          });
          st.lastBatch = res.batch;
          st.preview = null;
          App.toast(`已入库 ${res.added_count} 条`, "success");
          await App.refreshBootstrap();
          App.views.import();
        } catch (err) {
          App.toast(err.message, "error");
        }
      };
    }
  };
})();
