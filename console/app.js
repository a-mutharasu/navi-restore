"use strict";

const byId = (id) => document.getElementById(id);
const controls = ["takeover", "recheck", "rollback", "resume"];
const statuses = {
  available: "Available",
  queued: "Queued",
  claimed: "In progress",
  applied: "Release restored",
  skipped: "Skipped",
  unknown: "Outcome uncertain",
  canceled: "Canceled",
};

let token = "";
let snapshot = null;
let busy = false;
let stale = true;

function message(text) {
  byId("notice").hidden = !text;
  byId("notice").textContent = text;
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: { Authorization: "Bearer " + token },
    signal: AbortSignal.timeout(6000),
  });
  if (!response.ok) {
    if (response.status === 401) signOut();
    throw new Error(await response.text() || "Console request failed.");
  }
  return response;
}

function updateControls() {
  if (!snapshot) return;
  const mine = snapshot.paused_by === snapshot.user;
  const locked = busy || stale;
  byId("controls").hidden = snapshot.role !== "operator";
  byId("takeover").disabled = locked || snapshot.owner_active;
  byId("recheck").disabled = locked;
  byId("rollback").disabled = locked || !mine || !snapshot.rollback_ready;
  byId("resume").disabled = locked || !mine;
}

function render(state) {
  const incident = state.incident;
  byId("service").textContent = state.service;
  byId("health").textContent = incident?.open ? "Incident open" :
    state.check === "External check passed" ? "Healthy" : "Checking";
  byId("health").dataset.state = incident?.open ? "incident" :
    state.check === "External check passed" ? "healthy" : "checking";
  byId("check").textContent = state.check;
  const seen = state.last_seen ? new Date(state.last_seen * 1000).toLocaleString() : "never";
  byId("agent").textContent = `${state.online ? "Online" : "Offline"} · last seen ${seen}`;
  byId("running").textContent = state.running;
  byId("target").textContent = state.target + (state.target === state.verified_target ? " · verified" : "");
  byId("mode").textContent = state.paused_by ? `Operator control · ${state.paused_by}` :
    state.auto ? "Automatic rollback enabled" : "Operator approval required";
  byId("rollback-status").textContent = incident ? statuses[incident.action] : "None";
  updateControls();

  const items = state.events.map((event) => {
    const item = document.createElement("li");
    const at = new Date(event.at * 1000);
    const date = document.createElement("time");
    date.dateTime = at.toISOString();
    date.textContent = at.toLocaleString();
    const info = document.createElement("span");
    const actor = event.actor === "agent" ? "Navi (agent)" : event.actor;
    info.textContent = `${actor} · ${event.detail}`;
    item.append(date, info);
    return item;
  });
  if (!items.length) {
    const empty = document.createElement("li");
    empty.textContent = "No activity yet.";
    items.push(empty);
  }
  byId("events").replaceChildren(...items);
}

async function refresh() {
  if (!token || busy) return;
  const credentials = token;
  try {
    const response = await request("/api/status");
    const state = await response.json();
    if (token !== credentials) return;
    if (stale) message("");
    stale = false;
    snapshot = state;
    render(state);
    byId("login").hidden = true;
    byId("console").hidden = false;
    byId("sign-out").hidden = false;
  } catch (error) {
    stale = true;
    updateControls();
    message(error.message);
  }
}

function signOut() {
  token = "";
  snapshot = null;
  stale = true;
  byId("token").value = "";
  byId("login").hidden = false;
  byId("console").hidden = true;
  byId("sign-out").hidden = true;
  message("");
}

byId("login-form").addEventListener("submit", (event) => {
  event.preventDefault();
  token = byId("token").value.trim();
  byId("token").value = "";
  refresh();
});

byId("sign-out").addEventListener("click", signOut);

async function act(action) {
  if (busy || stale) return;
  const body = new URLSearchParams({ action });
  if (action === "rollback") {
    if (!window.confirm("Roll back " + snapshot.service + " to " + snapshot.target + "?")) return;
    body.set("incident", snapshot.incident.id);
    body.set("generation", snapshot.generation);
  }
  busy = true;
  updateControls();
  message("");
  try {
    await request("/api/action", { method: "POST", body });
  } catch (error) {
    message(error.message);
  } finally {
    busy = false;
    updateControls();
    await refresh();
  }
}

for (const action of controls) byId(action).addEventListener("click", () => act(action));
setInterval(refresh, 3000);
