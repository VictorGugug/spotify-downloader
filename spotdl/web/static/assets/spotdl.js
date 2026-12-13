const placeholders = [
    "All Eyes On Me - Bo Burnham",
    "https://open.spotify.com/track/4vfN00PlILRXy5dcXHQE9M?si=e4d9e7c044dd4a8f",
    "Lil Wayne",
    "Drive - Miley Cyrus",
    "Sofia - TMG",
    "Lightning Crashes - Live",
];

// Replace the element with the given id with the HTML the server sends back
async function replaceWith(id, url, options) {
    const response = await fetch(url, options);
    if (!response.ok) throw new Error(response.statusText);
    document.getElementById(id).outerHTML = await response.text();
}

// Each poll waits for the previous one, so slow answers never pile up
async function pollStatus() {
    const status = document.getElementById("status");
    try {
        if (!document.hidden) {
            const response = await fetch("/client/status");
            if (!response.ok) throw new Error(response.statusText);
            document.getElementById("overall-completed-tasks").textContent = await response.text();
        }
        status.style.display = "none";
    } catch {
        status.style.display = "";
    }
    setTimeout(pollStatus, 2000);
}

// Refresh the queue until nothing is left to resolve or download
async function pollDownloads() {
    try {
        await replaceWith("download-list", "/client/downloads");
    } catch {}
    if (document.getElementById("download-list").dataset.active !== "false") {
        setTimeout(pollDownloads, 1000);
    }
}

async function download(button) {
    const response = await fetch("/client/download", {
        method: "POST",
        body: new URLSearchParams({ url: button.dataset.url }),
    });
    if (response.ok) button.innerHTML = document.getElementById("check-icon").innerHTML;
}

async function openSettings() {
    await replaceWith("settings-content", "/client/settings");
    settings_modal.showModal();
}

async function saveSettings(event) {
    event.preventDefault();
    await replaceWith("settings-content", "/client/settings", {
        method: "POST",
        body: new FormData(event.target),
    });
    setTimeout(() => (document.getElementById("settings-status").innerHTML = ""), 3000);
}

window.addEventListener("DOMContentLoaded", () => {
    let index = 0;
    setInterval(() => {
        index = (index + 1) % placeholders.length;
        document.getElementById("search-input").placeholder = placeholders[index];
    }, 5000);

    pollStatus();
});
