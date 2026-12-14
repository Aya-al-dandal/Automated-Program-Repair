import { api, requireUser, jobTable, showError } from "/static/app.js";
await requireUser("/history");
const box = document.getElementById("jobs");
try { box.replaceChildren(jobTable((await api("/api/jobs")).jobs)); } catch (e) { showError(box, e.message); }
