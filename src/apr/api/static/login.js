import { api, el, showError, showFieldErrors } from "/static/app.js";
const form = document.getElementById("form"), msg = document.getElementById("msg"), btn = document.getElementById("submit");
if (new URLSearchParams(location.search).has("registered"))
  msg.replaceChildren(el("div", { class: "alert ok", role: "status", text: "Account created. Sign in to continue." }));
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  btn.disabled = true;
  try {
    await api("/api/auth/login", { method: "POST", json: { email: form.email.value, password: form.password.value } });
    location.assign("/dashboard");
  } catch (e) { showError(msg, e.message); showFieldErrors(form, e.fields); }
  finally { btn.disabled = false; }
});
