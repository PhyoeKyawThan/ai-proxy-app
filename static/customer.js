"use strict";

document.addEventListener("click", async (event) => {
  const copy = event.target.closest("[data-copy]");
  if (copy) {
    const source = document.getElementById(copy.dataset.copy);
    const label = copy.querySelector("span");
    const previous = label.textContent;
    copy.disabled = true;
    try {
      await navigator.clipboard.writeText(source.textContent);
      label.textContent = "Copied";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(source);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      label.textContent = "Select and copy";
    }
    setTimeout(() => { label.textContent = previous; copy.disabled = false; }, 1800);
  }
  if (event.target.closest("#clear")) {
    const input = document.getElementById("prompt");
    input.value = "";
    input.dispatchEvent(new Event("input", {bubbles:true}));
    input.focus();
    document.querySelectorAll("#output, #response .copy").forEach(el => el.remove());
    if (!document.querySelector("#playground button").disabled) {
      document.querySelector("#response .error")?.remove();
    }
    if (!document.querySelector("#response p")) {
      const hint = document.createElement("p");
      hint.className = "placeholder";
      hint.textContent = "Your generated text will appear here.";
      document.getElementById("response").append(hint);
    }
  }
});

document.addEventListener("input", ({target}) => {
  if (target.id === "prompt") {
    document.getElementById("counter").textContent =
      Array.from(target.value).length.toLocaleString("en-US") + " / 16,000";
    target.setCustomValidity("");
  }
});

// Keep the prompt out of the URL and avoid repeating a paid POST on refresh.
document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (form.id !== "playground") return;
  event.preventDefault();
  const prompt = form.querySelector("textarea");
  const run = form.querySelector("button");
  if (run.disabled) return;
  if (!prompt.value.trim()) {
    prompt.setCustomValidity("Enter a prompt.");
    prompt.reportValidity();
    return;
  }
  const clear = document.getElementById("clear");
  run.disabled = clear.disabled = prompt.readOnly = true;
  run.querySelector("span").textContent = "Generating…";
  const response = document.getElementById("response");
  response.textContent = "Waiting for the model…";
  try {
    const reply = await fetch(form.action, {method:"POST", body:new FormData(form)});
    if (reply.redirected) {
      window.location.replace(reply.url);
      return;
    }
    const page = new DOMParser().parseFromString(await reply.text(), "text/html");
    const updated = page.querySelector("main");
    if (!updated?.querySelector("#playground")) throw new Error();
    document.querySelector("main").replaceWith(updated);
    document.getElementById("response").focus();
  } catch {
    response.textContent = "Unable to confirm the result. Refresh to check your usage before retrying.";
    clear.disabled = prompt.readOnly = false;
    run.querySelector("span").textContent = "Run prompt";
    run.disabled = false;
  }
});

window.addEventListener("pageshow", event => {
  if (event.persisted) window.location.reload();
});
