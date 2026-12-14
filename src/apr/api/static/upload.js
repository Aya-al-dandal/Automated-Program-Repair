import { api, requireUser, el, showError, showFieldErrors } from "/static/app.js";
await requireUser("/upload");
const form = document.getElementById("form"), msg = document.getElementById("msg"), btn = document.getElementById("submit");
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  msg.replaceChildren(); showFieldErrors(form, {});
  const file = form.file.files[0];
  if (!file) { showFieldErrors(form, { file: "Choose a .zip file." }); return; }
  if (!file.name.toLowerCase().endsWith(".zip")) { showFieldErrors(form, { file: "Upload a .zip archive." }); return; }
  btn.disabled = true; btn.textContent = "Uploading…";
  try {
    const data = new FormData();
    data.append("file", file); data.append("description", form.description.value);
    const job = await api("/api/jobs", { method: "POST", form: data });
    location.assign(`/progress?id=${encodeURIComponent(job.job_id)}`);   // only after the backend confirmed the job
  } catch (e) { showFieldErrors(form, e.fields); showError(msg, e.message); btn.disabled = false; btn.textContent = "Submit request"; }
});
