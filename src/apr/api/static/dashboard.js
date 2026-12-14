import { api, requireUser, jobTable, el, showError } from "/static/app.js";
await requireUser("/dashboard");
const recent = document.getElementById("recent"), overview = document.getElementById("overview");
try {
  const { jobs } = await api("/api/jobs");
  const count = (state) => jobs.filter((j) => j.state === state).length;
  overview.replaceChildren(...[["Total", jobs.length], ["Pending", count("PENDING")], ["Running", count("RUNNING")],
    ["Completed", count("COMPLETED")], ["Failed", count("FAILED")]].map(([label, n]) =>
    el("div", { class: "card stat" }, el("div", { class: "hint", text: label }), el("strong", { text: String(n) }))));
  recent.replaceChildren(jobTable(jobs.slice(0, 5)));
} catch (e) { showError(recent, e.message); }
