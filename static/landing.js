"use strict";

const menu = document.getElementById("navigation");
const toggle = document.getElementById("toggle");
function showMenu(open) {
  menu.classList.toggle("open", open);
  toggle.setAttribute("aria-expanded", String(open));
}
toggle.addEventListener("click", () => showMenu(!menu.classList.contains("open")));
menu.addEventListener("click", () => showMenu(false));
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && menu.classList.contains("open")) {
    showMenu(false);
    toggle.focus();
  }
});
document.documentElement.classList.add("enhanced");

const filters = document.querySelector(".filters");
if (filters) {
  filters.hidden = false;
  filters.addEventListener("click", event => {
    const active = event.target.closest("[data-category]");
    if (!active) return;
    for (const button of filters.querySelectorAll("button")) {
      button.setAttribute("aria-pressed", String(button === active));
    }
    const category = active.dataset.category;
    for (const model of document.querySelectorAll(".model")) {
      model.hidden = category !== "all" && model.dataset.kind !== category;
    }
  });
}

const notice = document.getElementById("notice");
let clearNotice;
for (const button of document.querySelectorAll("[data-clipboard]")) {
  button.addEventListener("click", async () => {
    const source = document.getElementById(button.dataset.clipboard);
    try {
      await navigator.clipboard.writeText(source.textContent);
      notice.textContent = source.id === "request-code" ? "cURL copied" : "Model ID copied";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(source);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      notice.textContent = "Text selected. Use your device’s copy command.";
    }
    clearTimeout(clearNotice);
    clearNotice = setTimeout(() => { notice.textContent = ""; }, 2600);
  });
}
