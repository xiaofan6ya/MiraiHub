"""小浣熊中继页 HTML 模板（内联，不落盘）。

页面职责（照 Bohrium 的中继页形态）：
  1. 把官方 `/authorize` 嵌成 iframe，用户在里面点「确认」；
  2. 监听 iframe 回跳 —— 官方会 `location.assign(redirect?code=…&state=…)`，
     redirect 指回本页，所以回跳落在本页 URL 上；脚本读出 `?code=`；
  3. 把 code POST 给 `/api/raccoon/auth/claim`；
  4. 兜底：换票失败时，让用户在已登录的浏览器里把 IAM token 贴过来。

## CSP

全局对 `/api/*` 的 HTML 下发 `script-src 'self'`，内联脚本会被拦。
路由层用 `setdefault` 下发一条带 nonce 的 CSP 放开它（与 Bohrium 同款）。
"""

TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>小浣熊授权登录</title>
<style>
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: #f6f7f9;
    font: 13px/1.55 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
    color: #1f2328;
  }
  body { display: flex; flex-direction: column; align-items: center; }
  /*
   * 顶部安全区：壳（Android WebView / iOS）在状态栏下面画页面，header 不躲开就会
   * 被状态栏压住 —— 表现为标题看不清、右上角关闭按钮点不动。viewport-fit=cover
   * 让 env(safe-area-inset-top) 有值，这里把它一次性吃进 padding。
   */
  header {
    width: 100%; box-sizing: border-box;
    padding: calc(14px + env(safe-area-inset-top, 0px)) 18px 14px;
    background: #fff; border-bottom: 1px solid #e8eaed;
    display: flex; align-items: center; gap: 10px;
  }
  header b { font-size: 14px; font-weight: 600; flex: none; }
  header span { color: #6b7280; font-size: 12px; flex: 1 1 auto; min-width: 0; }
  /* 关闭按钮独立成块并抬高触控区，避免与状态栏/标题抢位置。 */
  #close {
    flex: none; width: 32px; height: 32px; margin-left: 8px;
    display: grid; place-items: center;
    border: 1px solid #d5d9e0; border-radius: 50%;
    background: #fff; color: #374151; font-size: 15px; line-height: 1;
    cursor: pointer; -webkit-app-region: no-drag;
  }
  #close:active { background: #f3f4f6; }
  #stage {
    flex: 1 1 auto; width: 100%; max-width: 560px; margin: 14px auto;
    position: relative; background: #fff; border-radius: 12px;
    box-shadow: 0 4px 20px rgba(16,24,40,.08);
    overflow: hidden; min-height: 520px;
  }
  #login { width: 100%; height: 100%; min-height: 520px; border: 0; display: block; }
  #bar {
    max-width: 560px; width: 100%; box-sizing: border-box;
    margin: 0 auto 14px; padding: 10px 14px; text-align: center;
    font-size: 12.5px; color: #374151; background: #fff;
    border: 1px solid #e8eaed; border-radius: 10px;
  }
  #bar.ok { color: #065f46; background: #ecfdf5; border-color: #a7f3d0; }
  #bar.err { color: #991b1b; background: #fef2f2; border-color: #fecaca; }
  #bar button {
    margin-left: 8px; padding: 3px 10px; font-size: 12px; cursor: pointer;
    border: 1px solid #d5d9e0; border-radius: 6px; background: #fff; color: #374151;
  }
  #fallback { display: none; }
  #fallback.show { display: block; }
  textarea {
    width: 100%; box-sizing: border-box; min-height: 68px; padding: 8px;
    border: 1px solid #d5d9e0; border-radius: 8px; font-size: 12px;
    font-family: ui-monospace, Consolas, monospace;
  }
  code { background: #f3f4f6; padding: 1px 5px; border-radius: 3px; }
  .row { margin-top: 8px; display: flex; gap: 8px; align-items: center; }
  button.primary {
    padding: 7px 14px; border-radius: 8px; border: 1px solid #2563eb;
    background: #2563eb; color: #fff; cursor: pointer; font-size: 12px;
  }
</style>
</head>
<body>
<header>
  <b>商汤小浣熊 · 授权登录</b>
  <span>在下方页面登录并点「确认」，成功后会自动入池</span>
  <button type="button" id="close" aria-label="关闭">×</button>
</header>

<div id="stage">
  <iframe id="login" src="__LOGIN_URL__" title="小浣熊授权"></iframe>
</div>

<div id="bar">正在等待授权页面加载…</div>

<div id="bar2" style="display:none;max-width:560px;width:100%;margin:0 auto 14px;box-sizing:border-box;padding:0 14px">
  <div id="fallback" class="show">
    <p style="margin:0 0 8px;color:#6b7280;font-size:12px">
      自动检测超时时的备用方式：在**已登录小浣熊**的浏览器标签页里按 F12 →
      Console，执行 <code>document.cookie.match(/xhx_token=([^;]+)/)[1]</code>，
      把结果粘到下面。
    </p>
    <textarea id="token" placeholder="xhx_token 的值（eyJ…）"></textarea>
    <div class="row"><button class="primary" id="submit">提交</button></div>
  </div>
</div>

<script nonce="__NONCE__">
(function () {
  var SID = "__SID__", KEY = "__KEY__", STAGE = "__STAGE__";
  var $ = function (id) { return document.getElementById(id); };
  var submitted = false, claimed = false, order = 0, lastCred = null;

  /*
   * 关闭按钮：优先关掉本窗口（window.open 开出来的）。
   * 若页面是被同窗口打开的（壳里 <a href> 跳转 / 直接访问），window.close()
   * 会被浏览器静默拒绝 —— 这时退回到「返回上一页」，再不行就提示用户。
   */
  function closeSelf() {
    try { window.close(); } catch (e) { /* 忽略 */ }
    setTimeout(function () {
      try {
        if (window.opener || history.length <= 1) { history.back(); return; }
        history.back();
      } catch (e) { /* 忽略 */ }
      setBar("授权页可以关掉了，回到控制台看看账号是否已入池。");
    }, 120);
  }
  var closeBtn = $("close");
  if (closeBtn) closeBtn.onclick = closeSelf;

  function setBar(text, kind) {
    var bar = $("bar");
    bar.textContent = text || "";
    bar.className = kind || "";
  }
  function setBarRetry(text) {
    var bar = $("bar");
    bar.textContent = (text || "") + " ";
    bar.className = "err";
    var btn = document.createElement("button");
    btn.textContent = "改用粘贴";
    btn.onclick = function () {
      $("bar2").style.display = "block";
      $("fallback").className = "show";
    };
    bar.appendChild(btn);
  }

  function looksLikeToken(t) {
    t = String(t || "").trim();
    if (t.length < 60) return false;
    var p = t.split(".");
    return p.length === 3 && p[0].length > 8 && p[1].length > 8;
  }
  function looksLikeCode(c) {
    c = String(c || "").trim();
    return c.length >= 8;
  }

  function submit(payload) {
    if (claimed) return true;
    if (!payload || (!looksLikeToken(payload.token) && !looksLikeCode(payload.code))) return false;
    if (submitted) { lastCred = payload; return true; }
    var mine = ++order;
    submitted = true;
    lastCred = payload;
    setBar("正在完成授权…");

    // ---------------------------------------------------------------
    // 浏览器侧先自己换一次票（真无感的关键）
    //
    // 官方把 IAM token 写在 `xhx_token` cookie 上，域是 `.xiaohuanxiong.com`
    // （bundle 实测：`Domain=.${hostname 后两段}`，SameSite=Lax，无 HttpOnly）。
    //
    // 这意味着：**只要本页与官方同域**（例如反代到 xiaohuanxiong.com 的子
    // 路径、或部署方把网关挂在同域下），`document.cookie` 就能直接读到
    // `xhx_token` —— 那就是可用的 IAM token，**连 code 都不用换**。
    //
    // 跨域时读不到 cookie，且 authorization_code 换票强制人机验证
    // （实测 400/100006），所以退回到「把 code 交给服务器尝试」。
    // 两条路都走，谁先成谁算 —— 用户只需要点一次「确认」。
    // ---------------------------------------------------------------
    var cookieToken = readCookieToken();
    if (looksLikeToken(cookieToken)) {
      postClaim({ token: cookieToken }, mine);
      return true;
    }
    if (payload.code) {
      browserExchange(payload.code).then(function (tok) {
        if (looksLikeToken(tok)) { postClaim({ token: tok }, mine); return; }
        postClaim(payload, mine);
      });
      return true;
    }
    postClaim(payload, mine);
    return true;
  }

  /** 读 `.xiaohuanxiong.com` 域下的 IAM token cookie（同域部署时有效）。 */
  function readCookieToken() {
    try {
      var m = document.cookie.match(/(?:^|;\s*)xhx_token=([^;]+)/);
      if (m) return decodeURIComponent(m[1]);
    } catch (e) {}
    return "";
  }

  /**
   * 浏览器侧换票：带 cookie 调官方 `authorization_code`。
   *
   * 只在同域（cookie 会被自动带上）时有效；跨域时浏览器不会发 cookie，
   * 网关也拿不到 —— 这正是「跨域无感不可行」的那条硬约束，不能假装能行。
   */
  function browserExchange(code) {
    if (!code) return Promise.resolve("");
    return fetch("https://xiaohuanxiong.com/api/web/auth/v1/authorization_code", {
      method: "POST",
      credentials: "include",
      headers: { "Content-Type": "application/json", "Accept": "application/json" },
      body: JSON.stringify({ authorization_code: code, code: code }),
    }).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (d) {
      var data = (d && d.data) || d || {};
      return String(data.access_token || data.token || data.iam_token || "");
    }).catch(function () { return ""; });
  }

  function postClaim(payload, mine) {
    fetch("/api/raccoon/auth/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify(Object.assign({ sid: SID, k: KEY }, payload)),
    }).then(function (r) {
      return r.json().catch(function () { return {}; })
        .then(function (d) { return { status: r.status, data: d }; });
    }).then(function (res) {
      var d = res.data || {};
      if (d && d.ok) {
        claimed = true;
        setBar("授权成功，已入池。可以关闭此窗口了。", "ok");
        try { window.opener && window.opener.postMessage({ type: "raccoon-auth-done" }, "*"); } catch (e) {}
        setTimeout(function () { try { window.close(); } catch (e) {} }, 1200);
        return true;
      }
      submitted = false;
      if (mine !== order && lastCred && lastCred !== payload) { submit(lastCred); return false; }
      var msg = (d && (d.error || d.detail)) || "服务器没有接受这次授权";
      setBarRetry(msg);
      return false;
    }).catch(function (err) {
      submitted = false;
      setBarRetry("网络错误：" + String(err).slice(0, 60));
      return false;
    });
  }

  // ---- 从 URL 里读授权回调带的 code（redirect 指回本页）----
  function codeFromLocation() {
    try {
      var u = new URL(window.location.href);
      return {
        code: u.searchParams.get("code") || u.searchParams.get("authorization_code") || "",
        state: u.searchParams.get("state") || "",
      };
    } catch (e) { return { code: "", state: "" }; }
  }

  // ---- 也监听 iframe 内的跳转（部分情况下回跳发生在 iframe 内）----
  var iframe = $("login");
  var polledCode = "";
  function watchIframe() {
    var url = "";
    try {
      // 同源时能拿到；跨域会抛，这是预期
      url = iframe.contentWindow.location.href || "";
    } catch (e) { url = ""; }
    if (url && url.indexOf("code=") >= 0) {
      try {
        var u = new URL(url);
        var c = u.searchParams.get("code") || "";
        if (c && c !== polledCode) { polledCode = c; submit({ code: c }); }
      } catch (e) {}
    }
    // 跨域拿不到 URL 时，靠 onload 事件与下面的 URL 检查兜底
  }
  iframe.addEventListener("load", function () {
    setTimeout(watchIframe, 150);
  });

  // ---- 主路径：本页 URL 上出现 code（官方 location.assign 回跳到本页）----
  var first = codeFromLocation();
  if (first.code) {
    setBar("收到授权码，正在完成授权…");
    submit({ code: first.code });
  } else if (STAGE === "2") {
    setBar("正在收取账号…");
  } else {
    setBar("请在页面里登录并点「确认」授权");
  }

  // 定时复查（回跳可能改 URL 但不触发 reload）
  setInterval(function () {
    if (claimed) return;
    // 同域部署时，cookie 一出现就能直接完成 —— 这是最无感的一条
    var ck = readCookieToken();
    if (looksLikeToken(ck) && !submitted) { submit({ token: ck }); return; }
    var c = codeFromLocation();
    if (c.code && c.code !== polledCode) { polledCode = c.code; submit({ code: c.code }); return; }
    watchIframe();
  }, 1000);

  // ---- 兜底：粘贴 token ----
  $("submit").onclick = function () {
    var t = $("token").value.trim();
    if (!t) { $("token").focus(); return; }
    submitted = false;
    submit({ token: t });
  };

  // 40 秒没进展才提示（不主动打扰）
  setTimeout(function () {
    if (claimed || submitted) return;
    $("bar2").style.display = "block";
    setBarRetry("没检测到授权回调。");
  }, 40000);
})();
</script>
</body>
</html>
"""
