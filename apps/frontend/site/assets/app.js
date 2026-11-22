(function () {
  const DEFAULT_CONFIG = {
    apiBaseUrl: "/api",
    refreshIntervalMs: 60000,
    stratumHost: "stratum+tcp://pool.pepepow.net:39333",
    soloStratumHost: "stratum+tcp://pool.pepepow.net:39334"
  };

  const FRONTEND_BUILD = "reward-schedule-v1";
  console.log("PEPEPOW Frontend Build:", FRONTEND_BUILD);
  const MINER_PAYMENTS_PAGE_SIZE = 10;
  const API_CACHE_DEFAULT_TTL_MS = 30000;
  const apiCache = new Map();
  let minerRecordedPayments = [];
  let minerRecordedPaymentsPage = 0;

  function readPoolHashrateHps(pool) {
    if (!pool || typeof pool !== "object") {
      return null;
    }

    const candidateKeys = [
      "poolHashrate",
      "pool_hashrate",
      "hashrate",
      "estimatedHashrate",
      "estimated_hashrate",
      "hashrateHps",
      "hashrate_hps",
      "hashRate",
      "hash_rate",
      "currentHashrate",
      "current_hashrate",
      "shareDerivedHashrate",
      "share_derived_hashrate"
    ];

    function parseValueToHps(val) {
      if (typeof val === "number") {
        if (!isNaN(val) && isFinite(val)) {
          return val;
        }
        return null;
      }
      if (typeof val === "string") {
        const cleaned = val.trim().toLowerCase();
        const num = parseFloat(cleaned);
        if (isNaN(num)) {
          return null;
        }
        if (cleaned.includes("mh/s") || cleaned.includes("mh")) {
          return num * 1000000;
        }
        if (cleaned.includes("kh/s") || cleaned.includes("kh")) {
          return num * 1000;
        }
        if (cleaned.includes("gh/s") || cleaned.includes("gh")) {
          return num * 1000000000;
        }
        if (cleaned.includes("th/s") || cleaned.includes("th")) {
          return num * 1000000000000;
        }
        return num;
      }
      return null;
    }

    for (const key of candidateKeys) {
      if (key in pool && pool[key] !== null && pool[key] !== undefined) {
        const hps = parseValueToHps(pool[key]);
        if (hps !== null) {
          return hps;
        }
      }
    }

    if (pool.rolling && typeof pool.rolling === "object") {
      for (const windowKey of ["5m", "15m", "1m"]) {
        const windowObj = pool.rolling[windowKey];
        if (windowObj && typeof windowObj === "object") {
          for (const key of candidateKeys) {
            if (key in windowObj && windowObj[key] !== null && windowObj[key] !== undefined) {
              const hps = parseValueToHps(windowObj[key]);
              if (hps !== null) {
                return hps;
              }
            }
          }
        }
      }
    }

    return null;
  }

  function escapeHtml(str) {
    if (typeof str !== "string") return "";
    return str
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/\"/g, "&quot;")
      .replace(/'/g, "&#039;");
  }

  function setupCopyButton(btnId, targetIdOrValue, isValue = false) {
    const btn = document.getElementById(btnId);
    if (!btn) return;
    btn.addEventListener("click", () => {
      let text = "";
      if (isValue) {
        text = targetIdOrValue;
      } else {
        const target = document.getElementById(targetIdOrValue);
        text = target ? target.textContent : "";
      }
      navigator.clipboard.writeText(text).then(() => {
        const originalText = btn.textContent;
        btn.textContent = "Copied!";
        setTimeout(() => {
          btn.textContent = originalText;
        }, 2000);
      }).catch(err => {
        console.error("Failed to copy: ", err);
      });
    });
  }

  function setupInlineCopyButtons() {
    document.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-copy-value]");
      if (!btn) return;

      const text = btn.getAttribute("data-copy-value") || "";
      navigator.clipboard.writeText(text).then(() => {
        const originalText = btn.textContent;
        btn.textContent = "Copied";
        setTimeout(() => {
          btn.textContent = originalText;
        }, 1600);
      }).catch(err => {
        console.error("Failed to copy: ", err);
      });
    });
  }

  async function loadRuntimeConfig() {
    try {
      const response = await fetch("/runtime-config.json", { cache: "no-store" });
      if (!response.ok) {
        return DEFAULT_CONFIG;
      }
      const payload = await response.json();
      return { ...DEFAULT_CONFIG, ...payload };
    } catch (_error) {
      return DEFAULT_CONFIG;
    }
  }

  function apiCacheTtl(url) {
    if (/\/(payments|blocks|accepted-candidates|rounds|operator-status)(\?|$)/.test(url)) return 60000;
    if (/\/(health|status|stats|pool\/summary|network\/summary)(\?|$)/.test(url)) return 30000;
    return API_CACHE_DEFAULT_TTL_MS;
  }

  async function fetchJson(url, options = {}) {
    const ttl = typeof options.ttlMs === "number" ? options.ttlMs : apiCacheTtl(url);
    const now = Date.now();
    const cached = apiCache.get(url);
    if (!options.force && cached && now - cached.t < ttl) {
      if (cached.promise) return cached.promise;
      return cached.data;
    }

    const promise = fetch(url, { cache: "no-store" }).then(async (response) => {
      const payload = await response.json().catch(() => ({}));

      if (!response.ok) {
        const message =
          payload && payload.error && payload.error.message
            ? payload.error.message
            : "Request failed";
        throw new Error(message);
      }

      apiCache.set(url, { t: Date.now(), data: payload });
      return payload;
    }).catch((error) => {
      apiCache.delete(url);
      throw error;
    });
    apiCache.set(url, { t: now, promise });
    return promise;
  }

  async function fetchUncachedJson(url) {
    const response = await fetch(url, { cache: "no-store" });
    const payload = await response.json().catch(() => ({}));

    if (!response.ok) {
      const message =
        payload && payload.error && payload.error.message
          ? payload.error.message
          : "Request failed";
      throw new Error(message);
    }

    return payload;
  }

  function formatNumber(value) {
    if (typeof value !== "number") {
      return "-";
    }
    return new Intl.NumberFormat().format(value);
  }

  function formatHashrate(value) {
    if (typeof value !== "number") {
      return "-";
    }

    const units = ["H/s", "KH/s", "MH/s", "GH/s", "TH/s"];
    let next = value;
    let unit = units[0];

    for (const candidate of units) {
      unit = candidate;
      if (next < 1000 || candidate === units[units.length - 1]) {
        break;
      }
      next /= 1000;
    }

    if (unit === "H/s") {
      return `~${next.toFixed(0)} H/s`;
    }
    return `${next.toFixed(next >= 100 ? 0 : next >= 10 ? 1 : 2)} ${unit}`;
  }

  function formatDate(value) {
    if (!value) {
      return "-";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return value;
    }
    return date.toLocaleString();
  }

  function setText(id, value) {
    const node = document.getElementById(id);
    if (node) {
      node.textContent = value;
    }
  }

  function setHtml(id, value) {
    const node = document.getElementById(id);
    if (node) {
      node.innerHTML = value;
    }
  }

  function shortenText(value, front = 10, back = 8) {
    if (typeof value !== "string") return "";
    if (value.length <= front + back + 1) return value;
    return `${value.slice(0, front)}\u2026${value.slice(-back)}`;
  }

  function explorerBlockUrl(hashOrHeight) {
    if (hashOrHeight === null || hashOrHeight === undefined || hashOrHeight === "") return "";
    return `https://explorer.pepepow.net/block/${encodeURIComponent(String(hashOrHeight))}`;
  }

  function explorerTxUrl(txid) {
    if (!txid) return "";
    return `https://explorer.pepepow.net/tx/${encodeURIComponent(String(txid))}`;
  }

  function explorerAddressUrl(address) {
    if (!address) return "";
    return `https://explorer.pepepow.net/address/${encodeURIComponent(String(address))}`;
  }

  function isLikelyPepepowAddress(value) {
    return typeof value === "string" && /^P[1-9A-HJ-NP-Za-km-z]{25,60}$/.test(value);
  }

  function isLikelyHash64(value) {
    return typeof value === "string" && /^[0-9a-fA-F]{64}$/.test(value);
  }

  function copyButton(value, label = "Copy") {
    if (!value) return "";
    return `<button class="copy-mini" type="button" data-copy-value="${escapeHtml(value)}">${label}</button>`;
  }

  function renderExplorerLink(url, label = "Explorer") {
    if (!url) return "";
    return `<a class="explorer-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}">\u2197</a>`;
  }

  function renderValueWithCopyAndExplorer(value, type) {
    if (!value) return "-";
    const raw = String(value);
    let url = "";

    if (type === "txid" && isLikelyHash64(raw)) {
      url = explorerTxUrl(raw);
    } else if (type === "address" && isLikelyPepepowAddress(raw)) {
      url = explorerAddressUrl(raw);
    } else if (type === "block" && (isLikelyHash64(raw) || /^\d+$/.test(raw))) {
      url = explorerBlockUrl(raw);
    } else if (type === "auto-address" && isLikelyPepepowAddress(raw)) {
      url = explorerAddressUrl(raw);
    } else if (type === "auto-block" && isLikelyHash64(raw)) {
      url = explorerBlockUrl(raw);
    }

    return `<span class="hash-actions"><span class="hash-value mono-compact" title="${escapeHtml(raw)}">${escapeHtml(shortenText(raw, 12, 10))}</span>${copyButton(raw)}${renderExplorerLink(url)}</span>`;
  }

  function renderHash(value) {
    return renderValueWithCopyAndExplorer(value, "auto-block");
  }

  function renderPaymentBlocks(_val, item) {
    if (item.blockHeightRange) {
      return escapeHtml(String(item.blockHeightRange));
    }
    if (Array.isArray(item.blockHeights) && item.blockHeights.length > 0) {
      const sorted = item.blockHeights
        .map((v) => Number(v))
        .filter((v) => Number.isFinite(v))
        .sort((a, b) => a - b);
      if (sorted.length === 1) return renderValueWithCopyAndExplorer(sorted[0], "block");
      if (sorted.length > 1) return `${escapeHtml(String(sorted[0]))}&ndash;${escapeHtml(String(sorted[sorted.length - 1]))}`;
    }
    const h = item.blockHeight ?? item.height ?? item.matchedHeight ?? item.block_height;
    return h !== null && h !== undefined && h !== "" ? renderValueWithCopyAndExplorer(h, "block") : "-";
  }

  function paymentSortKey(item) {
    return String((item && (item.paidAt || item.timestamp)) || "");
  }

  function paymentsForWallet(payments, wallet) {
    const items = payments && Array.isArray(payments.items) ? payments.items : [];
    return items
      .filter((item) => item && item.wallet === wallet)
      .sort((a, b) => paymentSortKey(b).localeCompare(paymentSortKey(a)));
  }

  function renderMinerRecordedPayments() {
    const total = minerRecordedPayments.length;
    if (total === 0) {
      return '<div class="muted">No recorded manual payments for this wallet yet.</div>';
    }
    const totalPages = Math.max(1, Math.ceil(total / MINER_PAYMENTS_PAGE_SIZE));
    minerRecordedPaymentsPage = Math.min(Math.max(0, minerRecordedPaymentsPage), totalPages - 1);
    const start = minerRecordedPaymentsPage * MINER_PAYMENTS_PAGE_SIZE;
    const pageItems = minerRecordedPayments.slice(start, start + MINER_PAYMENTS_PAGE_SIZE);
    const table = renderTable(pageItems, [
      { key: "wallet", label: "Wallet", render: (val) => renderValueWithCopyAndExplorer(val, "address") },
      { key: "paidAt", label: "Paid", render: (_val, item) => formatDate(item.paidAt || item.timestamp) },
      { key: "amount", label: "Amount", render: formatNumber },
      { key: "txid", label: "TxID", render: (val) => renderValueWithCopyAndExplorer(val, "txid") },
      { key: "blockHeight", label: "Blocks", render: renderPaymentBlocks },
      { key: "confirmations", label: "Confirms", render: renderOptionalNumber }
    ], "No recorded manual payments for this wallet yet.", { limit: MINER_PAYMENTS_PAGE_SIZE });
    return `${table}<div class="pagination-controls"><button type="button" data-miner-payments-page="${minerRecordedPaymentsPage - 1}" ${minerRecordedPaymentsPage <= 0 ? "disabled" : ""}>Prev</button><span>Page ${minerRecordedPaymentsPage + 1} of ${totalPages}</span><button type="button" data-miner-payments-page="${minerRecordedPaymentsPage + 1}" ${minerRecordedPaymentsPage >= totalPages - 1 ? "disabled" : ""}>Next</button></div>`;
  }

  function renderOptionalNumber(value) {
    return typeof value === "number" && Number.isFinite(value) ? formatNumber(value) : "-";
  }

  function renderStatusLabel(value) {
    if (!value) return "-";
    return String(value).replace(/_/g, " ").replace(/\b\w/g, c => c.toUpperCase());
  }

  function operatorStatusClass(status) {
    const normalized = String(status || "unknown").toLowerCase();
    if (normalized === "ok" || normalized === "warning" || normalized === "error") {
      return normalized;
    }
    return "unknown";
  }

  function renderOperatorStatus(payload) {
    const listNode = document.getElementById("operator-status-list");
    if (!listNode) return;

    const fallbackItems = [
      { key: "pool_health", label: "Pool Health", status: "unknown", message: "Status unavailable" },
      { key: "wallet_watchdog", label: "Wallet Watchdog", status: "unknown", message: "Status unavailable" },
      { key: "payment_audit", label: "Payment Audit", status: "unknown", message: "Status unavailable" }
    ];
    const items = payload && Array.isArray(payload.items) ? payload.items : fallbackItems;

    listNode.innerHTML = items.map((item) => {
      const statusClass = operatorStatusClass(item.status);
      return `<article class="operator-status-item">
        <i class="operator-light is-${statusClass}" aria-hidden="true"></i>
        <div><strong>${escapeHtml(item.label || "Status")}</strong><span>${escapeHtml(item.message || "Status unavailable")}</span></div>
      </article>`;
    }).join("");

    const generated = document.getElementById("operator-status-generated");
    if (generated) {
      generated.textContent = payload && payload.generatedAt
        ? `Updated ${formatDate(payload.generatedAt)}`
        : "Status unavailable";
    }
  }

  function renderMinerSummaryMetrics(metrics) {
    return `<div class="miner-summary-grid">${metrics.map((metric) => {
      const note = metric.note
        ? `<p class="metric-note">${escapeHtml(metric.note)}</p>`
        : "";
      return `<article class="miner-metric-card">
        <span>${escapeHtml(metric.label)}</span>
        <strong>${escapeHtml(metric.value)}</strong>
        ${note}
      </article>`;
    }).join("")}</div>`;
  }

  function setPoolStatus(status) {
    const text = status ? String(status) : "Checking API";
    const lower = text.toLowerCase();
    const display = (lower === "online" || lower === "ok" || lower === "healthy")
      ? "Pool Operational"
      : text;
    setText("pool-status", display);

    const badge = document.querySelector(".status-badge");
    if (badge) {
      badge.classList.toggle("status-warn", !(lower === "online" || lower === "ok" || lower === "healthy"));
    }
  }

  function setActiveNav() {
    const currentPath = window.location.pathname || "/";
    document.querySelectorAll(".nav a").forEach((link) => {
      const href = link.getAttribute("href");
      if (
        href === currentPath ||
        (href === "/" && currentPath === "/index.html")
      ) {
        link.classList.add("active");
      }
    });
  }

  function renderCards(items, fields, emptyMessage) {
    if (!Array.isArray(items) || items.length === 0) {
      return `<div class="muted">${emptyMessage || "No items available."}</div>`;
    }

    return items
      .map((item) => {
        const body = fields
          .map((field) => {
            const rawValue = typeof field.render === "function"
              ? field.render(item[field.key], item)
              : item[field.key];
            const value = typeof field.render === "function"
              ? rawValue
              : escapeHtml(String(rawValue ?? "-"));
            return `<div><span>${field.label}</span> <strong>${value}</strong></div>`;
          })
          .join("");

        return `<article class="item-card">${body}</article>`;
      })
      .join("");
  }

  function renderTable(items, columns, emptyMessage, options = {}) {
    if (!Array.isArray(items) || items.length === 0) {
      return `<div class="muted">${emptyMessage || "No items available."}</div>`;
    }

    const limit = options.limit || 50;
    const visibleItems = items.slice(0, limit);
    const head = columns.map((column) => `<th>${column.label}</th>`).join("");
    const rows = visibleItems
      .map((item) => {
        const cells = columns
          .map((column) => {
            const rawValue = typeof column.render === "function"
              ? column.render(item[column.key], item)
              : item[column.key];
            const value = typeof column.render === "function"
              ? rawValue
              : escapeHtml(String(rawValue ?? "-"));
            return `<td data-label="${escapeHtml(column.label)}">${value}</td>`;
          })
          .join("");
        return `<tr>${cells}</tr>`;
      })
      .join("");

    const note = items.length > limit
      ? `<p class="muted table-note">Showing latest ${limit} of ${items.length} records.</p>`
      : "";
    return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${rows}</tbody></table>${note}</div>`;
  }

  window.PepepowUI = {
    fetchJson,
    fetchUncachedJson,
    formatDate,
    formatHashrate,
    formatNumber,
    renderPaymentBlocks,
    renderTable,
    renderValueWithCopyAndExplorer,
    setHtml,
    setText,
    blockRewardAtHeight,
    readNetworkHeight
  };

  async function fetchOptionalHealth(config) {
    try {
      return await fetchJson(`${config.apiBaseUrl}/health`);
    } catch (_error) {
      return null;
    }
  }

  function renderDeploymentBaselineNote(health) {
    setText("deployment-baseline-note", "");
    if (health?.localServiceBaseline?.frontendExpected === false) {
      setText(
        "deployment-baseline-note",
        "Host baseline: core + API + stratum; no local frontend service expected. Deployment metadata only, not a failure."
      );
    }
  }

  const REWARD_SCHEDULE_START_HEIGHT = 2189200;
  const REWARD_FIRST_REDUCTION_HEIGHT = 2318801;
  const REWARD_AT_START = 16000;
  const REWARD_REDUCTION_INTERVAL = 129600;
  const REWARD_REDUCTION_AMOUNT = 500;
  const MIN_BLOCK_REWARD = 5000;
  const BLOCK_TIME_SECONDS = 20;
  const DEVELOPER_FEE_RATIO = 0.05;
  const MINER_REWARD_RATIO = 0.65;

  function readNetworkHeight(network) {
    if (!network || typeof network !== "object") return null;
    const candidates = [
      network.height,
      network.blockHeight,
      network.currentHeight,
      network.chainHeight,
      network.blocks
    ];
    for (const value of candidates) {
      const height = Number(value);
      if (Number.isFinite(height) && height >= 0) return height;
    }
    return null;
  }

  function blockRewardAtHeight(height) {
    const h = Number(height);
    if (!Number.isFinite(h) || h < REWARD_SCHEDULE_START_HEIGHT) return null;
    const reductions = h < REWARD_FIRST_REDUCTION_HEIGHT
      ? 0
      : Math.floor((h - REWARD_FIRST_REDUCTION_HEIGHT) / REWARD_REDUCTION_INTERVAL) + 1;
    return Math.max(MIN_BLOCK_REWARD, REWARD_AT_START - reductions * REWARD_REDUCTION_AMOUNT);
  }

  // ---- Miner Reward Analysis helpers ----

  /**
   * Read the miner-side hashrate from the miner API response summary.
   * Returns H/s as a number, or null if unavailable.
   */
  function readMinerHashrateHps(minerData) {
    const summary = (minerData && typeof minerData === "object") ? (minerData.summary || minerData) : null;
    if (!summary) return null;

    const candidateKeys = [
      "hashrate", "hashrateHps", "hashrate_hps",
      "estimatedHashrate", "estimated_hashrate",
      "shareDerivedHashrate", "share_derived_hashrate"
    ];

    for (const key of candidateKeys) {
      const val = summary[key];
      if (val === null || val === undefined) continue;
      if (typeof val === "number" && isFinite(val) && val >= 0) return val;
    }
    return null;
  }

  /**
   * Compute estimated reward per hour/day/week given miner hashrate and network/pool context.
   * Returns { rewardPerHour, rewardPerDay, rewardPerWeek } or null if inputs are invalid.
   */
  function calculateRewards(hashrateHps, network, pool) {
    if (typeof hashrateHps !== "number" || !isFinite(hashrateHps) || hashrateHps <= 0) return null;
    const netHash = network ? network.networkHashrate : null;
    if (typeof netHash !== "number" || netHash <= 0) return null;
    const currentReward = blockRewardAtHeight(readNetworkHeight(network));
    if (currentReward === null) return null;

    const poolFeeRatio = (pool && typeof pool.feePercent === "number" && isFinite(pool.feePercent) && pool.feePercent > 0)
      ? pool.feePercent / 100
      : 0;

    const blocksPerDay = 86400 / BLOCK_TIME_SECONDS;
    const minerRewardPerBlock = currentReward * (1 - DEVELOPER_FEE_RATIO) * MINER_REWARD_RATIO * (1 - poolFeeRatio);

    const rewardPerDay = (hashrateHps / netHash) * blocksPerDay * minerRewardPerBlock;
    return {
      rewardPerHour: rewardPerDay / 24,
      rewardPerDay,
      rewardPerWeek: rewardPerDay * 7
    };
  }

  /**
   * SOURCE GUARD: Do not compute accepted rate from lifetime rejected totals.
   * Only return a rate if a reliable recent accepted-rate field is present in minerData.
   * Returns a number 0-1, or null.
   */
  function chooseMinerAcceptedRate(minerData) {
    const summary = (minerData && typeof minerData === "object") ? (minerData.summary || minerData) : null;
    if (!summary) return null;

    // Only use explicit recent accepted-rate fields – never compute from lifetime totals.
    const recentFields = ["recentAcceptedRate", "recent_accepted_rate", "acceptedRate", "accepted_rate"];
    for (const key of recentFields) {
      const val = summary[key];
      if (typeof val === "number" && isFinite(val) && val >= 0 && val <= 1) return val;
    }
    return null;
  }

  function renderSingleModeRewardAnalysis(minerResult, wallet, pool, network, price, mode) {
    if (!minerResult) return "";
    const summary = minerResult.summary || {};
    const isSolo = mode === "solo";
    const hashrateHps = readMinerHashrateHps(minerResult);
    const acceptedRate = chooseMinerAcceptedRate(minerResult);
    const pepewPrice = (price && typeof price.price === "number") ? price.price : null;

    const workersList = Array.isArray(minerResult.workers) ? minerResult.workers : [];
    const rawWorkersCount = summary.activeWorkers !== undefined && summary.activeWorkers !== null
      ? summary.activeWorkers
      : (summary.workers !== undefined && summary.workers !== null ? summary.workers : workersList.length);
    const activeWorkers = formatNumber(rawWorkersCount);
    const acceptedShares = formatNumber(summary.acceptedShares);
    const hashrateStr = hashrateHps !== null ? formatHashrate(hashrateHps) : "Unavailable";

    const title = isSolo ? "Pure SOLO Miner Analysis" : "Pool Miner Reward Analysis";

    let rows = "";
    rows += `<div><span>Wallet</span><strong>${escapeHtml(wallet)}</strong></div>`;
    rows += `<div><span>Estimated Hashrate</span><strong>${escapeHtml(hashrateStr)}</strong></div>`;
    rows += `<div><span>Active Workers</span><strong>${escapeHtml(activeWorkers)}</strong></div>`;
    rows += `<div><span>Accepted Shares</span><strong>${escapeHtml(acceptedShares)}</strong></div>`;

    if (acceptedRate !== null) {
      const ratePct = (acceptedRate * 100).toFixed(2) + "%";
      const rateNote = acceptedRate < 0.995
        ? " (below 99.5% — may reduce estimated rewards slightly)"
        : "";
      rows += `<div><span>Accepted Rate (recent)</span><strong>${escapeHtml(ratePct + rateNote)}</strong></div>`;
    } else {
      rows += `<div style="grid-column: 1 / -1;"><span>Accepted Rate</span><strong style="font-weight:400; color: var(--muted); font-size:0.9em;">Accepted-rate impact is not shown because no reliable recent accepted-rate field is available.</strong></div>`;
    }

    if (isSolo) {
      rows += `<div style="grid-column: 1 / -1;"><span>Estimated Rewards</span><strong style="font-weight:400; color: var(--muted); font-size:0.9em;">SOLO reward estimate is not shown because the future daemon-derived miner reward is not available from the public snapshot.</strong></div>`;
    } else {
      const rewards = calculateRewards(hashrateHps, network, pool);
      if (rewards) {
        const pepewHour = formatNumber(Math.round(rewards.rewardPerHour * 100) / 100);
        const pepewDay  = formatNumber(Math.round(rewards.rewardPerDay  * 100) / 100);
        const pepewWeek = formatNumber(Math.round(rewards.rewardPerWeek * 100) / 100);
        rows += `<div><span>Estimated PEPEW / Hour</span><strong>${escapeHtml(pepewHour)}</strong></div>`;
        rows += `<div><span>Estimated PEPEW / Day</span><strong>${escapeHtml(pepewDay)}</strong></div>`;
        rows += `<div><span>Estimated PEPEW / Week</span><strong>${escapeHtml(pepewWeek)}</strong></div>`;

        if (pepewPrice !== null) {
          const usdtDay  = "$" + (rewards.rewardPerDay  * pepewPrice).toFixed(2);
          const usdtWeek = "$" + (rewards.rewardPerWeek * pepewPrice).toFixed(2);
          rows += `<div><span>Estimated USDT / Day</span><strong>${escapeHtml(usdtDay)}</strong></div>`;
          rows += `<div><span>Estimated USDT / Week</span><strong>${escapeHtml(usdtWeek)}</strong></div>`;
        }
      } else {
        rows += `<div style="grid-column: 1 / -1;"><span>Estimated Rewards</span><strong style="font-weight:400; color: var(--muted); font-size:0.9em;">Reward estimates unavailable — network hashrate or miner hashrate data is missing. May fluctuate with pool luck and current network hashrate.</strong></div>`;
      }
    }

    const footerNote = isSolo
      ? "* Pure SOLO mining. Net miner reward (100% minus SOLO fee) is paid directly to the block finder upon block confirmation (101 confirmations)."
      : "* Estimated only. Based on current activity: observed hashrate, current network hashrate, and pool settings. Actual results may fluctuate with pool luck, network hashrate changes, and accepted share activity. Not a guaranteed or pending payout figure.";

    return `
      <section class="panel" style="margin-top: 1.25rem;">
        <p class="eyebrow">Wallet-Specific</p>
        <h3>${escapeHtml(title)}</h3>
        <div class="metric-grid">
          ${rows}
        </div>
        <p class="muted small-gap" style="font-size: 0.82rem; margin-top: 1rem; line-height: 1.4;">
          ${footerNote}
        </p>
      </section>`;
  }

  /**
   * Render Miner Reward Analysis into #miner-reward-analysis.
   * Supports mode-aware rendering for Pool, SOLO, or both.
   */
  function renderMinerRewardAnalysis(poolResult, soloResult, wallet, pool, network, price, activeInfo) {
    const container = document.getElementById("miner-reward-analysis");
    if (!container) return;

    const { isPoolActive, isSoloActive, poolFound, soloFound } = activeInfo || {};

    let html = "";
    if (isPoolActive && isSoloActive) {
      html += renderSingleModeRewardAnalysis(poolResult, wallet, pool, network, price, "pool");
      html += renderSingleModeRewardAnalysis(soloResult, wallet, pool, network, price, "solo");
    } else if (isSoloActive) {
      html += renderSingleModeRewardAnalysis(soloResult, wallet, pool, network, price, "solo");
    } else if (isPoolActive) {
      html += renderSingleModeRewardAnalysis(poolResult, wallet, pool, network, price, "pool");
    } else if (soloFound) {
      html += renderSingleModeRewardAnalysis(soloResult, wallet, pool, network, price, "solo");
    } else if (poolFound) {
      html += renderSingleModeRewardAnalysis(poolResult, wallet, pool, network, price, "pool");
    }

    container.innerHTML = html;
  }

  function updateCalculator(network, pepewUsdtPrice, pool) {
    const hashrateInput = document.getElementById("calc-hashrate");
    const unitSelect = document.getElementById("calc-unit");
    if (!hashrateInput || !unitSelect) return;

    const hashrateVal = parseFloat(hashrateInput.value);
    const unitVal = unitSelect.value;

    const netHash = network ? network.networkHashrate : null;
    const currentReward = blockRewardAtHeight(readNetworkHeight(network));
    const isNetValid = (typeof netHash === "number" && netHash > 0);

    if (isNaN(hashrateVal) || hashrateVal < 0 || !isNetValid || currentReward === null) {
      setText("calc-pepew-hour", "-");
      setText("calc-pepew-day", "-");
      setText("calc-pepew-week", "-");
      setText("calc-usdt-day", "Price unavailable");
      setText("calc-usdt-week", "Price unavailable");

      return;
    }

    let userHashrateHps = hashrateVal;
    if (unitVal === "KH") {
      userHashrateHps = hashrateVal * 1000;
    } else if (unitVal === "MH") {
      userHashrateHps = hashrateVal * 1000000;
    }

    const poolFeeRatio = (pool && typeof pool.feePercent === "number" && isFinite(pool.feePercent) && pool.feePercent > 0)
      ? pool.feePercent / 100
      : 0;

    const blocksPerDay = 86400 / BLOCK_TIME_SECONDS;
    const minerRewardPerBlock = currentReward * (1 - DEVELOPER_FEE_RATIO) * MINER_REWARD_RATIO * (1 - poolFeeRatio);

    const rewardPerDay = (userHashrateHps / netHash) * blocksPerDay * minerRewardPerBlock;
    const rewardPerHour = rewardPerDay / 24;
    const rewardPerWeek = rewardPerDay * 7;

    setText("calc-pepew-hour", formatNumber(Math.round(rewardPerHour * 100) / 100));
    setText("calc-pepew-day", formatNumber(Math.round(rewardPerDay * 100) / 100));
    setText("calc-pepew-week", formatNumber(Math.round(rewardPerWeek * 100) / 100));

    let usdtPerDayStr = "Price unavailable";
    let usdtPerWeekStr = "Price unavailable";
    let usdtPerDayVal = null;

    if (pepewUsdtPrice !== null) {
      const usdtPerDay = rewardPerDay * pepewUsdtPrice;
      const usdtPerWeek = rewardPerWeek * pepewUsdtPrice;
      usdtPerDayStr = "$" + usdtPerDay.toFixed(2);
      usdtPerWeekStr = "$" + usdtPerWeek.toFixed(2);
      usdtPerDayVal = usdtPerDay;
    }

    setText("calc-usdt-day", usdtPerDayStr);
    setText("calc-usdt-week", usdtPerWeekStr);
  }
  async function renderDashboard(config) {
    renderDeploymentBaselineNote(null);
    fetchOptionalHealth(config).then(renderDeploymentBaselineNote);

    // Shared object to keep track of loaded values dynamically
    const dashboardData = {
      network: null,
      pool: null,
      price: null
    };

    // Initialize DOM state immediately with neutral/fallback/default values
    const hashrateInput = document.getElementById("calc-hashrate");
    const unitSelect = document.getElementById("calc-unit");

    // Load values defensively from localStorage
    let storedHashrate = localStorage.getItem("calc_hashrate");
    let storedUnit = localStorage.getItem("calc_unit");

    let parsedHashrate = parseFloat(storedHashrate);
    if (isNaN(parsedHashrate) || parsedHashrate < 0) {
      parsedHashrate = 100;
    }
    if (storedUnit !== "H" && storedUnit !== "KH" && storedUnit !== "MH") {
      storedUnit = "KH";
    }

    if (hashrateInput) {
      hashrateInput.value = parsedHashrate;
    }
    if (unitSelect) {
      unitSelect.value = storedUnit;
    }

    // Bind event listeners immediately so user can interact right away
    if (hashrateInput && unitSelect) {
      const runCalc = () => {
        // Store values on change/input
        localStorage.setItem("calc_hashrate", hashrateInput.value);
        localStorage.setItem("calc_unit", unitSelect.value);
        updateCalculator(dashboardData.network, dashboardData.price, dashboardData.pool);
      };
      hashrateInput.addEventListener("input", runCalc);
      unitSelect.addEventListener("change", runCalc);
    }

    // Run initial calculator update (will render neutral/empty/fallback status)
    updateCalculator(null, null, null);

    // Fetch APIs in parallel, catching errors gracefully so we never crash/block
    let pool = {};
    let network = {};
    let blocks = { items: [] };
    let payments = { items: [] };
    let operatorStatus = null;
    let priceData = null;

    try {
      const [poolRes, networkRes, blocksRes, paymentsRes, operatorStatusRes, priceRes, soloRes] = await Promise.all([
        fetchJson(`${config.apiBaseUrl}/pool/summary`).catch(() => ({})),
        fetchJson(`${config.apiBaseUrl}/network/summary`).catch(() => ({})),
        fetchJson(`${config.apiBaseUrl}/blocks`).catch(() => ({ items: [] })),
        fetchJson(`${config.apiBaseUrl}/payments`).catch(() => ({ items: [] })),
        fetchJson(`${config.apiBaseUrl}/operator-status`).catch(() => null),
        fetchJson(`${config.apiBaseUrl}/price/pepew-usdt`).catch(() => null),
        fetchJson(`${config.apiBaseUrl}/solo/summary`).catch(() => ({}))
      ]);
      pool = poolRes;
      network = networkRes;
      blocks = blocksRes;
      payments = paymentsRes;
      operatorStatus = operatorStatusRes;
      priceData = priceRes;
      const soloSummary = soloRes || {};
      setText("solo-hashrate", formatHashrate(soloSummary.hashrate || 0));
      setText("solo-miners", formatNumber(soloSummary.miners || 0));
      setText("solo-workers", formatNumber(soloSummary.workers || 0));
      setText("solo-blocks-found", formatNumber(soloSummary.blocksFound || soloSummary.blocks || 0));
    } catch (_err) {
      // Gracefully continue with defaults
    }

    // Update shared dashboardData object
    dashboardData.network = network;
    dashboardData.pool = pool;
    dashboardData.price = (priceData && typeof priceData.price === "number") ? priceData.price : null;

    const algoDisplay = (pool.algorithm && pool.algorithm.includes("hoohash")) ? "hoohash-pepew / hoohashv110-pepew" : (pool.algorithm || "hoohashv110-pepew");
    setText("algorithm", algoDisplay);
    setPoolStatus(pool.poolStatus);
    setText("pool-hashrate", formatHashrate(readPoolHashrateHps(pool)));
    setText("active-miners", formatNumber(pool.activeMiners));
    setText("active-workers", formatNumber(pool.activeWorkers));
    setText("last-block-time", formatDate(pool.lastBlockFoundAt));
    setText("network-height", formatNumber(network.height));
    setText("network-difficulty", formatNumber(network.difficulty));
    setText("network-hashrate", formatHashrate(network.networkHashrate));
    setText("network-sync", network.synced ? "Synced" : "Syncing");
    renderOperatorStatus(operatorStatus);

    const stratumEndpoint = pool.stratum ? `stratum+tcp://${pool.stratum.host}:${pool.stratum.port}` : "stratum+tcp://pool.pepepow.net:39333";
    setText("stratum-endpoint", stratumEndpoint);

    // PEPEPOW Mining Radar
    const netHash = network.networkHashrate;
    const poolHash = readPoolHashrateHps(pool);

    const isNetValid = (typeof netHash === "number" && netHash > 0);
    const isPoolValid = (typeof poolHash === "number" && isFinite(poolHash) && poolHash >= 0);

    setText("radar-network-hashrate", isNetValid ? formatHashrate(netHash) : "Unavailable");
    setText("radar-pool-hashrate", isPoolValid ? formatHashrate(poolHash) : "Unavailable");

    if (isNetValid && isPoolValid) {
      const poolShare = poolHash / netHash;
      const unseenHashrate = Math.max(netHash - poolHash, 0);

      let visibility = "Unavailable";
      let variance = "Unavailable";

      if (poolShare < 0.05) {
        visibility = "Low";
        variance = "High";
      } else if (poolShare < 0.15) {
        visibility = "Medium";
        variance = "Medium";
      } else {
        visibility = "Good";
        variance = "Lower";
      }

      setText("radar-pool-share", (poolShare * 100).toFixed(2) + "%");
      setText("radar-unseen-hashrate", formatHashrate(unseenHashrate));
      setText("radar-visibility-signal", visibility);
      setText("radar-reward-variance", variance);
    } else {
      setText("radar-pool-share", "Unavailable");
      setText("radar-unseen-hashrate", "Unavailable");
      setText("radar-visibility-signal", "Unavailable");
      setText("radar-reward-variance", "Unavailable");
    }

    // Run calculator update now that summary/network/price data is loaded
    updateCalculator(dashboardData.network, dashboardData.price, dashboardData.pool);

    setHtml(
      "recent-blocks",
      renderCards(blocks.items.slice(0, 3), [
        { key: "height", label: "Height", render: (val) => renderValueWithCopyAndExplorer(val, "block") },
        { key: "hash", label: "Block hash", render: (val) => renderValueWithCopyAndExplorer(val, "block") },
        { key: "status", label: "Status", render: renderStatusLabel },
        { key: "foundAt", label: "Time", render: formatDate }
      ], "No network blocks tracked in this snapshot window yet.")
    );

    setHtml(
      "recent-payments",
      renderCards(payments.items.slice(0, 3), [
        { key: "wallet", label: "Wallet", render: (val) => renderValueWithCopyAndExplorer(val, "address") },
        { key: "txid", label: "TxID", render: (val) => renderValueWithCopyAndExplorer(val, "txid") },
        { key: "amount", label: "Amount", render: formatNumber },
        { key: "paidAt", label: "Time", render: formatDate }
      ], "No manual payment records are currently available in the public snapshot.")
    );
  }

  const WORKER_FILTER_KEY = "pepepow_worker_filters";

  function readWorkerFilters() {
    try {
      const saved = JSON.parse(localStorage.getItem(WORKER_FILTER_KEY)) || {};
      return { hideOffline: saved.hideOffline !== false, days: [0, 7, 30].includes(saved.days) ? saved.days : 7 };
    } catch (_error) {
      return { hideOffline: true, days: 7 };
    }
  }

  function filterMinerWorkers(workers, filters, activeWindowSeconds, now = Date.now()) {
    return workers.filter((worker) => {
      if (!worker || typeof worker !== "object") return false;
      const lastShare = Date.parse(worker.lastShareAt);
      const age = Number.isFinite(lastShare) ? Math.max(0, now - lastShare) : Infinity;
      if (filters.days > 0 && age > filters.days * 86400000) return false;
      return !filters.hideOffline || age <= activeWindowSeconds * 1000;
    });
  }

  function renderWorkerTable(workers, filters, activeWindowSeconds) {
    const visible = filterMinerWorkers(workers, filters, activeWindowSeconds);
    return `<p class="muted">${visible.length} of ${workers.length} workers match these filters.</p>` + renderTable(visible, [
      { key: "name", label: "Worker" },
      { key: "acceptedShares", label: "Accepted shares", render: formatNumber },
      { key: "hashrate", label: "Estimated hashrate", render: formatHashrate },
      { key: "lastShareAt", label: "Last Share", render: formatDate }
    ], "No workers match these filters.", { limit: Math.max(1, visible.length) });
  }

  async function lookupMiner(config, wallet) {
    // Fetch miner data plus supporting context in parallel
    const [result, soloResult, pool, network, priceData, allPayments] = await Promise.all([
      fetchJson(`${config.apiBaseUrl}/miner/${encodeURIComponent(wallet)}`).catch(() => ({ found: false })),
      fetchJson(`${config.apiBaseUrl}/solo/miner/${encodeURIComponent(wallet)}`).catch(() => ({ found: false })),
      fetchJson(`${config.apiBaseUrl}/pool/summary`).catch(() => ({})),
      fetchJson(`${config.apiBaseUrl}/network/summary`).catch(() => ({})),
      fetchJson(`${config.apiBaseUrl}/price/pepew-usdt`).catch(() => null),
      fetchJson(`${config.apiBaseUrl}/payments`).catch(() => ({ items: [] }))
    ]);

    const workerFilters = readWorkerFilters();
    const activeWindowSeconds = Number(pool.activityWindowSeconds) > 0 ? Number(pool.activityWindowSeconds) : 900;
    let htmlContent = `<div class="worker-filters">
      <label><input id="hide-offline-workers" type="checkbox"${workerFilters.hideOffline ? " checked" : ""}> Hide Offline Workers</label>
      <label>Worker list history <select id="worker-history-days">
        <option value="7"${workerFilters.days === 7 ? " selected" : ""}>7 days</option>
        <option value="30"${workerFilters.days === 30 ? " selected" : ""}>30 days</option>
        <option value="0"${workerFilters.days === 0 ? " selected" : ""}>All available</option>
      </select></label>
      <p class="muted">Offline = no accepted share in the last ${escapeHtml(formatNumber(activeWindowSeconds / 60))} minutes. History is measured from Last Share. Filters only affect worker lists; wallet statistics, blocks and payments are preserved. Workers reappear after submitting a new share.</p>
    </div>`;

    const poolFound = result && result.found;
    const soloFound = soloResult && soloResult.found;

    const poolHashrate = readMinerHashrateHps(result) || 0;
    const poolWorkersCount = (result && result.summary && typeof result.summary.activeWorkers === "number") ? result.summary.activeWorkers : 0;
    const isPoolActive = poolFound && (poolHashrate > 0 || poolWorkersCount > 0);

    const soloHashrate = readMinerHashrateHps(soloResult) || 0;
    const soloWorkersCount = (soloResult && soloResult.summary && (typeof soloResult.summary.activeWorkers === "number" || typeof soloResult.summary.workers === "number"))
      ? (soloResult.summary.activeWorkers || soloResult.summary.workers)
      : (Array.isArray(soloResult.workers) ? soloResult.workers.filter((w) => w && w.hashrate > 0).length : 0);
    const isSoloActive = soloFound && (soloHashrate > 0 || soloWorkersCount > 0);

    if (!poolFound && !soloFound) {
      htmlContent += `<div class="empty-state"><strong>No active miner data found for ${escapeHtml(wallet)}.</strong><p class="muted">Miner statistics are generated from active share submissions and are only retained while there is active mining activity within the snapshot tracking window. If you just started mining, it may take up to a minute for your first accepted share to appear here.</p><a class="button" href="/connect.html">How to start mining</a></div>`;
    } else {
      if (poolFound) {
        htmlContent += `<h2 style="margin-bottom:0.75rem;">POOL MINING</h2>`;
        const summary = result.summary || {};
        const workers = Array.isArray(result.workers) ? result.workers : [];

        htmlContent += renderMinerSummaryMetrics([
          {
            label: "Active Workers",
            value: formatNumber(summary.activeWorkers)
          },
          {
            label: "Estimated Hashrate",
            value: formatHashrate(summary.hashrate),
            note: "Pool-side estimate from accepted shares, not the miner's exact local GPU hashrate."
          },
          {
            label: "Accepted Shares",
            value: formatNumber(summary.acceptedShares),
            note: "Shares accepted by the pool. This does not imply a confirmed block or recorded payment."
          },
          {
            label: "Last Share",
            value: formatDate(summary.lastShareAt)
          }
        ]);

        htmlContent += "<h3>Workers</h3>";
        htmlContent += `<div id="pool-worker-list">${renderWorkerTable(workers, workerFilters, activeWindowSeconds)}</div>`;

        const apiPayments = paymentsForWallet(allPayments, wallet);
        const recentPayments = Array.isArray(result.recentPayments) ? result.recentPayments : [];
        minerRecordedPayments = apiPayments.length > 0 ? apiPayments : recentPayments;
        minerRecordedPaymentsPage = 0;

        htmlContent += "<h3>Recorded payments</h3>";
        htmlContent += `<div id="miner-recorded-payments">${renderMinerRecordedPayments()}</div>`;
      }

      if (soloFound) {
        htmlContent += `<h2 style="margin-top:2rem; margin-bottom:0.75rem;">PURE SOLO MINING</h2>`;
        const soloSummary = soloResult.summary || {};
        const soloWorkers = Array.isArray(soloResult.workers) ? soloResult.workers : [];
        const soloBlocks = Array.isArray(soloResult.blocks) ? soloResult.blocks : [];
        const soloPayments = Array.isArray(soloResult.payments) ? soloResult.payments : [];

        htmlContent += renderMinerSummaryMetrics([
          {
            label: "SOLO Workers",
            value: formatNumber(soloSummary.workers || soloWorkers.length)
          },
          {
            label: "SOLO Estimated Hashrate",
            value: formatHashrate(soloSummary.hashrate),
            note: "SOLO stratum estimated hashrate from accepted shares."
          },
          {
            label: "SOLO Blocks Found",
            value: formatNumber(soloSummary.blocksFound || soloBlocks.length),
            note: "Blocks mined directly by this wallet on port 39334."
          }
        ]);

        htmlContent += "<h3>SOLO Workers</h3>";
        htmlContent += `<div id="solo-worker-list">${renderWorkerTable(soloWorkers, workerFilters, activeWindowSeconds)}</div>`;

        if (soloBlocks.length > 0) {
          htmlContent += "<h3>SOLO Blocks Found</h3>";
          htmlContent += renderTable(soloBlocks, [
            { key: "height", label: "Height", render: (val) => renderValueWithCopyAndExplorer(val, "block") },
            { key: "hash", label: "Block Hash", render: (val) => renderValueWithCopyAndExplorer(val, "block") },
            { key: "lifecycleStatus", label: "Status", render: renderStatusLabel },
            { key: "confirmations", label: "Confirmations", render: renderOptionalNumber },
            { key: "timestamp", label: "Time", render: formatDate }
          ]);
        }

        htmlContent += "<h3>Recorded SOLO Payments</h3>";
        if (soloPayments.length > 0) {
          htmlContent += renderTable(soloPayments, [
            { key: "wallet", label: "Wallet", render: (val) => renderValueWithCopyAndExplorer(val, "address") },
            { key: "paidAt", label: "Paid", render: (_val, item) => formatDate(item.paidAt || item.timestamp) },
            { key: "amount", label: "Amount", render: formatNumber },
            { key: "txid", label: "TxID", render: (val) => renderValueWithCopyAndExplorer(val, "txid") },
            { key: "blockHeight", label: "Blocks", render: renderPaymentBlocks },
            { key: "confirmations", label: "Confirms", render: renderOptionalNumber }
          ]);
        } else {
          htmlContent += `<div class="empty-state"><strong>No SOLO payments recorded yet</strong><p class="muted">SOLO candidates pay 100% net miner reward upon block confirmation (101 confirmations).</p></div>`;
        }
      }

      renderMinerRewardAnalysis(result, soloResult, wallet, pool, network, priceData, { isPoolActive, isSoloActive, poolFound, soloFound });
    }

    setHtml("miner-result", htmlContent);
    const hideOffline = document.getElementById("hide-offline-workers");
    const historyDays = document.getElementById("worker-history-days");
    const updateWorkers = () => {
      const filters = { hideOffline: hideOffline.checked, days: Number(historyDays.value) };
      try { localStorage.setItem(WORKER_FILTER_KEY, JSON.stringify(filters)); } catch (_error) { /* Storage is optional. */ }
      setHtml("pool-worker-list", renderWorkerTable(Array.isArray(result.workers) ? result.workers : [], filters, activeWindowSeconds));
      setHtml("solo-worker-list", renderWorkerTable(Array.isArray(soloResult.workers) ? soloResult.workers : [], filters, activeWindowSeconds));
    };
    if (hideOffline && historyDays) {
      hideOffline.addEventListener("change", updateWorkers);
      historyDays.addEventListener("change", updateWorkers);
    }
  }

  // ---- Miner wallet persistence (isolated to renderMiner) ----

  const MINER_LOOKUP_STORAGE_KEY = "pepepow_miner_lookup_wallet";

  function safeGetLastMinerLookupWallet() {
    try {
      const value = localStorage.getItem(MINER_LOOKUP_STORAGE_KEY);
      return value && isLikelyPepepowAddress(value) ? value : "";
    } catch (_error) {
      return "";
    }
  }

  function safeSetLastMinerLookupWallet(wallet) {
    try {
      if (wallet && isLikelyPepepowAddress(wallet)) {
        localStorage.setItem(MINER_LOOKUP_STORAGE_KEY, wallet);
      }
    } catch (_error) {
      // Ignore storage failures.
    }
  }

  function safeClearLastMinerLookupWallet() {
    try {
      localStorage.removeItem(MINER_LOOKUP_STORAGE_KEY);
    } catch (_error) {
      // Ignore storage failures.
    }
  }

  async function renderMiner(config) {
    const form = document.getElementById("miner-form");
    const input = document.getElementById("wallet-input");

    if (!form || !input) {
      return;
    }

    const savedWallet = safeGetLastMinerLookupWallet();
    if (!input.value.trim() && savedWallet) {
      input.value = savedWallet;
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const wallet = input.value.trim();
      if (!wallet) {
        safeClearLastMinerLookupWallet();
        setHtml("miner-result", '<div class="empty-state"><strong>Enter a PEPEPOW wallet address to check miner status.</strong><p class="muted">Data will appear after the pool receives accepted shares.</p><a class="button" href="/connect.html">How to start mining</a></div>');
        return;
      }
      safeSetLastMinerLookupWallet(wallet);
      setHtml("miner-result", '<div class="muted">Loading miner data...</div>');
      try {
        await lookupMiner(config, wallet);
      } catch (error) {
        setHtml("miner-result", `<div class="error">${error.message}</div>`);
      }
    });

    if (input.value.trim()) {
      await lookupMiner(config, input.value.trim());
    }
  }

  async function renderConnect(config) {
    const pool = await fetchJson(`${config.apiBaseUrl}/pool/summary`);
    const endpoint = `stratum+tcp://${pool.stratum.host}:${pool.stratum.port}`;
    const sampleCommand =
      `./miner --algo hoohash-pepew --server ${endpoint} --user YOUR_WALLET.worker01 --pass x`;

    setText("connect-algorithm", "hoohash-pepew / hoohashv110-pepew");
    setText("connect-endpoint", endpoint);
    setHtml("sample-command", escapeHtml(sampleCommand).replace("YOUR_WALLET", '<mark>YOUR_WALLET</mark>'));

    setupCopyButton("copy-endpoint-btn", "connect-endpoint");
    setupCopyButton("copy-solo-endpoint-btn", "connect-solo-endpoint");
  }

  async function run() {
    setActiveNav();
    setupInlineCopyButtons();
    document.addEventListener("click", (event) => {
      const button = event.target.closest("[data-miner-payments-page]");
      if (!button || button.disabled) return;
      minerRecordedPaymentsPage = Number(button.getAttribute("data-miner-payments-page"));
      setHtml("miner-recorded-payments", renderMinerRecordedPayments());
    });
    const page = document.body.dataset.page;
    const config = await loadRuntimeConfig();

    try {
      if (page === "home" || page === "dashboard") {
        await renderDashboard(config);
        setupCopyButton("copy-stratum-btn", "stratum-endpoint");
      } else if (page === "miner") {
        await renderMiner(config);
      } else if (page === "connect") {
        await renderConnect(config);
        setupCopyButton("copy-endpoint-btn", "connect-endpoint");
        setupCopyButton("copy-command-btn", "sample-command");
      }
    } catch (error) {
      document.querySelectorAll(".list-state").forEach((node) => {
        node.innerHTML = `<div class="error">${error.message}</div>`;
      });
      const statusNode = document.getElementById("pool-status");
      if (statusNode) {
        statusNode.textContent = "API unavailable";
      }
    }
  }

  document.addEventListener("DOMContentLoaded", run);
})();