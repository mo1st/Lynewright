/* Small comforts. Every page also works without this file. */
"use strict";
for (const item of document.querySelectorAll("time[data-local]")) {
  const moment = new Date(item.dateTime);
  if (!isNaN(moment)) {
    const day = { day: "numeric", month: "short", year: "numeric" };
    const form = item.dataset.local === "day" ? day : { ...day, hour: "2-digit", minute: "2-digit" };
    item.textContent = new Intl.DateTimeFormat(document.documentElement.lang, form).format(moment);
  }
}
for (const input of document.querySelectorAll("input[data-today]")) {
  const today = new Date();
  today.setMinutes(today.getMinutes() - today.getTimezoneOffset());
  const text = today.toISOString().slice(0, 10);
  if (input.dataset.today === "value" && !input.dataset.kept) input.value = text;
  if (input.dataset.today === "min") input.min = text;
}
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (form.dataset.ask && !window.confirm(form.dataset.ask)) return event.preventDefault();
  if (form.method === "post") {
    // A second click does not send the form twice.
    if (form.dataset.sent) return event.preventDefault();
    form.dataset.sent = "1";
    setTimeout(() => delete form.dataset.sent, 4000);
  }
});
document.addEventListener("change", (event) => {
  if (event.target.matches("[data-send]")) event.target.form.requestSubmit();
});
for (const button of document.querySelectorAll("[data-copy]")) {
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(new URL(button.dataset.copy, location.href).href);
      button.textContent = button.dataset.done;
    } catch { /* The address stays visible in the browser. */ }
  });
}
for (const button of document.querySelectorAll("[data-print]")) button.addEventListener("click", () => window.print());
/* Times that are taken on the chosen day. */
for (const day of document.querySelectorAll("[data-taken]")) {
  const times = document.querySelector(`[name="${day.dataset.times}"]`);
  const show = async () => {
    if (!day.value || !times) return;
    const answer = await fetch(`${day.dataset.taken}?day=${encodeURIComponent(day.value)}`);
    if (!answer.ok) return;
    const { taken, closed } = await answer.json();
    for (const option of times.options) {
      if (!option.value) continue;
      option.disabled = closed || taken.includes(option.value);
      option.textContent = option.value + (option.disabled ? ` · ${times.dataset.full}` : "");
    }
    if (times.selectedOptions[0]?.disabled) times.value = "";
  };
  day.addEventListener("change", show);
  show().catch(() => {});
}
/* A form whose result is shown while the person types. */
for (const form of document.querySelectorAll("form[data-live]")) {
  const target = document.getElementById(form.dataset.live);
  let wait;
  form.addEventListener("input", () => {
    clearTimeout(wait);
    wait = setTimeout(async () => {
      const words = new URLSearchParams(new FormData(form));
      const answer = await fetch(`${form.action}?${words}`, { headers: { "X-Part": "result" } });
      if (answer.ok) target.innerHTML = await answer.text();
      history.replaceState(null, "", `?${words}`);
    }, 250);
  });
}
