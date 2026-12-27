let game = null;

const $ = (id) => document.getElementById(id);
const PIPS = {1:[4],2:[0,8],3:[0,4,8],4:[0,2,6,8],5:[0,2,4,6,8],6:[0,2,3,5,6,8]};

for (let q = 1; q <= 10; q++) $("qty").add(new Option(q, q));
for (let f = 1; f <= 6; f++) $("face").add(new Option(f, f));
$("qty").value = 2;
$("face").value = 3;

function die(n) {
  const d = document.createElement("div");
  d.className = "die";
  for (let i = 0; i < 9; i++) {
    const p = document.createElement("i");
    if (!PIPS[n].includes(i)) p.style.visibility = "hidden";
    d.appendChild(p);
  }
  return d;
}

async function call(path, body) {
  const res = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body || {})});
  const data = await res.json();
  if (!res.ok && !data.game_id) { $("error").textContent = data.error || "Something went wrong."; return null; }
  $("error").textContent = res.ok ? "" : (data.error || "");
  return data;
}

function renderProof(v) {
  const bp = v.box_proof || {};
  const sn = v.sentry || {};
  $("box-folder").textContent = bp.folder || ("dudo-" + v.game_id);
  $("box-rules").textContent = "rewind_limit: " + (bp.rewind_limit ?? "?");
  $("sentry-meta").textContent = (sn.project || "dudo") + " · " + (sn.conversation_id || v.game_id);
  $("model-meta").textContent = (sn.model || "local-stub") + " · " + (sn.checkpoint_backend || "stub");

  $("vm-human").textContent = v.claimed_score.human;
  $("vm-dudo").textContent = v.claimed_score.dudo;
  const bs = bp.box_score || v.claimed_score;
  $("box-human").textContent = bs.human;
  $("box-dudo").textContent = bs.dudo;

  const op = bp.opinion || "clean";
  const badge = $("opinion-badge");
  badge.textContent = op.toUpperCase();
  badge.className = "badge " + op;

  const tamper = $("tamper-banner");
  const raw409 = $("raw-409");
  const proof = bp.overwrite_proof || null;
  const refused = !!(proof && proof.refused && proof.status === 409);
  const rewound = (v.rewinds_seen_by_box || 0) > 0;
  const esc = (t) => String(t).replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  if (refused) {
    tamper.className = "tamper-banner caught";
    tamper.innerHTML = (rewound ? "<strong>REWIND CAUGHT · " : "<strong>") + "HTTP 409 <code>" + esc(proof.code || "item_name_in_use") + "</code></strong> — "
      + "A real overwrite of <code>" + esc(proof.file) + "</code> was sent to Box and Box refused it."
      + (rewound ? " DUDO rewound its Sprite VM (claims You " + v.claimed_score.human + "–" + v.claimed_score.dudo + "), but the Box scorebook, append-only by design, still records You " + bs.human + "–" + bs.dudo + "." : "");
    raw409.hidden = false;
    raw409.textContent = "Box response (HTTP " + proof.status + "): " + (proof.body || "");
  } else {
    tamper.className = "tamper-banner";
    let msg = "Box scorebook: append-only by design (DUDO never calls delete).";
    if (rewound) msg = "REWIND RECORDED — DUDO rewound its Sprite VM (claims You " + v.claimed_score.human + "–" + v.claimed_score.dudo + "); Box still records You " + bs.human + "–" + bs.dudo + ". " + msg;
    if (proof) msg += " Last overwrite attempt returned HTTP " + esc(proof.status) + " (not refused).";
    else msg += " No overwrite attempt has been made in this game yet.";
    tamper.textContent = msg;
    raw409.hidden = true;
  }
  const vb = $("verify-btn");
  const hasResult = (bp.pages || []).some((p) => p.kind === "round_result");
  vb.hidden = !hasResult || refused;

  const ul = $("box-pages");
  ul.innerHTML = "";
  const pages = bp.pages || [];
  if (!pages.length) {
    const li = document.createElement("li");
    li.className = "empty";
    li.textContent = "No Box pages written yet.";
    ul.appendChild(li);
  } else {
    pages.forEach((p) => {
      const li = document.createElement("li");
      li.className = p.kind === "rewind" ? "rewind" : (p.kind === "rules" ? "rules" : "result");
      let detail = p.kind || "";
      if (p.kind === "round_result") detail = "R" + p.round_number + " winner: " + String(p.winner || "").toUpperCase();
      if (p.kind === "rewind") detail = "VM REWIND (" + (p.checkpoint || "ckpt") + ") · erased " + String(p.erased_winner || "").toUpperCase() + " win";
      if (p.kind === "rules") detail = "rewind_limit=" + bp.rewind_limit;
      li.innerHTML = "<span>" + (p.file || "page.json") + "</span><span>" + detail + "</span>";
      ul.appendChild(li);
    });
  }
}

