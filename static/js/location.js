// Store picker: ask the phone for its location and send it to the server,
// which answers with nearby stores (or picks one and goes to the Trip page).
//
// This is the app's only JavaScript file: the browser's location can't be
// read any other way. The location is sent in a POST body, never in a URL,
// and the server doesn't save it.

const nearbyBox = document.getElementById("nearby");
let searching = false; // ignores extra taps while a search is running

function showNearbyResult(values) {
  // htmx.ajax sends the request like any HTMX form would (including the
  // CSRF token) and puts the server's answer into the "Near you" box.
  htmx.ajax("POST", nearbyBox.dataset.url, {
    source: nearbyBox,
    target: nearbyBox,
    swap: "innerHTML",
    values: values,
  }).finally(() => {
    searching = false;
  });
}

// autoPick: true only for "Start trip". After "Change" or "Try again", the
// list is always shown, because the automatic pick may be what was wrong.
let autoPick = false;

function findNearbyStores() {
  if (searching) return;
  searching = true;

  // Browsers only share location on secure (https) pages, or localhost.
  if (!window.isSecureContext) {
    showNearbyResult({ problem: "insecure" });
    return;
  }
  if (!("geolocation" in navigator)) {
    showNearbyResult({ problem: "unsupported" });
    return;
  }

  nearbyBox.replaceChildren(document.getElementById("locating-message").content.cloneNode(true));

  navigator.geolocation.getCurrentPosition(
    (position) => {
      showNearbyResult({
        latitude: position.coords.latitude,
        longitude: position.coords.longitude,
        accuracy: position.coords.accuracy,
        auto_pick: autoPick ? "1" : "0",
      });
    },
    (error) => {
      let problem = "unavailable";
      if (error.code === error.PERMISSION_DENIED) problem = "denied";
      if (error.code === error.TIMEOUT) problem = "timeout";
      showNearbyResult({ problem: problem });
    },
    // A location up to a minute old is fine; don't wait more than 10 seconds.
    { enableHighAccuracy: true, timeout: 10000, maximumAge: 60000 },
  );
}

// If the search request itself fails (no connection, or a server error),
// HTMX leaves the box alone, so "Finding stores near you…" would spin
// forever. Show a message with a Try again button instead.
function showSearchFailed(event) {
  if (event.detail.elt !== nearbyBox) return;
  searching = false;
  nearbyBox.replaceChildren(document.getElementById("search-failed-message").content.cloneNode(true));
}
document.body.addEventListener("htmx:sendError", showSearchFailed);
document.body.addEventListener("htmx:responseError", showSearchFailed);

// "Find stores near me" and "Try again" buttons (they can be swapped in
// later, so listen on the whole page rather than on each button).
document.addEventListener("click", (event) => {
  if (event.target.closest("[data-find-nearby]")) {
    autoPick = false;
    findNearbyStores();
  }
});

// The button is hidden in the HTML because it does nothing without
// JavaScript; this script is running, so show it.
for (const button of document.querySelectorAll("[data-find-nearby]")) {
  button.hidden = false;
}

// Coming from "Start trip" (?locate=1): search straight away.
if (nearbyBox.dataset.autoLocate === "1") {
  autoPick = true;
  findNearbyStores();
}
