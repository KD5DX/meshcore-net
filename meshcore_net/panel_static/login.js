/* The panel's sign-in page: sends the PIN, and on success opens the panel. */
"use strict";

(() => {
  const form = document.getElementById("signin");
  const pin = document.getElementById("pin");
  const message = document.getElementById("message");
  const button = form.querySelector("button");

  function wait(seconds) {
    const m = Math.ceil(seconds / 60);
    return m <= 1 ? "a minute" : `${m} minutes`;
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    message.textContent = "";
    button.disabled = true;
    try {
      const r = await fetch("/api/login", {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json", "X-Panel": "1" },
        body: JSON.stringify({ pin: pin.value }),
      });
      if (r.status === 204 || r.status === 409) {
        location.replace("/"); // signed in; or no PIN after all, which the page explains
        return;
      }
      if (r.status === 401) message.textContent = "That PIN is not right.";
      else if (r.status === 429) {
        message.textContent = `Too many wrong PINs. Try again in ${wait(Number(r.headers.get("Retry-After")) || 300)}.`;
      } else message.textContent = `The station refused the sign-in (${r.status}).`;
    } catch (e) {
      message.textContent = "The station cannot be reached.";
    } finally {
      button.disabled = false;
      pin.value = "";
      pin.focus();
    }
  });
  pin.focus();
})();
