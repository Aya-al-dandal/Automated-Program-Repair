import { api, requireUser, el, stateBadge, showError, formatDate } from "/static/app.js";
await requireUser("/history");
const id = new URLSearchParams(location.search).get("id");
const box = document.getElementById("content");
async function load() {
  let job;
  try { job = await api(`/api/jobs/${encodeURIComponent(id)}`); }
  catch (e) { showError(box, e.status === 404 ? "This job was not found." : e.message); return; }
  const parts = [el("div", { class: "card" }, el("dl", {},
    el("dt", { text: "Project" }), el("dd", { text: job.filename }),
    el("dt", { text: "Submitted" }), el("dd", { text: formatDate(job.created_at) }),
    el("dt", { text: "Status" }), el("dd", {}, stateBadge(job.state)),
    el("dt", { text: "Description" }), el("dd", { text: job.description || "—" })))];
  if (job.state === "COMPLETED") {
    parts.push(el("h2", { text: "Verdict" }), el("div", { class: "card" },
      el("span", { class: `badge ${job.verdict}`, text: job.verdict.replace("_", " ") }),
      el("p", { text: job.verdict_text })));
    parts.push(el("h2", { text: "Patch and tests" }));
    const patch = await api(`/api/jobs/${encodeURIComponent(id)}/patch`).then(() => true, () => false);
    parts.push(patch
      ? el("p", {}, el("a", { class: "btn", href: `/api/jobs/${encodeURIComponent(id)}/patch`, text: "Download patch" }))
      : el("div", { class: "alert info", text: "No patch or generated tests are available for this job yet. The stages that produce them are not connected to the application." }));
  } else if (job.state === "FAILED") {
    parts.push(el("h2", { text: "Execution error" }), el("div", { class: "alert error", role: "alert",
      text: `Stage ${job.error?.stage_id || "?"}: ${job.error?.message || job.error?.type || "unknown error"}` }));
  } else {
    if (job.note) parts.push(el("div", { class: "alert warn", text: job.note }));
    parts.push(el("div", { class: "alert info", text: "There are no results yet." }),
      el("p", {}, el("a", { class: "btn secondary", href: `/progress?id=${encodeURIComponent(job.job_id)}`, text: "Follow progress" })));
  }
  box.replaceChildren(...parts);
}
if (!id) showError(box, "No job selected."); else load();
