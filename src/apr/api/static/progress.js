import { api, requireUser, el, stateBadge, showError, formatDate } from "/static/app.js";
await requireUser("/history");
const id = new URLSearchParams(location.search).get("id");
const box = document.getElementById("content");
let timer;
function render(job) {
  const parts = [el("div", { class: "card" }, el("dl", {},
    el("dt", { text: "Project" }), el("dd", { text: job.filename }),
    el("dt", { text: "Submitted" }), el("dd", { text: formatDate(job.created_at) }),
    el("dt", { text: "Status" }), el("dd", {}, stateBadge(job.state)),
    el("dt", { text: "Current stage" }), el("dd", { text: job.current_stage || "—" })))];
  if (job.note) parts.push(el("div", { class: "alert warn", role: "status", text: job.note }));
  if (job.error) parts.push(el("div", { class: "alert error", role: "alert", text: `Stage ${job.error.stage_id || "?"} failed: ${job.error.message || job.error.type}` }));
  parts.push(el("h2", { text: "Pipeline stages" }),
    el("ol", { class: "stages" }, job.stages.map((s) => el("li", {}, el("span", { text: s.stage_id }), el("span", { class: `badge ${s.status}`, text: s.status })))));
  const final = job.state === "COMPLETED" || job.state === "FAILED";
  parts.push(el("p", {}, el("a", { class: "btn", href: `/results?id=${encodeURIComponent(job.job_id)}`, text: final ? "View results" : "View job details" })));
  box.replaceChildren(...parts);
  return final;
}
async function load() {
  try { if (render(await api(`/api/jobs/${encodeURIComponent(id)}`))) return; }
  catch (e) { showError(box, e.status === 404 ? "This job was not found." : e.message); if (e.status === 404) return; }
  timer = setTimeout(load, 3000);
}
if (!id) showError(box, "No job selected."); else load();
