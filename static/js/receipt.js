// Receipt page: read the text of a receipt photo ON THE PHONE, with
// Tesseract.js, and put it in the text box. The photo is never uploaded:
// nothing leaves the phone until I tap Review, and then only the text.
//
// The first scan downloads the reading engine and English data (about
// 7 MB); the browser keeps them for next time.

const VERSIONS = {
  workerPath: "https://cdn.jsdelivr.net/npm/tesseract.js@7.0.0/dist/worker.min.js",
  corePath: "https://cdn.jsdelivr.net/npm/tesseract.js-core@7.0.0",
  langPath: "https://cdn.jsdelivr.net/npm/@tesseract.js-data/eng@1.0.0/4.0.0_best_int",
};

const scanner = document.getElementById("receipt-scanner");
const photoInput = document.getElementById("receipt-photo");
const statusLine = document.getElementById("receipt-status");
const textBox = document.getElementById("receipt-text");

// Without Tesseract (no connection to the CDN, old browser) the scan
// button stays hidden and the text box still works.
if (window.Tesseract && scanner) {
  scanner.hidden = false;
}

async function readPhoto() {
  const photo = photoInput.files[0];
  if (!photo) return;
  photoInput.disabled = true;
  statusLine.textContent = "Reading the receipt… The first time can take a minute.";
  let worker = null;
  try {
    worker = await Tesseract.createWorker("eng", 1, VERSIONS);
    const result = await worker.recognize(photo);
    textBox.value = result.data.text;
    statusLine.textContent = "Done. Check the text if you like, then tap Review.";
    textBox.focus();
  } catch (problem) {
    console.error(problem);  // details for whoever debugs it; the message below is for me
    statusLine.textContent = "Couldn't read that photo. Try a sharper, flatter photo, or type the items in the box.";
  } finally {
    if (worker) await worker.terminate();
    photoInput.disabled = false;
    photoInput.value = ""; // so choosing the same photo again still works
  }
}

if (photoInput) {
  photoInput.addEventListener("change", readPhoto);
}
