// Shared helpers. Everything user-controlled is written with textContent, never innerHTML.
let csrfToken = null;

export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child != null) node.append(child);
  }
  return node;
}

export async function api(path, { method = "GET", json, form } = {}) {
  const headers = {};
  const options = { method, headers, credentials: "same-origin" };
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;
  if (json !== undefined) { headers["Content-Type"] = "application/json"; options.body = JSON.stringify(json); }
  if (form) options.body = form;
  let response;
  try { response = await fetch(path, options); }
  catch { throw { status: 0, message: "Cannot reach the server. Check your connection." }; }
  if (response.status === 401 && !path.startsWith("/api/auth/login")) {
    if (!location.pathname.startsWith("/login")) location.assign("/login");
  }
  if (response.ok) {
    const type = response.headers.get("content-type") || "";
    return type.includes("json") ? response.json() : response;
  }
  let body = {};
  try { body = await response.json(); } catch {}
  const error = body.error || {};
  throw { status: response.status, message: error.message || "Something went wrong.", fields: error.fields || {}, code: error.code };
}

export async function requireUser(active) {
  const me = await api("/api/auth/me");
  csrfToken = me.csrf_token;
  const nav = document.querySelector("header.top");
  nav.replaceChildren(el("div", { class: "bar" },
    el("a", { class: "brand", href: "/dashboard", text: "Program Repair" }),
    el("nav", { "aria-label": "Main" },
      ...[["/dashboard", "Dashboard"], ["/upload", "New repair"], ["/history", "History"]].map(([href, label]) =>
        el("a", { href, text: label, ...(href === active ? { "aria-current": "page" } : {}) }))),
    el("span", { class: "who", text: me.user.email }),
    el("button", { class: "secondary", type: "button", text: "Sign out", onclick: async () => {
      try { await api("/api/auth/logout", { method: "POST" }); } finally { location.assign("/login"); }
    } })));
  return me.user;
}

export function formatDate(iso) {
  return new Date(iso).toLocaleString();
}

export function stateBadge(state) {
  return el("span", { class: `badge ${state}`, text: state.charAt(0) + state.slice(1).toLowerCase() });
}

export function showError(container, message) {
  container.replaceChildren(el("div", { class: "alert error", role: "alert", text: message }));
}

export function showFieldErrors(form, fields) {
  form.querySelectorAll(".field-error").forEach((n) => n.remove());
  for (const [name, message] of Object.entries(fields || {})) {
    const input = form.elements[name];
    if (input) {
      input.setAttribute("aria-invalid", "true");
      input.insertAdjacentElement("afterend", el("div", { class: "field-error", text: message }));
    }
  }
}

export function jobRow(job) {
  return el("tr", {},
    el("td", {}, el("a", { href: `/results?id=${encodeURIComponent(job.job_id)}`, text: job.filename })),
    el("td", {}, stateBadge(job.state)),
    el("td", { text: job.verdict ? job.verdict.replace("_", " ").toLowerCase() : "—" }),
    el("td", { text: formatDate(job.created_at) }),
    el("td", {}, el("a", { href: `/progress?id=${encodeURIComponent(job.job_id)}`, text: "Progress" })));
}

export function jobTable(jobs) {
  if (!jobs.length) return el("p", { class: "empty", text: "No repair jobs yet." });
  return el("div", { class: "table-wrap" }, el("table", {},
    el("thead", {}, el("tr", {}, ...["Project", "Status", "Verdict", "Submitted", ""].map((h) => el("th", { text: h })))),
    el("tbody", {}, jobs.map(jobRow))));
}
