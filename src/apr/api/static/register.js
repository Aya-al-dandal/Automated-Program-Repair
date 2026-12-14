import { api, showError, showFieldErrors } from "/static/app.js";
const form = document.getElementById("form"), msg = document.getElementById("msg"), btn = document.getElementById("submit");
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  btn.disabled = true; msg.replaceChildren();
  try {
    await api("/api/auth/register", { method: "POST", json: {
      email: form.email.value, password: form.password.value, password_confirmation: form.password_confirmation.value } });
    location.assign("/login?registered=1");
  } catch (e) { showFieldErrors(form, e.fields); showError(msg, e.message); }
  finally { btn.disabled = false; }
});
