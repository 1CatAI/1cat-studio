(() => {
  const FALLBACK_RELEASE = {
    version: "1.1.1-b42e64a851",
    deb_version: "1.1.1+1798389504.b42e64a851",
    display_name: "1Cat Studio 1.1.1",
    headline: "原生 MiniMax-H3 图/音视频全面放开 4×16GB 与 2×32GB 显卡支持 · 自动启用 --low-vram 低显存模式",
    url: "http://156.226.174.161:8089/onecat/studio/onecat-studio_1.1.1+1798389504.b42e64a851_amd64.deb",
    mirrors: ["http://155.103.158.49:8089/onecat/studio/onecat-studio_1.1.1+1798389504.b42e64a851_amd64.deb"],
    sha256: "8ab6a68200828c705612f1c0d80f7243bbf9667970147a75f0571966b07f061f",
    size: 162940234,
    release_date: "2026-12-27T16:45:19Z",
    runtime: {
      name: "1CatRT 2.1.0",
      version: "2.1.0",
      notes: "1CatRT 2.1.0 Studio 专版纯 Rust + SM70 原生推理引擎（集成原生 H3 图/视频与 /v1/nvlink 遥测，通过香港/德国双源一键安装，含完整版与精简版）"
    },
    highlights: [
      {
        category: "1CatRT 2.1.0 深度适配",
        title: "原生兼容 1CatRT 2.1.0 引擎新能力 · Host KV 三态与 Mini-PD 预填通道",
        items: [
          "支持 Host KV 卸载三态配置（自动 / 手动容量 / 关闭）并解锁 DeepSeek-V4.1 Host KV，结合 onecat plan --json 实时估算真实主机 KV 显存占用",
          "开放 Mini-PD Prefill 通道（--prefill-lane / --compact-prefill-lane）、QSA 稀疏索引、外挂 --mmproj、L3 NVMe 卸载与 --force-include-usage 透传，并兼容多架构 lib1cat_sm*.so 与 /ready 503 stalled 探测",
          "配套国内双源 1CatRT 2.1.0 Studio 专版（含完整版与精简版），集成原生文生图 / 视频生成与 /v1/nvlink 硬件遥测接口"
        ]
      },
      {
        category: "原生多模态创作与模型库",
        title: "接入 MiniMax-H3 原生图/视频引擎 · 统一顶栏模型切换与渐进式灯箱",
        items: [
          "创作中心接入原生 1CatRT MiniMax-H3-Image（INT8 / NVFP4 双精度常驻加载，支持多比例/多分辨率直出）与 MiniMax-H3-Video（Ref2VA INT8），并将创作与对话模型统一纳入顶栏快速切换",
          "全面启用 Muse-Glimmer-1.5-30B-NVFP4 多模态视觉输入，新增 RedHatAI/Qwen3.8-27B-NVFP4 模型预设与 MiniMax / Meta 官方图标，并新增创作画廊渐进式高清灯箱"
        ]
      },
      {
        category: "Agent 与测速体验升级",
        title: "内置升级 DeepSeek Harness 0.3.0-rc.5 · 修复工具调用测速与图片气泡展示",
        items: [
          "随 Studio 打包同步升级内置 DeepSeek Harness 至 0.3.0-rc.5 并自动清理旧版本依赖",
          "修复 1CatRT 2.1.0 增量工具调用流导致生成速度时有时无及底栏/顶栏跳变的问题，优先采纳服务端精确 usage.timings 与 onecat_* 指标，锁定速度胶囊宽度消除抖动",
          "Agent 粘贴图片改为气泡内直接渲染圆角缩略图与点击大图灯箱，支持防清理持久化镜像，并将 read_image 工具卡片优化为「查看图片」"
        ]
      },
      {
        category: "硬件可观测性与运维稳定性",
        title: "全新 NVLink 实时光纤看板 · 内嵌一键 SSH 远程排查 · 稳定性与能耗优化",
        items: [
          "性能与能效页新增 NVLink 实时光纤拓扑与示波器看板，融合 1CatRT /v1/nvlink 真实集合通信流量统计（PCIe 卡自动显示不可用）",
          "设置页内嵌一键临时 SSH 远程排查（唯一日期+随机节点名防冲突），将 .1cw 本地预打包缓存迁至「模型 → 已下载」并支持自动清理，弹窗居中对齐工作区",
          "消除空闲期 NVML / SQLite 轮询风暴，合入重启后自动恢复上次模型修复（PR #41），并内置静默零 PII 崩溃与安装失败诊断上报"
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
      desc: "统一管理 49 款实测验证模型（44 款主模型 + 5 款草稿）与多卡张量并行，原生适配 1CatRT 2.1.0、DFlash2 / MTP / DSpark 加速及 32K–256K 上下文配置。",
      badge: "1CatRT 2.1 · NVFP4 / MXFP4"
    },
    {
      id: "gpu",
      label: "GPU 实时能效",
      url: "1cat-studio.local:8888/performance",
      imgLight: "/assets/gpu-monitor.png",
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

  const SPEED_ENGINES = {
    base: {
      tps: 112.4, accept: "1.0 tok/step", speedup: "1.0×",
      burstMin: 1, burstMax: 1, intervalMs: 92, gpuBase: 62,
      tokens: [
        "def ", "serve_local_model", "(cfg):\n", "    # 1CatRT 常规逐 Token 解码\n",
        "    engine = ", "OneCatRT(", "tp=4, ", "dtype='nvfp4')\n",
        "    return ", "engine.stream(", "prompt, ", "max_ctx=262144)\n",
        "# 输出稳定，但每步仅产出 1 个 token，长代码生成耗时较长。"
      ]
    },
    mtp: {
      tps: 236.8, accept: "2.4 tok/step", speedup: "2.1×",
      burstMin: 2, burstMax: 3, intervalMs: 74, gpuBase: 76,
      tokens: [
        "def ", "serve_with_mtp", "(cfg):\n", "    # 1CatRT 原生 MTP 多词预测头（权重自动校验）\n",
        "    engine = ", "OneCatRT(", "tp=4, ", "spec='mtp', ", "k=4)\n",
        "    return ", "engine.stream(", "prompt, ", "max_ctx=262144)\n",
        "# 无需外部草稿模型，每步并行验证 2~3 个 token，延迟直接腰斩。"
      ]
    },
    dflash: {
      tps: 328.5, accept: "3.7 tok/step", speedup: "2.9×",
      burstMin: 3, burstMax: 4, intervalMs: 62, gpuBase: 84,
      tokens: [
        "def ", "serve_with_dflash2", "(cfg):\n", "    # 1CatRT 自动匹配 Qwen4 / Muse-Glimmer / Qwen3.8 DFlash2 草稿\n",
        "    engine = ", "OneCatRT(", "tp=4, ", "spec='dflash2', ", "quant='nvfp4')\n",
        "    return ", "engine.stream(", "prompt, ", "kv_cache='int8')\n",
        "# 草稿块高命中并行验收，30B 级大模型在 4×V100 上丝滑飙升 300+ tok/s。"
      ]
    },
    dspark: {
      tps: 447.0, accept: "5.4 tok/step", speedup: "3.8×",
      burstMin: 4, burstMax: 6, intervalMs: 48, gpuBase: 91,
      tokens: [
        "def ", "serve_inkling_dspark", "(cfg):\n", "    # 1CatRT Inkling-2-Mini Loop + DSpark-7 极速推测解码\n",
        "    engine = ", "OneCatRT(", "tp=4, ", "spec='dspark', ", "tokens=7)\n",
        "    return ", "engine.stream(", "prompt, ", "effort='high')\n",
        "# 实测 4×V100 峰值 447 tok/s，Agent 写代码与多步工具调用近乎瞬时完成！"
      ]
    }
  };

  const AGENT_SCENARIOS = {
    refactor: {
      workspace: "workspace / 1cat-studio-api",
      ttft: "451 ms", speed: "319.7 tok/s", tool: "140 ms ×3", ctx: "6%",
      steps: [
        { type: "think", label: "思考过程 · 已折叠", text: "分析 app.py 路由依赖与 SSE 异步流式背压…", badge: "0.4s" },
        { type: "tool",  label: "读取文件", text: "read_file studio/backend/onecat/app.py (L340-L410)", badge: "18 ms" },
        { type: "tool",  label: "修改代码", text: "edit_file 合并 SSE 增量刷新至 rAF 帧预算", badge: "32 ms" },
        { type: "tool",  label: "执行命令", text: "pytest -q onecat_tests/test_dsh_agent.py → 20 passed", badge: "90 ms" }
      ],
      result: "✓ 已完成路由解耦并消除流式重绘抖动，20 项自动化测试全部通过。"
    },
    butterfly: {
      workspace: "workspace / mechanical-butterfly-3d",
      ttft: "392 ms", speed: "447.0 tok/s", tool: "210 ms ×3", ctx: "9%",
      steps: [
        { type: "think", label: "思考过程 · 已折叠", text: "构建 Three.js 双翼物理振翅曲线与金属 PBR 材质…", badge: "0.6s" },
        { type: "tool",  label: "写入文件", text: "write_file index.html + app.js (WebGL PBR + OrbitControls)", badge: "45 ms" },
        { type: "tool",  label: "运行校验", text: "node verify_canvas.mjs → 0 console errors, 120 FPS", badge: "125 ms" },
        { type: "tool",  label: "打开预览", text: "沙箱实时预览已就绪，支持暂停/调速/切换金属镀层", badge: "40 ms" }
      ],
      result: "✓ 可交互 3D 机械蝴蝶已生成并在右侧沙箱流畅渲染，支持触控与鼠标旋转。"
    },
    gpu: {
      workspace: "workspace / v100-cluster-ops",
      ttft: "318 ms", speed: "294.2 tok/s", tool: "115 ms ×3", ctx: "4%",
      steps: [
        { type: "think", label: "思考过程 · 已折叠", text: "核对 4×V100-16GB 权重切分与 KV Cache 显存余量…", badge: "0.3s" },
        { type: "tool",  label: "执行命令", text: "onecat-gpu-helper check → 4/4 V100-SXM2 已授权 (class SM70)", badge: "34 ms" },
        { type: "tool",  label: "权重检查", text: "inspect DaisyRose-27B-NVFP4 → 匹配 DFlash2 + MTP", badge: "41 ms" },
        { type: "tool",  label: "生成预设", text: "推荐 TP=4 · 256K 上下文 · 显存占用 7.4/16 GB (充裕)", badge: "40 ms" }
      ],
      result: "✓ 已为 4×V100 生成最优启动方案并自动绑定功耗均衡档（185W/卡）。"
    }
  };

  let activeRelease = FALLBACK_RELEASE;
  let activeDebFilename = "onecat-studio_1.1.0+1798361187.d73454db83_amd64.deb";
  let activeDebHref = "/releases/" + activeDebFilename;
  let activeShowcase = SHOWCASE_ITEMS[0];
  let showcaseDark = true;
  let activeTermTab = "script";
  let speedTimer = null;
  let agentTimers = [];

  function escapeHtml(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatBytes(bytes) {
    if (!bytes || isNaN(bytes)) return "180 MB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function formatDate(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  }

  function shortVersion(ver) {
    if (!ver) return "v1.1.0";
    const core = String(ver).split("-")[0].split("+")[0];
    return core.startsWith("v") ? core : "v" + core;
  }

  function extractFilename(url) {
    if (!url) return activeDebFilename;
    try {
      return new URL(url, window.location.origin).pathname.split("/").filter(Boolean).pop() || activeDebFilename;
    } catch {
      return String(url).split("/").filter(Boolean).pop() || activeDebFilename;
    }
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 2200);
  }

  async function copyText(text, btn, doneLabel = "✓ 已复制") {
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
    showToast(doneLabel);
    if (btn) {
      const prev = btn.dataset.origHtml || btn.innerHTML;
      btn.dataset.origHtml = prev;
      btn.textContent = doneLabel;
      clearTimeout(btn._t);
      btn._t = setTimeout(() => { btn.innerHTML = prev; }, 1800);
    }
  }

  /* ── 1. Kinetic Ambient GPU / Token Flow Canvas (Native VSync rAF) ── */
  function initHeroCanvas() {
    const canvas = document.getElementById("hero-canvas");
    if (!canvas) return;
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let w = 0, h = 0, dpr = 1;
    const pointer = { x: 0.5, y: 0.3, tx: 0.5, ty: 0.3 };
    const particles = [];

    function resize() {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      w = window.innerWidth;
      h = window.innerHeight;
      canvas.width = Math.floor(w * dpr);
      canvas.height = Math.floor(h * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      if (!particles.length) {
        for (let i = 0; i < 42; i++) {
          particles.push({
            x: Math.random() * w,
            y: Math.random() * h,
            vx: 0.25 + Math.random() * 0.65,
            vy: (Math.random() - 0.5) * 0.22,
            r: 1.2 + Math.random() * 2.1,
            hue: Math.random() > 0.28 ? "255,91,46" : "56,189,248",
            alpha: 0.25 + Math.random() * 0.5
          });
        }
      }
    }

    resize();
    window.addEventListener("resize", resize, { passive: true });
    window.addEventListener("pointermove", (e) => {
      pointer.tx = e.clientX / Math.max(1, w);
      pointer.ty = e.clientY / Math.max(1, h);
    }, { passive: true });

    let t = 0;
    function frame() {
      if (!document.hidden) {
        t += 0.008;
        pointer.x += (pointer.tx - pointer.x) * 0.05;
        pointer.y += (pointer.ty - pointer.y) * 0.05;
        ctx.clearRect(0, 0, w, h);

        // Flowing harmonic optical ribbons
        const ribbons = [
          { yBase: h * 0.30, amp: 44, freq: 0.0024, speed: 1.0, color: "rgba(255, 91, 46, 0.20)", width: 1.6 },
          { yBase: h * 0.35, amp: 58, freq: 0.0018, speed: -0.75, color: "rgba(255, 148, 72, 0.14)", width: 1.2 },
          { yBase: h * 0.42, amp: 36, freq: 0.0029, speed: 0.65, color: "rgba(56, 189, 248, 0.12)", width: 1.1 }
        ];

        const mx = pointer.x * w;
        const my = pointer.y * h;

        ribbons.forEach((rb, idx) => {
          ctx.beginPath();
          for (let x = 0; x <= w + 40; x += 28) {
            const dx = (x - mx) / w;
            const pull = Math.exp(-dx * dx * 8) * (my - rb.yBase) * 0.18;
            const y = rb.yBase
              + Math.sin(x * rb.freq + t * rb.speed * 2 + idx) * rb.amp
              + Math.cos(x * rb.freq * 0.5 - t * 1.4) * (rb.amp * 0.35)
              + pull;
            if (x === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
          }
          ctx.strokeStyle = rb.color;
          ctx.lineWidth = rb.width;
          ctx.stroke();
        });

        // Drifting speculative token nodes + subtle proximity links
        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          p.x += p.vx;
          p.y += p.vy + Math.sin(t * 1.6 + i) * 0.14;
          if (p.x > w + 20) { p.x = -20; p.y = Math.random() * h; }
          if (p.y < -20) p.y = h + 20;
          if (p.y > h + 20) p.y = -20;

          ctx.beginPath();
          ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
          ctx.fillStyle = `rgba(${p.hue}, ${p.alpha})`;
          ctx.fill();

          const dmx = p.x - mx, dmy = p.y - my;
          const distM = Math.hypot(dmx, dmy);
          if (distM < 170) {
            ctx.beginPath();
            ctx.moveTo(p.x, p.y);
            ctx.lineTo(mx, my);
            ctx.strokeStyle = `rgba(${p.hue}, ${(1 - distM / 170) * 0.22})`;
            ctx.lineWidth = 0.8;
            ctx.stroke();
          }
        }
      }
      requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  }

  /* ── 2. Scroll Progress + 3D Hero Stage Flatten & Spring Tilt ── */
  function initKineticStage() {
    const progressEl = document.getElementById("scroll-progress");
    const shell = document.getElementById("stage-3d-shell");
    const frame = document.getElementById("showcase-frame");
    const sheen = document.getElementById("stage-sheen");

    let targetRx = 6, targetRy = 0, curRx = 6, curRy = 0, curScale = 0.975, targetScale = 0.975;
    let hovering = false;

    function updateScroll() {
      const docH = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
      const ratio = Math.min(1, Math.max(0, window.scrollY / docH));
      if (progressEl) progressEl.style.transform = `scaleX(${ratio})`;

      if (shell && !hovering) {
        const flatten = Math.min(1, window.scrollY / 360);
        targetRx = (1 - flatten) * 6.5;
        targetRy = 0;
        targetScale = 0.972 + flatten * 0.028;
      }
    }

    window.addEventListener("scroll", updateScroll, { passive: true });
    updateScroll();

    if (frame && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
      frame.addEventListener("pointermove", (e) => {
        if (window.innerWidth < 800) return;
        hovering = true;
        const r = frame.getBoundingClientRect();
        const nx = (e.clientX - r.left) / r.width;
        const ny = (e.clientY - r.top) / r.height;
        targetRy = (nx - 0.5) * 7.5;
        targetRx = (0.5 - ny) * 5.5;
        targetScale = 1.005;
        if (sheen) {
          sheen.style.setProperty("--sx", `${(nx * 100).toFixed(1)}%`);
          sheen.style.setProperty("--sy", `${(ny * 100).toFixed(1)}%`);
        }
      }, { passive: true });

      frame.addEventListener("pointerleave", () => {
        hovering = false;
        updateScroll();
      });

      function tick3D() {
        curRx += (targetRx - curRx) * 0.1;
        curRy += (targetRy - curRy) * 0.1;
        curScale += (targetScale - curScale) * 0.1;
        if (shell && window.innerWidth >= 800) {
          shell.style.transform = `rotateX(${curRx.toFixed(3)}deg) rotateY(${curRy.toFixed(3)}deg) scale(${curScale.toFixed(4)})`;
        } else if (shell) {
          shell.style.transform = "";
        }
        requestAnimationFrame(tick3D);
      }
      requestAnimationFrame(tick3D);
    }
  }

  /* ── 3. Spotlight Bento Cards & Magnetic CTAs ──────────────── */
  function initPointerCraft() {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    document.querySelectorAll(".bento-card").forEach((card) => {
      card.addEventListener("pointermove", (e) => {
        const r = card.getBoundingClientRect();
        card.style.setProperty("--mx", `${e.clientX - r.left}px`);
        card.style.setProperty("--my", `${e.clientY - r.top}px`);
      }, { passive: true });
    });

    document.querySelectorAll(".magnetic").forEach((btn) => {
      btn.addEventListener("pointermove", (e) => {
        if (window.innerWidth < 800) return;
        const r = btn.getBoundingClientRect();
        const dx = (e.clientX - (r.left + r.width / 2)) * 0.16;
        const dy = (e.clientY - (r.top + r.height / 2)) * 0.22;
        btn.style.transform = `translate3d(${dx.toFixed(1)}px, ${dy.toFixed(1)}px, 0)`;
      }, { passive: true });
      btn.addEventListener("pointerleave", () => {
        btn.style.transform = "";
      });
    });
  }

  /* ── 4. Showcase Stage + Spring Sliding Pill Indicator ─────── */
  function moveIndicator() {
    const ind = document.getElementById("showcase-indicator");
    const activeBtn = document.querySelector("#showcase-tabs .seg-tab.active");
    if (!ind || !activeBtn) return;
    ind.style.width = `${activeBtn.offsetWidth}px`;
    ind.style.transform = `translate3d(${activeBtn.offsetLeft - 5}px, 0, 0)`;
  }

  function renderShowcase(animate = false) {
    const img = document.getElementById("showcase-img");
    const url = document.getElementById("showcase-url");
    const title = document.getElementById("showcase-title");
    const desc = document.getElementById("showcase-desc");
    const badge = document.getElementById("showcase-badge");
    const themeBtn = document.getElementById("showcase-theme-btn");

    const hasDark = Boolean(activeShowcase.imgDark);
    const nextSrc = hasDark && showcaseDark ? activeShowcase.imgDark : activeShowcase.imgLight;

    if (animate && img && img.getAttribute("src") !== nextSrc) {
      img.classList.add("swapping");
      setTimeout(() => {
        img.src = nextSrc;
        img.alt = activeShowcase.title;
        img.classList.remove("swapping");
      }, 150);
    } else if (img) {
      img.src = nextSrc;
      img.alt = activeShowcase.title;
    }

    if (url) url.textContent = activeShowcase.url;
    if (title) title.textContent = activeShowcase.title;
    if (desc) desc.textContent = activeShowcase.desc;
    if (badge) badge.textContent = activeShowcase.badge;

    if (themeBtn) {
      themeBtn.hidden = !hasDark;
      themeBtn.textContent = showcaseDark ? "☀ 浅色实机" : "☾ 深色实机";
    }

    document.querySelectorAll("#showcase-tabs .seg-tab").forEach((b) => {
      b.classList.toggle("active", b.dataset.showcase === activeShowcase.id);
    });
    requestAnimationFrame(moveIndicator);
  }

  /* ── 5. LIVE Interactive Speculative Decoding Speed Lab ────── */
  function startSpeedLab(engineKey) {
    clearTimeout(speedTimer);
    const cfg = SPEED_ENGINES[engineKey] || SPEED_ENGINES.dspark;

    document.querySelectorAll("#speed-pills .engine-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.engine === engineKey);
    });

    const tpsEl = document.getElementById("sim-tps");
    const accEl = document.getElementById("sim-accept");
    const spdEl = document.getElementById("sim-speedup");
    const streamBox = document.getElementById("token-stream-box");
    const gpuFills = document.querySelectorAll("#gpu-bars .gpu-fill");
    const gpuPcts = document.querySelectorAll("#gpu-bars .gpu-pct");

    if (accEl) accEl.textContent = cfg.accept;
    if (spdEl) spdEl.textContent = cfg.speedup;

    const fullText = cfg.tokens.join("");
    let pos = 0;

    function renderStep() {
      if (!streamBox) return;
      if (pos === 0) streamBox.innerHTML = "";

      const burst = cfg.burstMin + Math.floor(Math.random() * (cfg.burstMax - cfg.burstMin + 1));
      const chunkLen = Math.max(1, burst * (engineKey === "base" ? 2 : 3));
      const slice = fullText.slice(pos, pos + chunkLen);
      pos += chunkLen;

      // Remove old cursor
      const oldCur = streamBox.querySelector(".tok-cursor");
      if (oldCur) oldCur.remove();

      const span = document.createElement("span");
      span.className = "tok-chip" + (burst > 1 ? " burst" : "");
      span.textContent = slice;
      streamBox.appendChild(span);

      const cur = document.createElement("span");
      cur.className = "tok-cursor";
      streamBox.appendChild(cur);

      // Fade burst glow smoothly
      if (burst > 1) {
        setTimeout(() => span.classList.remove("burst"), 360);
      }

      // Live jittering TPS & 4xGPU bars
      const liveTps = (cfg.tps + (Math.random() - 0.5) * 14).toFixed(1);
      if (tpsEl) tpsEl.textContent = `${liveTps} tok/s`;

      gpuFills.forEach((f, i) => {
        const pct = Math.min(99, Math.max(42, Math.round(cfg.gpuBase + (Math.random() - 0.5) * 10)));
        f.style.width = `${pct}%`;
        if (gpuPcts[i]) gpuPcts[i].textContent = `${pct}%`;
      });

      if (pos < fullText.length) {
        speedTimer = setTimeout(renderStep, cfg.intervalMs);
      } else {
        speedTimer = setTimeout(() => {
          pos = 0;
          renderStep();
        }, 2100);
      }
    }

    renderStep();
  }

  /* ── 6. LIVE Interactive DeepSeek Harness Agent Simulator ─── */
  function runAgentScenario(key) {
    agentTimers.forEach(clearTimeout);
    agentTimers = [];
    const sc = AGENT_SCENARIOS[key] || AGENT_SCENARIOS.refactor;

    document.querySelectorAll("#agent-sim-pills .engine-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.scenario === key);
    });

    const ws = document.getElementById("sim-workspace");
    const body = document.getElementById("agent-sim-body");
    const ttft = document.getElementById("hud-ttft");
    const spd = document.getElementById("hud-speed");
    const tool = document.getElementById("hud-tool");
    const ctx = document.getElementById("hud-ctx");

    if (ws) ws.textContent = sc.workspace;
    if (body) body.innerHTML = "";
    if (ttft) ttft.textContent = sc.ttft;
    if (spd) spd.textContent = sc.speed;
    if (tool) tool.textContent = sc.tool;
    if (ctx) ctx.textContent = sc.ctx;

    sc.steps.forEach((step, idx) => {
      const tid = setTimeout(() => {
        if (!body) return;
        const row = document.createElement("div");
        row.className = "sim-step";
        row.innerHTML = `
          <div class="sim-step-left">
            <span class="sim-badge ${step.type}">${escapeHtml(step.label)}</span>
            <span class="sim-step-text">${escapeHtml(step.text)}</span>
          </div>
          <span class="sim-badge done">${escapeHtml(step.badge)}</span>`;
        body.appendChild(row);
      }, idx * 420);
      agentTimers.push(tid);
    });

    const finalId = setTimeout(() => {
      if (!body) return;
      const res = document.createElement("div");
      res.className = "sim-result";
      res.textContent = sc.result;
      body.appendChild(res);
    }, sc.steps.length * 420 + 260);
    agentTimers.push(finalId);
  }

  /* ── 7. Animated Count-Up Metrics ─────────────────────────── */
  function initCountUps() {
    const els = document.querySelectorAll(".count-up");
    const io = new IntersectionObserver((entries) => {
      entries.forEach((en) => {
        if (!en.isIntersecting) return;
        const el = en.target;
        io.unobserve(el);
        const target = parseInt(el.dataset.target || "0", 10);
        const start = performance.now();
        const dur = 1100;
        function step(now) {
          const p = Math.min(1, (now - start) / dur);
          const eased = 1 - Math.pow(1 - p, 4);
          el.textContent = String(Math.round(target * eased));
          if (p < 1) requestAnimationFrame(step);
        }
        requestAnimationFrame(step);
      });
    }, { threshold: 0.3 });
    els.forEach((el) => io.observe(el));
  }

  /* ── 8. Terminal & Live Release Binding ───────────────────── */
  function getTerminalCommand(tab) {
    const origin = window.location.origin;
    if (tab === "script") {
      return {
        raw: `curl -fsSL ${origin}/install.sh | sudo bash`,
        html: `<span class="comment"># 自动获取最新版本、校验 SHA-256 并通过 apt 安装（Ubuntu 22.04 / 24.04）</span>\n<span class="prompt">$ </span>curl -fsSL ${origin}/install.sh | sudo bash`
      };
    }
    if (tab === "deb") {
      const debUrl = /^https?:\/\//i.test(activeDebHref)
        ? activeDebHref
        : `${origin}${activeDebHref}`;
      return {
        raw: `curl -fLO ${debUrl}\nsudo apt-get update && sudo apt-get install -y ./${activeDebFilename}`,
        html: `<span class="comment"># 1. 下载最新 .deb 安装包</span>\n<span class="prompt">$ </span>curl -fLO ${debUrl}\n\n<span class="comment"># 2. 使用 apt 安装（自动补齐依赖并完成 GPU 授权）</span>\n<span class="prompt">$ </span>sudo apt-get update && sudo apt-get install -y ./${activeDebFilename}`
      };
    }
    if (tab === "ops") {
      return {
        raw: `sudo systemctl status onecat-studio\nsudo onecat-studio authorize-gpu\njournalctl -u onecat-studio -f`,
        html: `<span class="comment"># 查看 1Cat Studio 服务状态（默认监听 :8888）</span>\n<span class="prompt">$ </span>sudo systemctl status onecat-studio\n\n<span class="comment"># 后装驱动或换卡后，在无桌面服务器一键绑定并授权 GPU 控制</span>\n<span class="prompt">$ </span>sudo onecat-studio authorize-gpu\n\n<span class="comment"># 实时查看日志 / 远程 SSH 安全转发</span>\n<span class="prompt">$ </span>journalctl -u onecat-studio -f\n<span class="prompt">$ </span>ssh -L 8888:127.0.0.1:8888 user@your-gpu-server`
      };
    }
    return {
      raw: `curl http://127.0.0.1:8888/v1/chat/completions \\\n  -H "Authorization: Bearer \${ONECAT_API_KEY}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"onecat-model","messages":[{"role":"user","content":"你好"}],"stream":true}'`,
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
    activeDebHref =
      typeof activeRelease.url === "string" && /^https?:\/\//i.test(activeRelease.url)
        ? activeRelease.url
        : "/releases/" + activeDebFilename;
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
      clBody.innerHTML = groups.map((g) => `
        <div class="changelog-group">
          <h4><span class="tag accent">${escapeHtml(g.category || "更新亮点")}</span> ${escapeHtml(g.title || "")}</h4>
          <ul class="changelog-list">
            ${(g.items || []).map((it) => `<li>${escapeHtml(it)}</li>`).join("")}
          </ul>
        </div>`).join("");
    }

    if (clRuntime && activeRelease.runtime) {
      clRuntime.innerHTML = `<div><strong>推荐运行时：${escapeHtml(activeRelease.runtime.name || "1CatRT 2.1.0")}</strong> · ${escapeHtml(activeRelease.runtime.notes || "")}</div><span class="tag green">在线 OTA 零中断升级</span>`;
    }

    renderTerminal();
  }

  /* ── 9. Verified Models Catalog + Dual Kinetic Marquee ────── */
  async function initModels() {
    const pillsWrap = document.getElementById("family-pills");
    const grid = document.getElementById("models-grid");
    const countLabel = document.getElementById("models-count-label");
    const toggleBtn = document.getElementById("models-expand-btn");
    const searchInput = document.getElementById("model-search-input");
    const row1 = document.getElementById("marquee-row-1");
    const row2 = document.getElementById("marquee-row-2");
    if (!pillsWrap || !grid) return;

    let catalog;
    try {
      const res = await fetch("/data/models.json?v=1.0.0", { cache: "no-store" });
      catalog = await res.json();
    } catch { return; }

    // Populate dual infinite marquee
    if (row1 && row2 && Array.isArray(catalog.items)) {
      const chipHtml = (m) => {
        const accel = (m.accelerators || [])[0];
        const tag = m.runtime ? m.runtime : accel === "dflash" ? "DFlash2" : accel === "dspark" ? "DSpark" : accel ? accel.toUpperCase() : m.quant || m.family;
        return `<span class="marquee-chip"><span>${escapeHtml(m.name)}</span><small>${escapeHtml(tag)}</small></span>`;
      };
      const half = Math.ceil(catalog.items.length / 2);
      const r1 = catalog.items.slice(0, half).map(chipHtml).join("");
      const r2 = catalog.items.slice(half).map(chipHtml).join("");
      row1.innerHTML = r1 + r1;
      row2.innerHTML = r2 + r2;
    }

    let currentFamily = "ALL";
    let query = "";
    let expanded = false;

    const families = ["ALL", ...(catalog.families || [])];
    pillsWrap.innerHTML = families.map((f) => {
      const cnt = f === "ALL" ? catalog.items.length : catalog.items.filter((x) => x.family === f).length;
      const label = f === "ALL" ? `全部 (${cnt})` : `${f} (${cnt})`;
      return `<button class="family-pill ${f === "ALL" ? "active" : ""}" data-family="${escapeHtml(f)}">${escapeHtml(label)}</button>`;
    }).join("");

    function renderModels() {
      const q = query.trim().toLowerCase();
      const filtered = catalog.items.filter((m) => {
        if (currentFamily !== "ALL" && m.family !== currentFamily) return false;
        if (!q) return true;
        return (
          m.name.toLowerCase().includes(q) ||
          m.repo_id.toLowerCase().includes(q) ||
          m.family.toLowerCase().includes(q) ||
          m.quant.toLowerCase().includes(q) ||
          String(m.runtime || "").toLowerCase().includes(q)
        );
      });

      const limit = expanded || q ? filtered.length : 12;
      const visible = filtered.slice(0, limit);

      grid.innerHTML = visible.map((m) => {
        const badges = [];
        if (m.runtime) badges.push(`<span class="tag violet">${escapeHtml(m.runtime)}</span>`);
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
      }).join("");

      if (countLabel) {
        countLabel.textContent = `显示 ${visible.length} / ${filtered.length} 款主模型（另有 ${catalog.total_verified - catalog.runnable_count} 款配套草稿）`;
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

    if (searchInput) searchInput.addEventListener("input", () => { query = searchInput.value; renderModels(); });
    if (toggleBtn) toggleBtn.addEventListener("click", () => { expanded = !expanded; renderModels(); });
    renderModels();
  }

  /* ── 10. Boot Everything ──────────────────────────────────── */
  function initUI() {
    // Showcase tabs
    const tabWrap = document.getElementById("showcase-tabs");
    if (tabWrap) {
      SHOWCASE_ITEMS.forEach((it) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "seg-tab" + (it.id === activeShowcase.id ? " active" : "");
        b.dataset.showcase = it.id;
        b.textContent = it.label;
        tabWrap.appendChild(b);
      });
      tabWrap.addEventListener("click", (e) => {
        const btn = e.target.closest(".seg-tab");
        if (!btn) return;
        const found = SHOWCASE_ITEMS.find((x) => x.id === btn.dataset.showcase);
        if (found && found.id !== activeShowcase.id) {
          activeShowcase = found;
          renderShowcase(true);
        }
      });
      window.addEventListener("resize", moveIndicator, { passive: true });
    }

    const themeBtn = document.getElementById("showcase-theme-btn");
    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        showcaseDark = !showcaseDark;
        renderShowcase(true);
      });
    }

    // Page theme toggle (Dark Obsidian Pro <-> Light Living Glass)
    const pageThemeBtn = document.getElementById("page-theme-toggle");
    if (pageThemeBtn) {
      pageThemeBtn.addEventListener("click", () => {
        const cur = document.documentElement.getAttribute("data-theme") || "dark";
        const next = cur === "dark" ? "light" : "dark";
        document.documentElement.setAttribute("data-theme", next);
        pageThemeBtn.textContent = next === "dark" ? "☀" : "☾";
        showToast(next === "dark" ? "已切换至深邃曜石主题" : "已切换至晴朗琉璃主题");
      });
    }

    // Speed lab tabs
    document.querySelectorAll("#speed-pills .engine-pill").forEach((b) => {
      b.addEventListener("click", () => startSpeedLab(b.dataset.engine));
    });

    // Agent simulator tabs
    document.querySelectorAll("#agent-sim-pills .engine-pill").forEach((b) => {
      b.addEventListener("click", () => runAgentScenario(b.dataset.scenario));
    });

    // Terminal tabs
    document.querySelectorAll(".term-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        activeTermTab = btn.dataset.term;
        renderTerminal();
      });
    });

    const termCopy = document.getElementById("term-copy-btn");
    if (termCopy) termCopy.addEventListener("click", () => copyText(getTerminalCommand(activeTermTab).raw, termCopy, "✓ 已复制命令"));

    const heroCopy = document.getElementById("hero-copy-install");
    if (heroCopy) heroCopy.addEventListener("click", () => copyText(`curl -fsSL ${window.location.origin}/install.sh | sudo bash`, heroCopy, "✓ 已复制一键安装命令"));

    const shaCopy = document.getElementById("copy-sha-btn");
    if (shaCopy) shaCopy.addEventListener("click", () => copyText(activeRelease.sha256 || "", shaCopy, "✓ 已复制 SHA-256"));

    // Scroll reveal observer
    const io = new IntersectionObserver((entries) => {
      entries.forEach((en) => {
        if (en.isIntersecting) {
          en.target.classList.add("in");
          io.unobserve(en.target);
        }
      });
    }, { threshold: 0.08 });
    document.querySelectorAll(".reveal").forEach((el) => io.observe(el));

    renderShowcase(false);
    renderRelease(FALLBACK_RELEASE);
    initHeroCanvas();
    initKineticStage();
    initPointerCraft();
    initCountUps();
    startSpeedLab("dspark");
    runAgentScenario("refactor");
  }

  async function fetchLiveRelease() {
    try {
      const res = await fetch("/releases/latest.json?t=" + Date.now(), { cache: "no-store" });
      if (!res.ok) return;
      const data = await res.json();
      if (data && data.url) renderRelease(data);
    } catch {}
  }

  document.addEventListener("DOMContentLoaded", () => {
    initUI();
    fetchLiveRelease();
    initModels();
  });
})();
