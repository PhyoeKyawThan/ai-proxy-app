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
    document.querySelectorAll("#output, #receipt, #response .copy").forEach(el => el.remove());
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
      Array.from(target.value).length.toLocaleString("en-US") + " / " + target.maxLength.toLocaleString("en-US");
    target.setCustomValidity("");
  }
});

document.addEventListener("change", ({target}) => {
  if (target.id !== "model") return;
  const choice = target.selectedOptions[0].dataset;
  const prompt = document.getElementById("prompt");
  const amount = Number(choice.charge);
  const blocked = amount > Number(target.dataset.balance);
  prompt.maxLength = Number(choice.limit || 16000);
  prompt.dispatchEvent(new Event("input", {bubbles:true}));
  document.getElementById("description").textContent = choice.description || "";
  document.getElementById("charge").textContent = !target.value ? "" :
    "This run uses " + (amount ? amount + " paid credit" + (amount === 1 ? "" : "s") : "1 free request") + ".";
  target.form.elements.quote.value = [target.value, choice.revision, amount].join(":");
  target.form.querySelector("button").disabled = !target.value || blocked;
  document.getElementById("buy").hidden = !blocked;
});

// Keep the prompt out of the URL and avoid repeating a paid POST on refresh.
document.addEventListener("submit", async (event) => {
  const form = event.target;
  if (form.id !== "playground") return;
  event.preventDefault();
  const prompt = form.querySelector("textarea");
  const run = form.querySelector("button");
  if (run.disabled) return;
  if (Array.from(prompt.value).length > prompt.maxLength) {
    prompt.setCustomValidity("Shorten the prompt for this model.");
    prompt.reportValidity();
    return;
  }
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
    const body = new FormData(form);
    form.elements.model.disabled = true;
    const reply = await fetch(form.action, {method:"POST", body});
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
    run.disabled = form.elements.model.disabled = false;
  }
});

window.addEventListener("pageshow", event => {
  if (event.persisted) window.location.reload();
});
