/*
 * The scorer's page: every press is kept on the phone until the server
 * confirms it, and the page says what is waiting.
 *
 * Each form that says what it presses (data-press) is taken over before
 * Datastar sees it. The press gets an id and the time it was made, is written
 * to localStorage, and is sent to the address the page gives
 * (data-presses-url on #scorer; see "Presses sent by a script" in
 * docs/compops.md). It is forgotten only when an answer names its id. A page
 * that gives no such address keeps its forms as they are.
 *
 * The page's markup is replaced as it is updated, so what this script adds to
 * it (the waiting scores, a clock started offline) is drawn again each time.
 * What it has to say goes in #sc-waiting, which no update touches.
 *
 * A score can be named before it is sent ("Who scored?"). The name is a press
 * of its own, sent after the score's and dropped if the score is taken off.
 *
 * Nobody is named in what is stored: a press holds the keys of its match, its
 * user and its player, and a label of the ground and the time.
 */
(function () {
  "use strict";

  var ASK = "compops:scorer:ask:";
  var DEVICE = "compops:scorer:device";
  var PRESS = "compops:scorer:press:";

  // A request that has not been answered by now is taken for lost.
  var TIMEOUT = 15000;
  var LONGEST_WAIT = 30000;
  // Presses older than this are not sent without asking.
  var OLD = 12 * 60 * 60 * 1000;
  // The most presses in one request.
  var BATCH = 50;

  // The server's time, or the device's on a page without scoreboard.js.
  function now() {
    var board = window.compopsScoreboard;
    return Math.round(board ? board.now() : Date.now());
  }

  function main() {
    return document.getElementById("scorer");
  }

  function tell(element, name, detail) {
    if (element) {
      element.dispatchEvent(new CustomEvent(name, { detail: detail }));
    }
  }

  // --- whether to ask who scored --------------------------------------

  // After "+" the page offers the scoring team's players (scorer.html). A
  // scorer who would rather not be asked turns the question off with the
  // button under the teams; the choice is kept in this browser, for the
  // match, and nowhere on the server.
  function asking(match) {
    try {
      return window.localStorage.getItem(ASK + match) !== "off";
    } catch (error) {
      // A browser that keeps nothing asks every time.
      return true;
    }
  }

  function setAsking(match, on) {
    try {
      if (on) {
        window.localStorage.removeItem(ASK + match);
      } else {
        window.localStorage.setItem(ASK + match, "off");
      }
    } catch (error) {
      // Nothing to keep it in; the button still says what was chosen.
    }
  }

  function drawAsking() {
    document.querySelectorAll("[data-ask-match]").forEach(function (toggle) {
      var pressed = asking(toggle.getAttribute("data-ask-match")) ? "true" : "false";
      if (toggle.getAttribute("aria-pressed") !== pressed) {
        toggle.setAttribute("aria-pressed", pressed);
      }
    });
  }

  // --- what is kept on the phone --------------------------------------

  // Every press kept, by id, and those the browser would not store.
  var kept = {};
  var unstored = {};

  function load() {
    var found = {};
    try {
      var storage = window.localStorage;
      for (var index = 0; index < storage.length; index++) {
        var key = storage.key(index);
        if (key && key.indexOf(PRESS) === 0) {
          try {
            var press = JSON.parse(storage.getItem(key));
            if (press && press.id && press.url) {
              found[press.id] = press;
            }
          } catch (error) {
            // Not written by this script.
          }
        }
      }
    } catch (error) {
      // No storage to read.
    }
    Object.keys(unstored).forEach(function (id) {
      found[id] = kept[id];
    });
    kept = found;
  }

  function save(press) {
    kept[press.id] = press;
    try {
      window.localStorage.setItem(PRESS + press.id, JSON.stringify(press));
      delete unstored[press.id];
    } catch (error) {
      unstored[press.id] = true;
    }
  }

  function drop(press) {
    delete kept[press.id];
    delete unstored[press.id];
    try {
      window.localStorage.removeItem(PRESS + press.id);
    } catch (error) {
      // It was never stored.
    }
  }

  function inOrder() {
    return Object.keys(kept)
      .map(function (id) {
        return kept[id];
      })
      .sort(function (one, other) {
        return one.n - other.n || one.at - other.at;
      });
  }

  function waiting() {
    return inOrder().filter(function (press) {
      return !press.refused;
    });
  }

  // crypto.randomUUID is only for pages served over https.
  function uuid() {
    var crypto = window.crypto;
    if (crypto && crypto.randomUUID) {
      return crypto.randomUUID();
    }
    var bytes = new Uint8Array(16);
    if (crypto && crypto.getRandomValues) {
      crypto.getRandomValues(bytes);
    } else {
      for (var index = 0; index < 16; index++) {
        bytes[index] = Math.floor(Math.random() * 256);
      }
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    var hex = Array.prototype.map
      .call(bytes, function (byte) {
        return (byte < 16 ? "0" : "") + byte.toString(16);
      })
      .join("");
    return [
      hex.slice(0, 8),
      hex.slice(8, 12),
      hex.slice(12, 16),
      hex.slice(16, 20),
      hex.slice(20),
    ].join("-");
  }

  var deviceId = null;

  function device() {
    if (deviceId === null) {
      try {
        deviceId = window.localStorage.getItem(DEVICE);
        if (!deviceId) {
          deviceId = uuid();
          window.localStorage.setItem(DEVICE, deviceId);
        }
      } catch (error) {
        deviceId = deviceId || uuid();
      }
    }
    return deviceId;
  }

  // --- what the server has counted ------------------------------------

  // The last answer's score. It is newer than the page's until the page is
  // next updated, and after that for as long as the page's copy leaves out a
  // press that has been confirmed (settled).
  var answered = null;
  var settled = [];

  // A side's buttons and score, with what the server said of them.
  function rowOf(side) {
    var output = document.getElementById("sc-" + side + "-score");
    return output && output.closest(".sc-row");
  }

  // The match on the page as the server last said it was, or null when the
  // page has none, or does not give the address to send presses to.
  function board() {
    var element = main();
    if (!element || !element.dataset.pressesUrl) {
      return null;
    }
    var data = element.dataset;
    var seen = (data.seen || "").split(" ");
    var unseen = function (press) {
      return press.url === data.pressesUrl && seen.indexOf(press.id) === -1;
    };
    settled = settled.filter(function (press) {
      return press.url !== data.pressesUrl || unseen(press);
    });
    var recent = settled.filter(unseen);
    var found = {
      element: element,
      url: data.pressesUrl,
      match: data.match,
      label: data.label,
      event: Number(data.lastEvent) || null,
      score: {},
      // Confirmed, but not in the page's copy yet; and not confirmed.
      recent: recent,
      pending: waiting().filter(function (press) {
        return press.user === auth.user && unseen(press);
      }),
      events: {},
    };
    ["home", "away"].forEach(function (side) {
      var row = rowOf(side);
      found.score[side] = row ? Number(row.dataset.score) : 0;
      try {
        found.events[side] = JSON.parse(row.dataset.events);
      } catch (error) {
        found.events[side] = [];
      }
    });
    if (
      answered &&
      answered.url === found.url &&
      (recent.length || answered.copy === data.now)
    ) {
      found.score = answered.score;
      found.event = answered.score.event;
    }
    return found;
  }

  // The score with what is waiting on this phone.
  function shown(match, side) {
    var score = match.score[side];
    match.pending.forEach(function (press) {
      if (press.side === side) {
        score += press.kind === "score" ? 1 : press.kind === "undo" ? -1 : 0;
      }
    });
    return Math.max(0, score);
  }

  // Whether a press, a "−" or a name, is about a score: by the press that made
  // the score, or by its event.
  function isAbout(press, score) {
    return Boolean(
      (press.event && press.event === score.event) ||
        (press.press && press.press === score.press)
    );
  }

  // How a press says which score it is about.
  function aboutScore(score) {
    return score.event ? { event: score.event } : { press: score.press };
  }

  // The scores of a side that "−" could take off, the latest last: those the
  // server has, then those of this phone that the page's copy leaves out.
  function standing(match, side) {
    var local = match.recent.concat(match.pending);
    var scores = match.events[side].map(function (pair) {
      return { event: pair[0], press: pair[1], player: pair[2], name: pair[3] };
    });
    local.forEach(function (press) {
      if (press.kind === "score" && press.side === side) {
        scores.push({ event: null, press: press.id });
      }
    });
    return scores.filter(function (score) {
      return !local.some(function (press) {
        return press.kind === "undo" && isAbout(press, score);
      });
    });
  }

  // --- who scored -----------------------------------------------------

  // The score being asked about, with its side, or null. The question is
  // shown by the page's pick signal, which is the side while this script asks.
  var picking = null;

  function pick(side, score) {
    picking = score ? { side: side, event: score.event, press: score.press } : null;
    tell(document.body, "compops-pick", score ? side : 0);
  }

  // Forget the names of a score that are still waiting: it is named again, or
  // it is taken off.
  function forgetNames(match, score) {
    match.pending.forEach(function (press) {
      if (press.kind === "player" && isAbout(press, score)) {
        drop(press);
      }
    });
  }

  // --- a press --------------------------------------------------------

  function make(match, kind, more) {
    var last = inOrder().pop();
    var press = {
      id: uuid(),
      n: last ? last.n + 1 : 1,
      match: match.match,
      url: match.url,
      label: match.label,
      user: auth.user,
      device: device(),
      kind: kind,
      at: now(),
      // The last event the page knew of: how the server tells whether the
      // score has been changed elsewhere since.
      known: match.event,
    };
    Object.keys(more).forEach(function (name) {
      press[name] = more[name];
    });
    save(press);
    return press;
  }

  function take(match, form) {
    var kind = form.dataset.press;
    var side = form.dataset.side;
    if (kind === "score") {
      var score = make(match, kind, { side: side });
      // A team with no players has no question on the page.
      if (asking(match.match) && document.getElementById("sc-pick-" + side)) {
        pick(side, { event: null, press: score.id });
      }
    } else if (kind === "undo") {
      var latest = standing(match, side).pop();
      if (latest) {
        forgetNames(match, latest);
        make(match, kind, Object.assign({ side: side }, aboutScore(latest)));
      } else if (shown(match, side) > 0) {
        // A score kept before the event log has no event to name.
        make(match, kind, { side: side });
      }
    } else if (kind === "start") {
      if (!startOf(match)) {
        make(match, kind, {});
      }
    } else if (kind === "player") {
      // The question closes when its score is no longer the latest (drawSide),
      // so the answer is about the latest.
      var scored = standing(match, side).pop();
      if (scored) {
        forgetNames(match, scored);
        make(
          match,
          kind,
          Object.assign(
            {
              side: side,
              player: form.querySelector("input[name=player]").value || null,
            },
            aboutScore(scored)
          )
        );
      }
      pick(side, null);
    }
    draw();
    // A press waits with the others while the page waits to try again after a
    // failure, but not because another match's presses are held.
    if (timer === null || !failures) {
      flush();
    }
  }

  // --- sending --------------------------------------------------------

  // Who is signed in, and the form token that goes with them: from the page
  // as it was loaded, and after that only from the server's own answer.
  var auth = { user: null, token: null };
  var signedOut = false;
  var sending = false;
  // Asked to send while it was sending: there may be more that can go now.
  var wanted = false;
  var failures = 0;
  var timer = null;
  // What is known of a user's presses for a match, by user and address.
  var states = {};

  // Thrown when there is nothing to do but try again later.
  var LATER = {};

  function stateOf(press) {
    var key = press.user + " " + press.url;
    states[key] = states[key] || {};
    return states[key];
  }

  // The server has answered for a press that the page's copy lists, though
  // the answer may not have reached this phone. Its own scorer's page asks
  // again and is told; it is not for another scorer to send. This is stored,
  // because the page lists only the presses of the match it shows.
  function markSeen() {
    var element = main();
    var seen = ((element && element.dataset.seen) || "").split(" ");
    waiting().forEach(function (press) {
      if (!press.seen && seen.indexOf(press.id) !== -1) {
        press.seen = true;
        save(press);
      }
    });
  }

  // The presses that wait, for one user and one match at a time.
  function groups() {
    var found = [];
    var byKey = {};
    waiting().forEach(function (press) {
      if (press.seen && press.user !== auth.user) {
        return;
      }
      var key = press.user + " " + press.url;
      if (!byKey[key]) {
        byKey[key] = { url: press.url, state: stateOf(press), presses: [] };
        found.push(byKey[key]);
      }
      byKey[key].presses.push(press);
    });
    return found;
  }

  // What the scorer has to be asked before a group is sent, if anything.
  function question(group) {
    if (group.presses[0].user !== auth.user) {
      return "other";
    }
    var old = group.presses.some(function (press) {
      return !press.old && now() - press.at > OLD;
    });
    return old ? "old" : group.state.changed ? "changed" : null;
  }

  async function call(url, body) {
    var controller = new AbortController();
    var stop = setTimeout(function () {
      controller.abort();
    }, TIMEOUT);
    var status, text;
    try {
      var response = await fetch(url, {
        method: body ? "POST" : "GET",
        body: body && JSON.stringify(body),
        headers: Object.assign(
          { Accept: "application/json" },
          body && { "Content-Type": "application/json", "X-CSRFToken": auth.token }
        ),
        cache: "no-store",
        credentials: "same-origin",
        // A redirect is to a page, which is no answer.
        redirect: "manual",
        signal: controller.signal,
      });
      status = response.status;
      text = await response.text();
    } catch (error) {
      setConnected(false);
      throw LATER;
    } finally {
      clearTimeout(stop);
    }
    if (status < 200 || (status >= 300 && status < 400) || status >= 500) {
      throw LATER;
    } else if (status === 408 || status === 429) {
      throw LATER;
    }
    var data = null;
    try {
      data = JSON.parse(text);
    } catch (error) {
      // Not from the address it was sent to.
    }
    if (status === 200 && !data) {
      throw LATER;
    }
    heard = now();
    if (status === 401) {
      signedOut = true;
      throw LATER;
    }
    return { status: status, data: data || {} };
  }

  // Why a group stays where it is, from an answer that is not 200.
  function hold(group, answer) {
    group.state.held = {
      why: answer.status === 404 ? "missing" : answer.data.error || "refused",
      reason: answer.data.reason || "",
    };
  }

  // Ask the server who is signed in, for a fresh form token.
  async function identify(url) {
    var answer = await call(url);
    if (answer.status === 200 && answer.data.token) {
      if (signedOut) {
        signedOut = false;
        reconnect();
      }
      auth = { user: String(answer.data.user), token: answer.data.token };
    }
    return answer;
  }

  async function send(group) {
    var sure = Boolean(group.presses[0].sure);
    var batch = [];
    while (
      batch.length < BATCH &&
      batch.length < group.presses.length &&
      Boolean(group.presses[batch.length].sure) === sure
    ) {
      batch.push(group.presses[batch.length]);
    }
    var answer = await call(group.url, {
      device: batch[0].device,
      last_event: batch[0].known,
      confirmed: sure,
      presses: batch.map(function (press) {
        var sent = { id: press.id, kind: press.kind, at: press.at };
        ["side", "event", "press"].forEach(function (name) {
          if (press[name]) {
            sent[name] = press[name];
          }
        });
        if (press.kind === "player") {
          sent.player = press.player;
        }
        return sent;
      }),
    });
    if (answer.status === 403 && !answer.data.error) {
      // The form token is stale, as it is once somebody has signed in.
      return "stale";
    }
    if (answer.status !== 200) {
      hold(group, answer);
      return "held";
    }
    if (!Array.isArray(answer.data.recorded)) {
      throw LATER;
    }
    settle(group, answer.data);
    return "sent";
  }

  function settle(group, data) {
    delete group.state.held;
    data.recorded.forEach(function (id) {
      if (kept[id]) {
        settled.push(kept[id]);
        drop(kept[id]);
      }
    });
    (data.refused || []).forEach(function (refusal) {
      var press = kept[refusal.id];
      if (press) {
        press.refused = { code: refusal.code, reason: refusal.reason };
        save(press);
      }
    });
    group.state.changed = Boolean(data.changed);
    var element = main();
    answered = {
      url: group.url,
      score: data.score,
      copy: element && element.dataset.now,
    };
    // The event stream brings the page up to date. If it does not, ask.
    setTimeout(function () {
      var match = board();
      if (match && (match.recent.length || match.element.dataset.now === answered.copy)) {
        tell(match.element, "compops-refresh");
      }
    }, 1500);
  }

  // Send all there is, in order, one request at a time.
  async function sendAll() {
    var here = main();
    var tried = [];
    var fresh = false;
    for (;;) {
      var left = groups().filter(function (group) {
        return tried.indexOf(group.state) === -1;
      });
      // A match whose presses are held does not hold up another's.
      var next =
        left.filter(function (group) {
          return !group.state.held;
        })[0] || left[0];
      if (signedOut || auth.token === null) {
        var url = next ? next.url : here && here.dataset.pressesUrl;
        if (!url) {
          return;
        }
        var answer = await identify(url);
        if (signedOut || auth.token === null) {
          if (next) {
            hold(next, answer);
            tried.push(next.state);
            continue;
          }
          return;
        }
        fresh = true;
        continue;
      }
      if (!next) {
        return;
      }
      if (question(next)) {
        tried.push(next.state);
        continue;
      }
      var outcome = await send(next);
      if (outcome === "stale") {
        if (fresh) {
          throw LATER;
        }
        auth.token = null;
      } else if (outcome === "held") {
        tried.push(next.state);
      } else if (question(next)) {
        tried.push(next.state);
      }
      draw();
    }
  }

  async function flush() {
    if (sending) {
      wanted = true;
      return;
    }
    clearTimeout(timer);
    timer = null;
    load();
    if (!signedOut && !waiting().length) {
      draw();
      return;
    }
    sending = true;
    wanted = false;
    var again = false;
    try {
      await sendAll();
      failures = 0;
      again = groups().some(function (group) {
        return !question(group);
      });
    } catch (error) {
      if (error !== LATER) {
        // A fault of this script's: say so, and keep what is kept.
        console.error(error);
      }
      failures += 1;
      again = true;
    }
    sending = false;
    if (wanted && !failures) {
      flush();
    } else if (again) {
      later();
    }
    draw();
  }

  // Try again: after a second, then two, four and so on up to half a minute,
  // less a part of it, so that the phones of a ground do not all ask at once.
  function later() {
    var wait = failures ? 1000 * Math.pow(2, Math.min(failures - 1, 5)) : LONGEST_WAIT;
    wait = Math.min(wait, LONGEST_WAIT);
    clearTimeout(timer);
    timer = setTimeout(function () {
      timer = null;
      flush();
    }, wait * (0.5 + Math.random() / 2));
  }

  // There is reason to think that it would work now.
  function wake() {
    failures = 0;
    flush();
  }

  // --- the event stream -----------------------------------------------

  // The page follows the board's event stream (data-init on the body), and
  // Datastar opens it again when it fails or ends. A connection that stalls
  // does neither, so one that has been silent too long is opened again here.
  var connected = false;
  // When the server was last heard from, and when the stream last did
  // anything, by a clock that the time of day does not move.
  var heard = null;
  var stirred = performance.now();

  function setConnected(on) {
    var was = connected;
    connected = on;
    if (was !== on) {
      tell(document.body, "compops-connected", on);
      draw();
    }
    if (on && !was && waiting().length) {
      wake();
    }
  }

  function reconnect() {
    stirred = performance.now();
    tell(document.body, "compops-reconnect");
  }

  document.addEventListener("datastar-fetch", function (event) {
    var detail = event.detail;
    var stream = detail.el === document.body;
    var refresh = Boolean(detail.el) && detail.el.id === "scorer";
    if (!stream && !refresh) {
      return;
    }
    if (stream) {
      stirred = performance.now();
    }
    if (detail.type.indexOf("datastar-patch") === 0) {
      heard = now();
      if (stream) {
        setConnected(true);
      } else if (signedOut) {
        signedOut = false;
        wake();
      }
    } else if (detail.type === "error" && detail.argsRaw.status === "401") {
      var known = signedOut;
      signedOut = true;
      setConnected(connected && !stream);
      if (!known) {
        draw();
        flush();
      }
    } else if (detail.type === "retrying" || (stream && detail.type !== "started")) {
      setConnected(false);
    }
  });

  // --- what the page shows --------------------------------------------

  function setText(element, text) {
    if (element && element.textContent !== text) {
      element.textContent = text;
    }
  }

  // The time of a clock start that the page's copy does not have yet.
  function startOf(match) {
    var starts = match.recent.concat(match.pending).filter(function (press) {
      return press.kind === "start";
    });
    return starts.length ? starts[0].at : null;
  }

  function drawClock(match) {
    var clock = document.getElementById("sb-clock");
    var form = match.element.querySelector("form[data-press=start]");
    if (!clock || !form) {
      return;
    }
    var start = startOf(match);
    form.hidden = start !== null;
    // The button is only there while the server's clock has no start.
    var text = start === null ? "" : String(start);
    if (clock.dataset.start !== text) {
      clock.dataset.start = text;
    }
  }

  function drawSide(match, side) {
    var output = document.getElementById("sc-" + side + "-score");
    if (!output) {
      return;
    }
    var score = shown(match, side);
    setText(output, String(score));
    var section = output.closest(".sc-side");
    if (!section) {
      return;
    }
    var undo = section.querySelector("form[data-press=undo] button");
    if (undo && undo.disabled !== (score === 0)) {
      undo.disabled = score === 0;
    }
    drawWho(match, side, section);
  }

  // Who scored the team's latest score, whether the server has it yet or not.
  function drawWho(match, side, section) {
    var latest = standing(match, side).pop();
    if (picking && picking.side === side && !(latest && isAbout(picking, latest))) {
      pick(side, null);
    }
    var question = document.getElementById("sc-pick-" + side);
    var who = section.querySelector(".sc-who");
    if (!question || !who) {
      return;
    }
    who.style.display = latest ? "" : "none";
    if (!latest) {
      return;
    }
    var player = latest.player || null;
    match.recent.concat(match.pending).forEach(function (press) {
      if (press.kind === "player" && isAbout(press, latest)) {
        player = press.player;
      }
    });
    // A name is the page's own; one who has left the team has no button.
    var name = player && player === latest.player ? latest.name : "";
    question.querySelectorAll("input[name=player]").forEach(function (input) {
      var button = input.form.querySelector("button");
      var chosen = Boolean(player) && input.value === player;
      if (chosen) {
        name = button.textContent;
      }
      button.classList.toggle("on", chosen);
    });
    var words = who.firstElementChild;
    setText(words, name || "Scorer not named");
    words.className = name ? "sc-who-name" : "sc-who-none";
    setText(who.querySelector("button"), name ? "Change" : "Who scored?");
  }

  // A name goes with its score, so names are counted only when alone.
  function counted(presses) {
    var others = presses.filter(function (press) {
      return press.kind !== "player";
    });
    return others.length ? others : presses;
  }

  function count(presses) {
    var found = counted(presses);
    var all = function (kind) {
      return found.every(function (press) {
        return press.kind === kind;
      });
    };
    var what = all("score") ? " score" : all("player") ? " name" : " change";
    return found.length + what + (found.length !== 1 ? "s" : "");
  }

  function are(presses) {
    return counted(presses).length === 1 ? " is " : " are ";
  }

  // " for Field 1, Fri 1 Jan, 10:00", unless that is the match on the page.
  function matchOf(presses, match) {
    var press = presses[0];
    return match && match.url === press.url ? "" : " for " + press.label;
  }

  function teamOf(press, match) {
    var row = rowOf(press.side);
    if (match && match.url === press.url && row) {
      return row.dataset.team;
    }
    return "the " + press.side + " team";
  }

  function action(label, run) {
    return { label: label, run: run };
  }

  function discard(label, presses) {
    return action(label, function () {
      if (window.confirm("Discard " + count(presses) + "? This cannot be undone.")) {
        stateOf(presses[0]).changed = false;
        presses.forEach(drop);
        wake();
      }
    });
  }

  // Change every press of a group and try to send it.
  function change(presses, how) {
    return function () {
      presses.forEach(function (press) {
        how(press);
        save(press);
      });
      stateOf(presses[0]).changed = false;
      wake();
    };
  }

  function groupNote(group, match) {
    var presses = group.presses;
    var state = group.state;
    var many = count(presses);
    var where = matchOf(presses, match);
    var ask = question(group);
    if (ask === "other") {
      return {
        kind: "ask",
        text: state.left
          ? many + where + are(presses) + "left for the scorer who made them."
          : many + where + " by another scorer" + are(presses) + "on this phone, not sent.",
        actions: state.left
          ? []
          : [
              action(
                "Send as mine",
                change(presses, function (press) {
                  press.user = auth.user;
                })
              ),
              discard("Discard", presses),
              action("Leave them", function () {
                state.left = true;
                draw();
              }),
            ],
      };
    }
    if (ask === "old") {
      return {
        kind: "ask",
        text: many + where + are(presses) + "more than 12 hours old, and not sent.",
        actions: [
          action(
            "Send",
            change(presses, function (press) {
              press.old = true;
            })
          ),
          discard("Discard", presses),
        ],
      };
    }
    if (ask === "changed") {
      var score = "";
      if (match && match.url === group.url) {
        score = ["home", "away"]
          .map(function (side) {
            return teamOf({ side: side, url: group.url }, match) + " " + match.score[side];
          })
          .join(", ");
        score = " Without yours it is " + score + ".";
      }
      return {
        kind: "ask",
        text:
          "The score" + where + " was changed elsewhere while you had no connection." +
          score + " " + many + " of yours" + are(presses) + "waiting.",
        actions: [
          action(
            "Add mine",
            change(presses, function (press) {
              press.sure = true;
            })
          ),
          discard("Discard mine", presses),
        ],
      };
    }
    if (state.held && state.held.why === "missing") {
      return {
        kind: "bad",
        text:
          many + where + are(presses) +
          "held on this phone: the server cannot take them now. Keep this page, and keep the paper scorecard as well.",
      };
    }
    if (state.held) {
      return {
        kind: "bad",
        text:
          many + where + " could not be sent. " + state.held.reason +
          " Ask whoever runs the competition. They are kept on this phone.",
      };
    }
    return null;
  }

  function refusalNote(press, match) {
    var time = new Date(press.at).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
    });
    var what = {
      score: "The score for " + teamOf(press, match) + " at " + time + " was not counted",
      undo: "Taking one off " + teamOf(press, match) + " at " + time + " was not counted",
      start: "Starting the clock at " + time + " was not recorded",
      player: "Who scored for " + teamOf(press, match) + " was not saved",
    }[press.kind];
    var where = match && match.url === press.url ? "" : " (" + press.label + ")";
    var text =
      what + where + ": " + press.refused.reason +
      (press.kind === "player" && press.refused.code !== "unknown-score"
        ? " The score still counts, and the name can be added in the admin."
        : "");
    if (press.refused.code === "id-used") {
      // The first scorer's page sent it, and the reply was lost.
      text =
        {
          score: "The score for " + teamOf(press, match),
          undo: "Taking one off " + teamOf(press, match),
          start: "Starting the clock",
          player: "Who scored for " + teamOf(press, match),
        }[press.kind] +
        " at " + time + where +
        " had already reached the server. Check the score before adding it again.";
    }
    return {
      key: press.id,
      kind: "bad",
      text: text,
      actions: [
        action("Dismiss", function () {
          drop(press);
          draw();
        }),
      ],
    };
  }

  // Everything there is to say, the state of things first.
  function notes(region, match) {
    var found = [];
    var held = [];
    var plain = [];
    groups().forEach(function (group) {
      var note = groupNote(group, match);
      if (note) {
        note.key = group.presses[0].user + " " + group.url;
        held.push(note);
      } else {
        plain.push(group);
      }
    });
    var mine = inOrder().filter(function (press) {
      return press.user === auth.user;
    });
    var own = mine.filter(function (press) {
      return !press.refused;
    });
    if (signedOut) {
      found.push({
        key: "signed-out",
        kind: "bad",
        text: own.length
          ? "Sign in again to send " + count(own)
          : "Sign in again to go on scoring",
        link: region.dataset.loginUrl,
      });
    }
    plain.forEach(function (group, index) {
      var presses = group.presses;
      var here = match && match.url === group.url;
      var sendingNow = connected && !failures && now() - presses[0].at < 2000;
      found.push({
        key: "waiting " + index,
        kind: sendingNow ? "ok" : "wait",
        text: sendingNow
          ? "Sending…"
          : count(presses) + matchOf(presses, match) + " waiting to be sent." +
            (here ? " Keep scoring." : ""),
      });
    });
    var minutes = Number(region.dataset.paperMinutes);
    var since = plain.length && failures ? plain[0].presses[0].at : Infinity;
    if (!connected && heard !== null) {
      since = Math.min(since, heard);
    }
    if (now() - since >= minutes * 60000) {
      found.push({
        key: "paper",
        kind: "wait",
        text:
          (minutes ? "No connection for " + minutes + " minutes or more." : "No connection.") +
          " Keep scoring here, and keep the paper scorecard as well.",
      });
    }
    if (Object.keys(unstored).length) {
      found.push({
        key: "unstored",
        kind: "bad",
        text:
          "This browser cannot keep scores. If you close this page, those not sent are lost.",
      });
    }
    if (!mine.length && !held.length && !signedOut) {
      found.unshift({
        key: "sent",
        kind: "ok",
        text: connected || heard === null
          ? "All scores sent"
          : "All scores sent. No connection: keep scoring, and this phone keeps your scores.",
      });
    }
    var refused = mine.filter(function (press) {
      return press.refused;
    });
    return found.concat(
      held,
      refused.map(function (press) {
        return refusalNote(press, match);
      })
    );
  }

  // Change only what is different, so that a button keeps the focus and a
  // screen reader hears only what is new.
  function drawNotes(match) {
    var region = document.getElementById("sc-waiting");
    if (!region) {
      return;
    }
    var old = {};
    Array.prototype.forEach.call(region.children, function (element) {
      old[element.noteKey] = element;
    });
    notes(region, match).forEach(function (note, index) {
      var element = old[note.key];
      delete old[note.key];
      if (!element) {
        element = document.createElement("div");
        element.noteKey = note.key;
        element.appendChild(document.createElement("p"));
      }
      var words = element.firstChild;
      if (note.link && !words.firstElementChild) {
        words.appendChild(document.createElement("a"));
        words.firstElementChild.target = "_blank";
        words.firstElementChild.href = note.link;
        words.appendChild(document.createTextNode(" (opens in another tab)"));
      }
      setText(note.link ? words.firstElementChild : words, note.text);
      if (element.className !== "sc-note " + note.kind) {
        element.className = "sc-note " + note.kind;
      }
      var actions = note.actions || [];
      while (element.children.length > actions.length + 1) {
        element.removeChild(element.lastChild);
      }
      actions.forEach(function (each, place) {
        var button = element.children[place + 1];
        if (!button) {
          button = document.createElement("button");
          button.type = "button";
          element.appendChild(button);
        }
        setText(button, each.label);
        button.onclick = each.run;
      });
      if (region.children[index] !== element) {
        region.insertBefore(element, region.children[index] || null);
      }
    });
    Object.keys(old).forEach(function (key) {
      region.removeChild(old[key]);
    });
    region.hidden = false;
  }

  var synced = null;

  function draw() {
    drawAsking();
    var element = main();
    // A match with no clock still gives the server's time.
    if (
      element &&
      element.dataset.now &&
      element.dataset.now !== synced &&
      !document.getElementById("sb-clock") &&
      window.compopsScoreboard
    ) {
      synced = element.dataset.now;
      window.compopsScoreboard.sync(synced);
    }
    markSeen();
    var match = board();
    if (match) {
      drawClock(match);
      drawSide(match, "home");
      drawSide(match, "away");
    }
    drawNotes(match);
  }

  // --- what starts it -------------------------------------------------

  document.addEventListener("click", function (event) {
    var toggle = event.target.closest("[data-ask-match]");
    if (!toggle) {
      return;
    }
    var match = toggle.getAttribute("data-ask-match");
    setAsking(match, !asking(match));
    draw();
  });

  // "Who scored?" and "Skip", in the capture phase, before Datastar's own
  // handler asks about the latest score that the server has.
  document.addEventListener(
    "click",
    function (event) {
      var button = event.target.closest("#scorer [data-pick]");
      var match = button && board();
      if (match) {
        event.stopImmediatePropagation();
        var side = button.dataset.pick;
        pick(side, side ? standing(match, side).pop() : null);
      }
    },
    true
  );

  // In the capture phase, before Datastar's own handler sends the form.
  document.addEventListener(
    "submit",
    function (event) {
      var form = event.target;
      var match = form.closest("#scorer") && form.dataset.press ? board() : null;
      if (match) {
        event.preventDefault();
        event.stopImmediatePropagation();
        take(match, form);
        return;
      }
      // Sent as it is, the form says whether to ask who scored.
      var ask = form.querySelector("input[name=ask]");
      var toggle = form.closest("#scorer");
      toggle = toggle && toggle.querySelector("[data-ask-match]");
      if (ask && toggle) {
        ask.value = asking(toggle.getAttribute("data-ask-match")) ? "1" : "0";
      }
    },
    true
  );

  window.addEventListener("beforeunload", function (event) {
    var own = waiting().some(function (press) {
      return press.user === auth.user;
    });
    if (own) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  // Another tab has kept a press, or sent one.
  window.addEventListener("storage", function (event) {
    if (event.key === null || event.key.indexOf(PRESS) === 0) {
      load();
      draw();
    }
  });

  window.addEventListener("offline", function () {
    setConnected(false);
  });

  window.addEventListener("online", function () {
    if (!connected) {
      reconnect();
    }
    wake();
  });

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      // Datastar closes the stream of a hidden page, and has just opened it.
      stirred = performance.now();
      wake();
    }
  });

  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      reconnect();
      wake();
    }
  });

  function start() {
    var element = main();
    if (!element) {
      return;
    }
    var token = element.querySelector("input[name=csrfmiddlewaretoken]");
    auth = {
      user: element.dataset.user || null,
      token: token ? token.value : null,
    };
    if (window.compopsScoreboard) {
      window.compopsScoreboard.allowForSleep();
    }
    // The page has just come from the server.
    heard = now();
    load();
    draw();
    // Every update of the page has a new data-now.
    new MutationObserver(draw).observe(document.body, {
      subtree: true,
      attributes: true,
      attributeFilter: ["aria-pressed", "data-now", "data-presses-url"],
    });
    var region = document.getElementById("sc-waiting");
    var sync = (region && Number(region.dataset.sync)) || 10;
    var silence = Math.max(60, sync * 3) * 1000;
    setInterval(function () {
      if (!document.hidden && performance.now() - stirred > silence) {
        setConnected(false);
        reconnect();
      }
      draw();
    }, 5000);
    flush();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
