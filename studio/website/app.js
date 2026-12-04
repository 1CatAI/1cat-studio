(() => {
  const FALLBACK_RELEASE = {
    version: "0.7.1-e42b2a20b2",
    deb_version: "0.7.1+1796314232.e42b2a20b2",
    display_name: "1Cat Studio 0.7.1",
    headline: "Agent 深度对齐 DeepSeek Harness 交互 · 实时流式反馈、遥测 HUD、思考强度与项目管理",
    compatibility_note: "适配 Ubuntu 22.04 / 24.04 x86_64 · 搭配 1Cat-vLLM 1.5.5 · 升级期间运行中的模型服务零中断",
    url: "/releases/onecat-studio_0.7.1+1796314232.e42b2a20b2_amd64.deb",
    mirrors: ["http://156.226.174.161:8089/onecat/studio/onecat-studio_0.7.1+1796314232.e42b2a20b2_amd64.deb"],
    sha256: "1d2faf307a39ac4aac679366a76be4351802143c396c252bd9f11a5ab119e5b2",
    size: 188179674,
    release_date: "2026-12-03T16:14:47Z",
    runtime: {
      name: "1Cat-vLLM 1.5.5",
      version: "1.5.5",
      notes: "支持 Inkling-2-Mini Loop 架构思考强度调节、Gemma 4 原生多模态与 39 款精选 SM70 模型"
    },
    highlights: [
      {
        category: "DeepSeek Harness 交互体验旗舰升级",
        title: "流式实时反馈、底部遥测 HUD、Inkling 思考强度解锁与完整项目管理",
        items: [
          "多工作区与多会话分组管理：按目录组织项目，同一项目内支持多会话并行执行，首轮对话自动生成精简会话标题",
          "DeepSeek Harness 底部实时遥测 HUD：实时显示首字延迟（TTFT）、生成速度（tok/s）、工具调用总耗时及上下文占比",
          "解锁 Inkling-2-Mini Loop 思考强度调节：支持在 Chat 与 Agent 中自由切换关闭、低、中、高、极高思考深度",
          "基于模型架构与真实权重的 DFlash2 / MTP 推测解码自动识别，社区后训练变体开箱即用"
        ]
      }
    ]
  };

  const SHOWCASE_ITEMS = [
    {
      id: "agent",
      label: "DeepSeek Harness Agent",
      url: "1cat-studio.local:8888/agent",
      imgLight: "/assets/agent-dsh.png",
      imgDark: "/assets/agent-dsh-dark.png",
      title: "本地代码与文件任务 Agent",
      desc: "原生集成 DeepSeek Harness，按项目工作区分组、多会话并行、实时首字延迟/吞吐/工具耗时 HUD 与文件差异审阅。",
      badge: "DeepSeek Harness · 实时遥测"
    },
    {
      id: "chat",
      label: "对话与代码预览",
      url: "1cat-studio.local:8888/chat",
      imgLight: "/assets/chat-preview.png",
      title: "对话即原型：内置浏览器沙箱预览",
      desc: "左侧与本地模型流式讨论和改代码，右侧实时运行 HTML / React / Three.js / SVG 交互页面，支持多模态识图。",
      badge: "Markdown · React 沙箱"
    },
    {
      id: "models",
      label: "模型配置与加速",
      url: "1cat-studio.local:8888/models",
      imgLight: "/assets/model-config.png",
      title: "按架构与真实权重自动解锁推测解码",
      desc: "统一管理 39 款实测验证模型与多卡张量并行，自动识别 DFlash2、MTP、DSpark 加速及 32K–256K 上下文配置。",
      badge: "DFlash2 · MTP · NVFP4"
    },
    {
      id: "gpu",
      label: "GPU 实时能效",
      url: "1cat-studio.local:8888/performance",
      imgLight: "/assets/gpu-monitor.png",
      forceDark: true,
      title: "多卡显存、功率曲线与能效调优",
      desc: "0.5 秒实时采样整机及单卡功率、显存占用与温度，按需切换省电 / 均衡 / 性能档位，清晰拆分 Prefill 与 Decode 耗时。",
      badge: "4×GPU 遥测 · 功耗档位"
    },
    {
      id: "canvas",
      label: "节点创作画布",
      url: "1cat-studio.local:8888/creative/canvas",
      imgLight: "/assets/creative-canvas.png",
      title: "Z-Image 图像与 MiniMax-H3 视频节点画布",
      desc: "在无限画布上通过连线组织提示词、风格参考与生成节点，直接复用已有素材进入下一轮图片或动态分镜创作。",
      badge: "原生图像 · 视频工作流"
    }
  ];

  let activeRelease = FALLBACK_RELEASE;
  let activeDebFilename = "onecat-studio_0.7.1+1796314232.e42b2a20b2_amd64.deb";
  let activeDebHref = "/releases/" + activeDebFilename;
  let activeShowcase = SHOWCASE_ITEMS[0];
  let showcaseDark = false;
  let activeTermTab = "script";

  function formatBytes(bytes) {
    if (!bytes || isNaN(bytes)) return "180 MB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function formatDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function shortVersion(ver) {
    if (!ver) return "v0.7.1";
    const core = String(ver).split("-")[0].split("+")[0];
    return core.startsWith("v") ? core : "v" + core;
  }

  function extractFilename(url) {
    if (!url) return activeDebFilename;
    try {
      const u = new URL(url, window.location.origin);
      const seg = u.pathname.split("/").filter(Boolean).pop();
      return seg || activeDebFilename;
    } catch {
      const seg = String(url).split("/").filter(Boolean).pop();
      return seg || activeDebFilename;
    }
  }

  async function copyText(text, btn, doneLabel = "已复制") {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
    }
    if (btn) {
      const prev = btn.dataset.origHtml || btn.innerHTML;
      btn.dataset.origHtml = prev;
      btn.textContent = doneLabel;
      clearTimeout(btn._t);
      btn._t = setTimeout(() => {
        btn.innerHTML = prev;
      }, 1800);
    }
  }

  function getTerminalCommand(tab) {
    const origin = window.location.origin;
    if (tab === "script") {
      return {
        raw: `curl -fsSL ${origin}/install.sh | sudo bash`,
        html: `<span class="comment"># 自动获取最新版本、校验 SHA-256 并通过 apt 安装（Ubuntu 22.04 / 24.04）</span>\n<span class="prompt">$ </span>curl -fsSL ${origin}/install.sh | sudo bash`
      };
    }
    if (tab === "deb") {
      return {
        raw: `curl -fLO ${origin}${activeDebHref}\nsudo apt-get update && sudo apt-get install -y ./${activeDebFilename}`,
        html: `<span class="comment"># 1. 下载最新 .deb 安装包</span>\n<span class="prompt">$ </span>curl -fLO ${origin}${activeDebHref}\n\n<span class="comment"># 2. 使用 apt 安装（自动补齐系统依赖）</span>\n<span class="prompt">$ </span>sudo apt-get update && sudo apt-get install -y ./${activeDebFilename}`
      };
    }
    if (tab === "ops") {
      return {
        raw: `sudo systemctl status onecat-studio\nsudo onecat-studio authorize-gpu\njournalctl -u onecat-studio -f`,
        html: `<span class="comment"># 查看 1Cat Studio 服务状态（默认监听 :8888）</span>\n<span class="prompt">$ </span>sudo systemctl status onecat-studio\n\n<span class="comment"># 后装驱动或换卡后，在无桌面服务器一键绑定并授权 GPU 控制</span>\n<span class="prompt">$ </span>sudo onecat-studio authorize-gpu\n\n<span class="comment"># 实时查看服务日志 / 远程 SSH 端口转发</span>\n<span class="prompt">$ </span>journalctl -u onecat-studio -f\n<span class="prompt">$ </span>ssh -L 8888:127.0.0.1:8888 user@your-gpu-server`
      };
    }
    return {
      raw: `curl http://127.0.0.1:8888/v1/chat/completions \\\n  -H "Authorization: Bearer \${ONECAT_API_KEY}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"onecat-model","messages":[{"role":"user","content":"你好"}]}'`,
      html: `<span class="comment"># 在「服务」页创建 API Key 后，即可作为标准 OpenAI 接口接入任意客户端</span>\n<span class="prompt">$ </span>curl http://127.0.0.1:8888/v1/chat/completions \\\n  -H "Authorization: Bearer \${ONECAT_API_KEY}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"onecat-model","messages":[{"role":"user","content":"你好"}],"stream":true}'`
    };
  }

  function renderTerminal() {
    const pre = document.getElementById("terminal-code");
    if (!pre) return;
    pre.innerHTML = getTerminalCommand(activeTermTab).html;
    document.querySelectorAll(".term-tab").forEach((el) => {
      el.classList.toggle("active", el.dataset.term === activeTermTab);
    });
  }

  function renderRelease(rel) {
    activeRelease = rel || FALLBACK_RELEASE;
    activeDebFilename = extractFilename(activeRelease.url);
    activeDebHref = "/releases/" + activeDebFilename;
    const sv = shortVersion(activeRelease.version);
    const sizeStr = formatBytes(activeRelease.size);
    const dateStr = formatDate(activeRelease.release_date);

    document.querySelectorAll("[data-bind='version']").forEach((el) => (el.textContent = sv));
    document.querySelectorAll("[data-bind='size']").forEach((el) => (el.textContent = sizeStr));
    document.querySelectorAll("[data-bind='date']").forEach((el) => (el.textContent = dateStr));
    document.querySelectorAll("[data-bind='filename']").forEach((el) => (el.textContent = activeDebFilename));
    document.querySelectorAll("[data-bind='sha256']").forEach((el) => (el.textContent = activeRelease.sha256 || "—"));
    document.querySelectorAll("[data-bind='deb-link']").forEach((el) => {
      el.setAttribute("href", activeDebHref);
      el.setAttribute("download", activeDebFilename);
    });

    const mirrorEl = document.getElementById("mirror-download-link");
    if (mirrorEl && Array.isArray(activeRelease.mirrors) && activeRelease.mirrors.length > 0) {
      mirrorEl.setAttribute("href", activeRelease.mirrors[0]);
      mirrorEl.hidden = false;
    }

    // Changelog
    const clTitle = document.getElementById("cl-title");
    const clHeadline = document.getElementById("cl-headline");
    const clDate = document.getElementById("cl-date");
    const clBody = document.getElementById("cl-body");
    const clRuntime = document.getElementById("cl-runtime");

    if (clTitle) clTitle.textContent = activeRelease.display_name || `1Cat Studio ${sv}`;
    if (clHeadline) clHeadline.textContent = activeRelease.headline || "";
    if (clDate) clDate.textContent = `${dateStr} · ${activeRelease.deb_version || sv}`;

    if (clBody) {
      const groups = Array.isArray(activeRelease.highlights) ? activeRelease.highlights : [];
      clBody.innerHTML = groups
        .map(
          (g) => `
          <div class="changelog-group">
            <h4><span class="tag accent">${escapeHtml(g.category || "更新亮点")}</span> ${escapeHtml(g.title || "")}</h4>
            <ul class="changelog-list">
              ${(g.items || []).map((it) => `<li>${escapeHtml(it)}</li>`).join("")}
            </ul>
          </div>`
        )
        .join("");
    }

    if (clRuntime && activeRelease.runtime) {
      clRuntime.innerHTML = `<div><strong>推荐运行时：${escapeHtml(activeRelease.runtime.name || "1Cat-vLLM")}</strong> · ${escapeHtml(activeRelease.runtime.notes || "")}</div><span class="tag green">在线 OTA 零中断升级</span>`;
    }

    renderTerminal();
  }

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function renderShowcase() {
    const frame = document.getElementById("showcase-frame");
    const img = document.getElementById("showcase-img");
    const url = document.getElementById("showcase-url");
    const title = document.getElementById("showcase-title");
    const desc = document.getElementById("showcase-desc");
    const badge = document.getElementById("showcase-badge");
    const themeBtn = document.getElementById("showcase-theme-btn");

    const hasDark = Boolean(activeShowcase.imgDark);
    const useDark = activeShowcase.forceDark || (hasDark && showcaseDark);

    frame.classList.toggle("is-dark", useDark);
    img.src = hasDark && showcaseDark ? activeShowcase.imgDark : activeShowcase.imgLight;
    img.alt = activeShowcase.title;
    url.textContent = activeShowcase.url;
    title.textContent = activeShowcase.title;
    desc.textContent = activeShowcase.desc;
    badge.textContent = activeShowcase.badge;

    if (themeBtn) {
      themeBtn.hidden = !hasDark;
      themeBtn.textContent = showcaseDark ? "☀ 切换浅色界面" : "☾ 切换深色界面";
    }

    document.querySelectorAll(".showcase-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.showcase === activeShowcase.id);
    });
  }

  async function initModels() {
    const pillsWrap = document.getElementById("family-pills");
    const grid = document.getElementById("models-grid");
    const countLabel = document.getElementById("models-count-label");
    const toggleBtn = document.getElementById("models-expand-btn");
    const searchInput = document.getElementById("model-search-input");
    if (!pillsWrap || !grid) return;

    let catalog;
    try {
      const res = await fetch("/data/models.json");
      catalog = await res.json();
    } catch {
      return;
    }

    let currentFamily = "ALL";
    let query = "";
    let expanded = false;

    const families = ["ALL", ...(catalog.families || [])];
    pillsWrap.innerHTML = families
      .map((f) => {
        const cnt = f === "ALL" ? catalog.items.length : catalog.items.filter((x) => x.family === f).length;
        const label = f === "ALL" ? `全部 (${cnt})` : `${f} (${cnt})`;
        return `<button class="family-pill ${f === "ALL" ? "active" : ""}" data-family="${escapeHtml(f)}">${escapeHtml(label)}</button>`;
      })
      .join("");

    function renderModels() {
      const q = query.trim().toLowerCase();
      const filtered = catalog.items.filter((m) => {
        if (currentFamily !== "ALL" && m.family !== currentFamily) return false;
        if (!q) return true;
        return (
          m.name.toLowerCase().includes(q) ||
          m.repo_id.toLowerCase().includes(q) ||
          m.family.toLowerCase().includes(q) ||
          m.quant.toLowerCase().includes(q)
        );
      });

      const limit = expanded || q ? filtered.length : 12;
      const visible = filtered.slice(0, limit);

      grid.innerHTML = visible
        .map((m) => {
          const badges = [];
          if (m.quant) badges.push(`<span class="tag">${escapeHtml(m.quant)}</span>`);
          (m.accelerators || []).forEach((a) => {
            const label = a === "dflash" ? "DFlash2" : a === "dspark" ? "DSpark" : a.toUpperCase();
            badges.push(`<span class="tag accent">${label}</span>`);
          });
          if (m.vision) badges.push(`<span class="tag blue">多模态视觉</span>`);
          if (m.tools) badges.push(`<span class="tag green">工具调用</span>`);

          return `
            <div class="model-item">
              <div class="model-top">
                <div class="model-name">${escapeHtml(m.name)}</div>
                <span class="model-family-tag">${escapeHtml(m.family)}</span>
              </div>
              <div class="model-repo" title="${escapeHtml(m.repo_id)}">${escapeHtml(m.repo_id)}</div>
              <div class="model-badges">${badges.join("")}</div>
            </div>`;
        })
        .join("");

      if (countLabel) {
        countLabel.textContent = `显示 ${visible.length} / ${filtered.length} 款可运行验证模型（含 1 款配套草稿共 ${catalog.total_verified} 条）`;
      }
      if (toggleBtn) {
        if (filtered.length > 12 && !q) {
          toggleBtn.hidden = false;
          toggleBtn.textContent = expanded ? "收起列表" : `展开全部 ${filtered.length} 款模型`;
        } else {
          toggleBtn.hidden = true;
        }
      }
    }

    pillsWrap.addEventListener("click", (e) => {
      const btn = e.target.closest(".family-pill");
      if (!btn) return;
      currentFamily = btn.dataset.family;
      expanded = false;
      pillsWrap.querySelectorAll(".family-pill").forEach((p) => p.classList.toggle("active", p === btn));
      renderModels();
    });

    if (searchInput) {
      searchInput.addEventListener("input", () => {
        query = searchInput.value;
        renderModels();
      });
    }

    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        expanded = !expanded;
        renderModels();
      });
    }

    renderModels();
  }

  function initInteractions() {
    // Showcase tabs
    const tabWrap = document.getElementById("showcase-tabs");
    if (tabWrap) {
      tabWrap.innerHTML = SHOWCASE_ITEMS.map(
        (it) => `<button class="showcase-tab ${it.id === activeShowcase.id ? "active" : ""}" data-showcase="${it.id}">${escapeHtml(it.label)}</button>`
      ).join("");
      tabWrap.addEventListener("click", (e) => {
        const btn = e.target.closest(".showcase-tab");
        if (!btn) return;
        const found = SHOWCASE_ITEMS.find((x) => x.id === btn.dataset.showcase);
        if (found) {
          activeShowcase = found;
          renderShowcase();
        }
      });
    }

    const themeBtn = document.getElementById("showcase-theme-btn");
    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        showcaseDark = !showcaseDark;
        renderShowcase();
      });
    }

    // Terminal tabs
    document.querySelectorAll(".term-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTermTab = btn.dataset.term;
        renderTerminal();
      });
    });

    const termCopy = document.getElementById("term-copy-btn");
    if (termCopy) {
      termCopy.addEventListener("click", () => {
        copyText(getTerminalCommand(activeTermTab).raw, termCopy, "✓ 已复制命令");
      });
    }

    const heroCopy = document.getElementById("hero-copy-install");
    if (heroCopy) {
      heroCopy.addEventListener("click", () => {
        const cmd = `curl -fsSL ${window.location.origin}/install.sh | sudo bash`;
        copyText(cmd, heroCopy, "✓ 已复制一键安装命令");
      });
    }

    const shaCopy = document.getElementById("copy-sha-btn");
    if (shaCopy) {
      shaCopy.addEventListener("click", () => {
        copyText(activeRelease.sha256 || "", shaCopy, "✓ 已复制");
      });
    }

    // Scroll reveal
    const io = new IntersectionObserver(
      (entries) => {
        entries.forEach((en) => {
          if (en.isIntersecting) {
            en.target.classList.add("in");
            io.unobserve(en.target);
          }
        });
      },
      { threshold: 0.08 }
    );
    document.querySelectorAll(".reveal").forEach((el) => io.observe(el));

    renderShowcase();
    renderRelease(FALLBACK_RELEASE);
  }

  async function fetchLiveRelease() {
    try {
      const res = await fetch("/releases/latest.json?t=" + Date.now(), { cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.url) {
        renderRelease(data);
      }
    } catch {
      // Keep fallback metadata
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    initInteractions();
    fetchLiveRelease();
    initModels();
  });
})();
