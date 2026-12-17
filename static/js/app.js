// Small helpers HTMX can't do by itself. Loaded on every page.
//
// 1. Say so when a tap never reached the server (no signal in the store!)
//    or the server failed. Without this, HTMX does nothing and the tap
//    just seems ignored.
// 2. Put the keyboard/screen-reader focus back after the list is redrawn.
//    Replacing the list removes the button that had focus; the browser
//    would otherwise jump back to the top of the page.
// 3. Escape closes the aisle panel and the Pantry edit panel.

const connectionMessage = document.getElementById("connection-message");

function showConnectionProblem(text) {
  if (!connectionMessage) return;
  connectionMessage.textContent = text;
  connectionMessage.hidden = false;
}

document.body.addEventListener("htmx:sendError", () => {
  showConnectionProblem("⚠️ Couldn't reach the app. Check your connection, then tap again.");
});
document.body.addEventListener("htmx:responseError", (event) => {
  // 401 is the login page taking over (HX-Redirect); not a failure to report.
  if (event.detail.xhr && event.detail.xhr.status === 401) return;
  showConnectionProblem("⚠️ Something went wrong on the server. Please reload the page.");
});
document.body.addEventListener("htmx:afterRequest", (event) => {
  if (event.detail.successful && connectionMessage) connectionMessage.hidden = true;
});

// --- 2. Focus ---------------------------------------------------------------
let focusedId = null;

document.body.addEventListener("htmx:beforeSwap", () => {
  const focused = document.activeElement;
  focusedId = focused && focused.id ? focused.id : null;
});

document.body.addEventListener("htmx:afterSettle", () => {
  // Something on the page already took focus (the add box, the aisle panel).
  if (document.activeElement && document.activeElement !== document.body) return;
  const sameButton = focusedId && document.getElementById(focusedId);
  const heading = document.querySelector("#page-content h1");
  const target = sameButton || heading;
  if (!target) return;
  if (!sameButton) target.setAttribute("tabindex", "-1"); // headings can't take focus otherwise
  // preventScroll: moving focus must never jump the page while shopping.
  target.focus({ preventScroll: true });
});

// --- 3. Escape --------------------------------------------------------------
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  const skip = document.querySelector("[data-close-aisle-picker]");
  if (skip) {
    skip.click();
    return;
  }
  const openEditor = document.querySelector("details[open]");
  if (openEditor) {
    openEditor.open = false;
    const summary = openEditor.querySelector("summary");
    if (summary) summary.focus();
  }
});
