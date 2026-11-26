(function () {
  try {
    var script = document.currentScript;
    if (!script) return;
    var key = script.getAttribute("data-key");
    if (!key) return;
    var base = new URL(script.src, window.location.href).origin;
    var storeKey = "evorove-widget:" + key;
    var state = { visitor: "", accent: "#ff4d1a", sender: "Chat", booking: false, closed: false };

    function ready(fn) {
      if (document.body) fn();
      else document.addEventListener("DOMContentLoaded", fn);
    }

    function loadVisitor() {
      try {
        state.visitor = window.localStorage.getItem(storeKey) || "";
      } catch (err) {
        state.visitor = "";
      }
    }

    function saveVisitor(token) {
      state.visitor = token || "";
      try {
        if (token) window.localStorage.setItem(storeKey, token);
      } catch (err) {}
    }

    function request(path, body, onDone) {
      var xhr = new XMLHttpRequest();
      xhr.open("POST", base + path, true);
      xhr.setRequestHeader("Content-Type", "application/x-www-form-urlencoded");
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4) return;
        var payload = null;
        try {
          payload = JSON.parse(xhr.responseText || "null");
        } catch (err) {
          payload = null;
        }
        onDone(xhr.status, payload);
      };
      xhr.onerror = function () {
        onDone(0, null);
      };
      xhr.send(body);
    }

    function formBody(fields) {
      var parts = [];
      Object.keys(fields).forEach(function (name) {
        if (fields[name] == null || fields[name] === "") return;
        parts.push(encodeURIComponent(name) + "=" + encodeURIComponent(fields[name]));
      });
      return parts.join("&");
    }

    ready(function () {
      loadVisitor();
      var xhr = new XMLHttpRequest();
      xhr.open("GET", base + "/widget/config?key=" + encodeURIComponent(key), true);
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4) return;
        var payload = null;
        try {
          payload = JSON.parse(xhr.responseText || "null");
        } catch (err) {
          payload = null;
        }
        if (!payload || !payload.ok) return;
        state.accent = payload.accent || state.accent;
        state.sender = payload.sender || state.sender;
        state.booking = !!payload.booking;
        mount();
      };
      xhr.onerror = function () {};
      xhr.send();
    });

    function mount() {
      if (document.querySelector("[data-evorove='widget']")) return;
      var host = document.createElement("div");
      host.setAttribute("data-evorove", "widget");
      host.style.cssText = "all:initial;position:fixed;z-index:2147483647;right:16px;bottom:16px;";
      document.body.appendChild(host);
      var shadow = host.attachShadow({ mode: "open" });
      shadow.innerHTML =
        '<style>' +
        ':host{all:initial}' +
        '*{box-sizing:border-box;font-family:system-ui,-apple-system,sans-serif}' +
        '.wrap{display:flex;flex-direction:column;align-items:flex-end;gap:10px}' +
        '.panel{width:min(360px,calc(100vw - 24px));height:min(520px,calc(100vh - 96px));background:#0f0e0c;color:#f3ead7;border:1px solid #282622;border-radius:12px;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 12px 40px rgba(0,0,0,.35)}' +
        '.head{padding:12px 14px;border-bottom:1px solid #282622;display:flex;justify-content:space-between;align-items:center;gap:8px}' +
        '.head strong{font-size:14px}' +
        '.head button{background:transparent;color:#958f83;border:0;min-height:32px;cursor:pointer}' +
        '.thread{flex:1;overflow-y:auto;padding:12px;display:flex;flex-direction:column;gap:8px}' +
        '.bubble{max-width:85%;padding:8px 10px;border-radius:10px;font-size:14px;line-height:1.4;white-space:pre-wrap;overflow-wrap:anywhere}' +
        '.in{align-self:flex-end;background:#181613}' +
        '.out{align-self:flex-start;background:#181613;border-left:3px solid var(--accent,#ff4d1a)}' +
        '.notice{margin:0;color:#958f83;font-size:13px}' +
        '.pay{display:block;margin:4px 12px 0;text-align:center;background:var(--accent,#ff4d1a);color:#070604;text-decoration:none;border-radius:6px;padding:10px;font-weight:600;font-size:14px}' +
        '.book{display:none;margin:0 12px;color:#958f83;font-size:13px}' +
        '.form{display:flex;gap:8px;padding:10px 12px 12px;border-top:1px solid #282622}' +
        'textarea{flex:1;min-height:44px;max-height:96px;resize:vertical;border-radius:8px;border:1px solid #282622;background:#181613;color:#f3ead7;padding:8px;font:14px/1.4 system-ui,sans-serif}' +
        '.form button{background:var(--accent,#ff4d1a);color:#070604;border:0;border-radius:6px;padding:0 14px;font-weight:600;cursor:pointer}' +
        '.typing{margin:0;padding:0 12px 8px;color:#958f83;font-size:13px}' +
        '.form button:disabled{opacity:.45;cursor:not-allowed}' +
        '.launcher{width:56px;height:56px;border-radius:999px;border:0;background:var(--accent,#ff4d1a);color:#070604;font-size:22px;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.25)}' +
        '.foot{margin:0;padding:0 12px 10px;font-size:11px;color:#958f83}' +
        '@media(max-width:420px){.panel{width:calc(100vw - 16px);height:min(100vh - 80px,560px)}}' +
        '</style>' +
        '<div class="wrap">' +
        '<div class="panel" hidden>' +
        '<div class="head"><strong></strong><button type="button" aria-label="Close chat">Close</button></div>' +
        '<div class="thread" aria-live="polite"></div>' +
        '<a class="pay" hidden target="_blank" rel="noopener noreferrer">Continue to payment</a>' +
        '<p class="book">Calendar booking will appear here when connected.</p>' +
        '<p class="typing" hidden></p>' +
        '<form class="form"><label class="visually-hidden" style="position:absolute;width:1px;height:1px;overflow:hidden">Message</label>' +
        '<textarea maxlength="2000" required placeholder="Write a message"></textarea>' +
        '<button type="submit">Send</button></form>' +
        '<p class="foot">Powered by Evorove</p>' +
        '</div>' +
        '<button type="button" class="launcher" aria-label="Open chat">💬</button>' +
        '</div>';
      shadow.host.style.setProperty("--accent", state.accent);
      shadow.querySelector(".panel").style.setProperty("--accent", state.accent);
      shadow.querySelector(".head strong").textContent = state.sender;
      var panel = shadow.querySelector(".panel");
      var thread = shadow.querySelector(".thread");
      var form = shadow.querySelector("form");
      var box = shadow.querySelector("textarea");
      var send = shadow.querySelector(".form button");
      var typing = shadow.querySelector(".typing");
      typing.textContent = state.sender + " is typing…";
      var pay = shadow.querySelector(".pay");
      var book = shadow.querySelector(".book");
      var launcher = shadow.querySelector(".launcher");
      book.style.display = state.booking ? "block" : "none";

      function render(payload) {
        if (!payload) return;
        if (payload.visitor) saveVisitor(payload.visitor);
        state.closed = !!payload.closed;
        thread.innerHTML = "";
        (payload.messages || []).forEach(function (message) {
          var bubble = document.createElement("div");
          bubble.className = "bubble " + (message.direction === "in" ? "in" : "out");
          bubble.textContent = message.body || "";
          thread.appendChild(bubble);
        });
        if (payload.notice) {
          var note = document.createElement("p");
          note.className = "notice";
          note.textContent = payload.notice;
          thread.appendChild(note);
        }
        if (payload.payment_url) {
          pay.hidden = false;
          pay.href = payload.payment_url;
        } else {
          pay.hidden = true;
        }
        form.hidden = state.closed;
        thread.scrollTop = thread.scrollHeight;
      }

      launcher.addEventListener("click", function () {
        panel.hidden = !panel.hidden;
      });
      shadow.querySelector(".head button").addEventListener("click", function () {
        panel.hidden = true;
      });
      form.addEventListener("submit", function (event) {
        event.preventDefault();
        if (state.closed) return;
        var text = box.value.trim();
        if (!text) return;
        send.disabled = true;
        typing.hidden = false;
        request("/widget/messages", formBody({
          key: key,
          text: text,
          visitor: state.visitor
        }), function (status, payload) {
          send.disabled = false;
          typing.hidden = true;
          if (payload && payload.ok) box.value = "";
          if (payload) render(payload);
        });
      });
    }
  } catch (err) {}
})();