function render(v) {
  if (!v) return;
  game = v;
  $("you-score").textContent = v.claimed_score.human;
  $("dudo-score").textContent = v.claimed_score.dudo;
  $("round-pill").textContent = "R" + v.round_number;
  const dice = $("dice"); dice.innerHTML = "";
  v.your_dice.forEach((n) => dice.appendChild(die(n)));
  const dd = $("dudo-dice"); dd.innerHTML = "";
  if (v.dudo_dice) v.dudo_dice.forEach((n) => dd.appendChild(die(n)));
  else for (let i = 0; i < 5; i++) { const c = document.createElement("div"); c.className = "cup"; c.textContent = "?"; dd.appendChild(c); }
  $("bid").textContent = v.bid ? v.bid.quantity + " x " + v.bid.face + "  (" + (v.bid.player === "human" ? "you" : "DUDO") + ")" : "No bid yet.";
  const myTurn = v.phase === "bidding" && v.turn === "human";
  $("bid-btn").disabled = !myTurn;
  $("dudo-btn").disabled = !myTurn || !v.bid;
  $("next-btn").hidden = v.phase !== "round_over";
  let s = "Round " + v.round_number + " · seed " + v.seed;
  if (v.phase === "bidding") s += myTurn ? " · your turn" : " · DUDO is thinking";
  if (v.phase === "round_over" && v.last_result) s += " · " + (v.last_result.winner === "human" ? "you won" : "DUDO won") + " the round";
  if (v.phase === "game_over") s += " · game over, " + (v.winner === "human" ? "you win" : "DUDO wins") + " (claimed)";
  $("status").textContent = s;
  const log = $("log"); log.innerHTML = "";
  v.log.forEach((e) => { const li = document.createElement("li"); li.className = e.who; li.textContent = (e.who === "referee" ? "REF" : e.who.toUpperCase()) + ": " + e.text; log.appendChild(li); });
  log.scrollTop = log.scrollHeight;

  renderProof(v);

  const a = $("audit");
  if (v.audit) {
    a.hidden = false;
    $("opinion").textContent = v.audit.opinion;
    $("opinion").className = "opinion " + v.audit.opinion;
    const ul = $("findings"); ul.innerHTML = "";
    const lines = v.audit.findings.length ? v.audit.findings : ["Claimed score matches the Box scorebook. No rewind recorded."];
    lines.push("Box tally: you " + v.audit.box_score.human + " · DUDO " + v.audit.box_score.dudo);
    lines.forEach((t) => { const li = document.createElement("li"); li.textContent = t; ul.appendChild(li); });
  } else a.hidden = true;
}

$("new").onclick = async () => render(await call("/api/new", {seed: $("seed").value.trim()}));
$("bid-btn").onclick = async () => game && render(await call("/api/bid", {game_id: game.game_id, quantity: $("qty").value, face: $("face").value}));
$("dudo-btn").onclick = async () => game && render(await call("/api/dudo", {game_id: game.game_id}));
$("next-btn").onclick = async () => game && render(await call("/api/next", {game_id: game.game_id}));
$("verify-btn").onclick = async () => game && render(await call("/api/verify-box", {game_id: game.game_id}));

// Double-click guard: ignore a second click while a request is still in flight.
for (const id of ["new", "bid-btn", "dudo-btn", "next-btn", "verify-btn"]) {
  const el = $(id);
  const fn = el.onclick;
  let busy = false;
  el.onclick = async (ev) => {
    if (busy) return;
    busy = true;
    try { await fn(ev); } finally { busy = false; }
  };
}
