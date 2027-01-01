/*
 * The clock of a scoreboard (and of its scorer's page).
 *
 * Nothing pushes the clock. The server renders #sb-clock with the moment the
 * clock runs from and the list of the match's periods and breaks, and this
 * script counts from them: the time left, the phase's name and colour, the
 * period dots, and a horn when a period starts or ends. It is the same sum
 * as Clock.at in compops/scoreboard.py.
 *
 * The page's own clock may be wrong, so the server sends its time too, with
 * each rendering (data-now) and every few seconds down the event stream
 * (sync), and the script counts in the server's time.
 *
 * The clock is drawn when what it shows is due to change, and not between:
 * once a second, or ten times in a period's last minute. It is drawn again,
 * before the next frame is painted, whenever the page is changed under it,
 * as a live update does.
 */
(function () {
  "use strict";

  // What the clock says when it is not in a period or a break. A period's
  // name and a break's come from the server (data-names): "1st Half", "Half
  // time", or nothing at all for the one period of a match that has one.
  var LABELS = {
    ready: "Ready",
    before: "Starts in",
    over: "Full time",
  };

  function labelOf(data, moment) {
    if (moment.index === null) {
      return LABELS[moment.kind];
    }
    // A template that left the names out gets the plain ones.
    var names = listOf("names", data.names);
    if (names && typeof names[moment.index] === "string") {
      return names[moment.index];
    }
    return moment.kind === "break" ? "Break" : "Period " + moment.period;
  }

  // The page's time, from a clock that only runs forward: the time of day
  // (Date.now) is moved about when the device sets its clock.
  function pageNow() {
    return performance.timeOrigin + performance.now();
  }

  // How far the server's time is ahead of the page's. Each time the server
  // says its time, the saying took a moment to arrive, so it reads early by
  // that much: of the sayings of the last two minutes, the largest
  // difference is nearest the truth. Older ones are forgotten, so a page
  // clock that drifts is followed.
  var WINDOW = 120000;
  var samples = [];
  var target = null;
  var seen = null;

  // The difference the clock is counted with. It follows the best estimate
  // at a twentieth of the clock's own speed, so that a better estimate does
  // not make the clock stall or skip; a clock that is far out is put right
  // at once.
  var SLEW = 0.05;
  var FAR = 2000;
  var offset = null;
  var slewed = null;

  // Some browsers stop performance.now() while the device sleeps, so a page
  // that is offline wakes with its clock behind by as long as it slept. The
  // time of day goes on, and may be used to put that right (allowForSleep):
  // by how much it has moved further than the page's clock since the server
  // last said its time. A little is not sleep, and a move backwards is the
  // device's clock being set. Only the scorer's page asks for this.
  var ASLEEP = 2000;
  var allowed = false;
  var ahead = null;

  function slept() {
    if (!allowed || ahead === null) {
      return 0;
    }
    var further = Date.now() - pageNow() - ahead;
    return further > ASLEEP ? further : 0;
  }

  function sync(serverNow) {
    var at = pageNow();
    ahead = Date.now() - at;
    samples.push([at, Number(serverNow) - at]);
    while (samples.length > 1 && at - samples[0][0] > WINDOW) {
      samples.shift();
    }
    target = samples[0][1];
    for (var index = 1; index < samples.length; index++) {
      target = Math.max(target, samples[index][1]);
    }
    return target;
  }

  // The server's time now, as nearly as the page can tell.
  function serverTime() {
    var at = pageNow();
    if (target === null) {
      return at;
    }
    var sleep = slept();
    var gap = target - (offset === null ? target : offset);
    var reach = slewed === null ? 0 : Math.max(0, at - slewed) * SLEW;
    if (offset === null || Math.abs(gap) > FAR || Math.abs(gap) <= reach) {
      offset = target;
    } else {
      offset += gap > 0 ? reach : -reach;
    }
    slewed = at;
    return at + offset + sleep;
  }

  var last = null;
  var audio = null;

  // A list the server wrote as JSON in an attribute of #sb-clock. It is
  // read again only when the attribute changes, not at every tick.
  var parsed = {};

  function listOf(name, text) {
    var known = parsed[name];
    if (!known || known.text !== text) {
      var list = null;
      try {
        list = JSON.parse(text || "null");
      } catch (error) {
        // A template that left the list out, or wrote it wrongly.
      }
      known = parsed[name] = { text: text, list: Array.isArray(list) ? list : null };
    }
    return known.list;
  }

  // The periods and breaks, as the server lists them (data-phases): a break
  // need not be as long as the next, half time for one. A template that
  // left the list out gets breaks that are all the same.
  function phasesOf(data) {
    var listed = listOf("phases", data.phases);
    if (listed && listed.length) {
      return listed;
    }
    var periods = Number(data.periods);
    var period = Number(data.period);
    var pause = Number(data.pause);
    var phases = [];
    for (var number = 0; number < periods; number++) {
      if (number && pause) {
        phases.push(["break", pause]);
      }
      phases.push(["period", period]);
    }
    return phases;
  }

  function momentAt(data, now) {
    var period = Number(data.period);
    if (!data.start) {
      return { kind: "ready", index: null, period: 1, remaining: period, exact: period };
    }
    var elapsed = (now - Number(data.start)) / 1000;
    if (elapsed < 0) {
      return {
        kind: "before",
        index: null,
        period: 1,
        remaining: Math.ceil(-elapsed),
        exact: -elapsed,
      };
    }
    var phases = phasesOf(data);
    var played = 0;
    for (var index = 0; index < phases.length; index++) {
      var kind = phases[index][0];
      var seconds = phases[index][1];
      if (kind === "period") {
        played += 1;
      }
      if (elapsed < seconds) {
        return {
          kind: kind,
          index: index,
          period: played + (kind === "break" ? 1 : 0),
          remaining: Math.ceil(seconds - elapsed),
          exact: seconds - elapsed,
        };
      }
      elapsed -= seconds;
    }
    return { kind: "over", index: null, period: null, remaining: 0, exact: 0 };
  }

  function display(moment) {
    // The last minute of a period is shown to a tenth of a second, cut
    // short, not rounded: the clock reads 0.0 only when the period is over.
    if (moment.kind === "period" && moment.exact < 60) {
      return (Math.floor(moment.exact * 10) / 10).toFixed(1);
    }
    var remaining = moment.remaining;
    var seconds = remaining % 60;
    var minutes = Math.floor(remaining / 60) % 60;
    var hours = Math.floor(remaining / 3600);
    var pad = function (n) {
      return (n < 10 ? "0" : "") + n;
    };
    return (hours ? hours + ":" : "") + pad(minutes) + ":" + pad(seconds);
  }

  function horn() {
    if (!audio) {
      return;
    }
    var at = audio.currentTime;
    var gain = audio.createGain();
    gain.connect(audio.destination);
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(0.6, at + 0.05);
    gain.gain.setValueAtTime(0.6, at + 1.3);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 1.6);
    [196, 247, 294].forEach(function (frequency) {
      var tone = audio.createOscillator();
      tone.type = "sawtooth";
      tone.frequency.value = frequency;
      tone.connect(gain);
      tone.start(at);
      tone.stop(at + 1.6);
    });
  }

  // The template that drew the board. When a live update brings a board
  // drawn by another (the next match's division has its own, or this one
  // was edited), the rest of the page is the old template's, so the page
  // loads itself again.
  var drawnBy = null;

  // How long until the clock shows something else, in milliseconds: the
  // next tenth of a second in a period's last minute, else the next second.
  // Never more than a second, so a clock that is standing is looked at
  // again, and no less than a millisecond, so the moment has passed.
  function due(moment) {
    if (moment.kind === "ready" || moment.kind === "over") {
      return 1000;
    }
    var exact = moment.exact;
    var left =
      moment.kind === "period" && exact < 60
        ? exact - Math.floor(exact * 10) / 10
        : exact - (Math.ceil(exact) - 1);
    return Math.min(1000, Math.max(0, left * 1000) + 1);
  }

  var timer = null;
  var watcher = null;

  // Draw the clock, and come back when it is next due to change.
  function tick() {
    clearTimeout(timer);
    timer = setTimeout(tick, draw());
    // What the drawing changed is not news.
    if (watcher) {
      watcher.takeRecords();
    }
  }

  function draw() {
    // A template with several boards marks each with the template's key.
    var board = document.querySelector("[data-template]");
    var template = board ? board.getAttribute("data-template") : null;
    if (drawnBy !== null && template !== null && template !== drawnBy) {
      drawnBy = template;
      window.location.reload();
      return 1000;
    }
    if (template !== null) {
      drawnBy = template;
    }
    var clock = document.getElementById("sb-clock");
    if (!clock) {
      last = null;
      return 1000;
    }
    var data = clock.dataset;
    if (data.now !== seen) {
      seen = data.now;
      sync(data.now);
    }
    var moment = momentAt(data, serverTime());
    var label = labelOf(data, moment);
    // A template of the project's, or one written in the admin, may leave
    // out the label or the dots; the time is what a clock is for.
    var time = document.getElementById("sb-time");
    var text = display(moment);
    if (time && time.textContent !== text) {
      time.textContent = text;
    }
    var name = document.getElementById("sb-label");
    if (name && name.textContent !== label) {
      name.textContent = label;
    }
    ["ready", "before", "period", "break", "over"].forEach(function (kind) {
      clock.classList.toggle(kind, kind === moment.kind);
    });
    var dots = document.querySelectorAll("#sb-dots li");
    dots.forEach(function (dot, index) {
      var done = moment.kind === "over" || (moment.index !== null && index < moment.index);
      dot.classList.toggle("done", done);
      dot.classList.toggle("on", moment.index === index);
    });
    // A horn when a period starts or ends: when the phase changes while the
    // same match's clock is on the page.
    var key = data.match + ":" + data.start;
    var phase = moment.kind + ":" + moment.index;
    if (last && last.key === key && last.phase !== phase && moment.kind !== "before") {
      horn();
    }
    last = { key: key, phase: phase };
    return due(moment);
  }

  // Who scored: the board carries the latest score that names its scorer
  // (#sb-scored, hidden). When a newer one arrives, its contents are swept
  // across #sb-flash for data-seconds, then swept off to show the board
  // beneath. The first one a page sees is old news, and a correction that
  // brings back an earlier score is not news at all, so only a score newer
  // than any seen is shown. The flash carries data-ignore-morph, so the
  // updates that arrive while it shows leave it be.
  var scoredSeen = 0;
  var flashTimer = null;

  function scoredEvent() {
    var scored = document.getElementById("sb-scored");
    return scored ? Number(scored.getAttribute("data-event")) : 0;
  }

  function flash() {
    var scored = document.getElementById("sb-scored");
    var target = document.getElementById("sb-flash");
    if (!scored || !target) {
      return;
    }
    var event = scoredEvent();
    if (event <= scoredSeen) {
      return;
    }
    scoredSeen = event;
    var seconds = Number(scored.getAttribute("data-seconds")) || 8;
    target.innerHTML = scored.innerHTML;
    target.setAttribute("data-side", scored.getAttribute("data-side") || "");
    target.classList.remove("out");
    // A frame in its resting place first, so the sweep in is seen.
    void target.offsetWidth;
    target.classList.add("on");
    clearTimeout(flashTimer);
    flashTimer = setTimeout(function () {
      target.classList.add("out");
      flashTimer = setTimeout(function () {
        target.classList.remove("on", "out");
      }, 600);
    }, seconds * 1000);
  }

  function start() {
    tick();
    scoredSeen = scoredEvent();
    setInterval(flash, 100);
    // A live update puts the board on the page as the server drew it, with
    // the time it was then. The clock is drawn again as soon as the page
    // changes, which is before the browser paints it.
    watcher = new MutationObserver(tick);
    watcher.observe(document.body, {
      subtree: true,
      childList: true,
      characterData: true,
      attributes: true,
    });
    // A browser plays no sound until the page has been touched.
    var sound = document.getElementById("sb-sound");
    if (sound) {
      sound.addEventListener("click", function () {
        var Context = window.AudioContext || window.webkitAudioContext;
        audio = audio || new Context();
        audio.resume();
        horn();
        sound.hidden = true;
        document.body.classList.add("sound-on");
      });
    }
  }

  // For the tests, and for a page that wants to sound the horn itself.
  window.compopsScoreboard = {
    momentAt: momentAt,
    display: display,
    labelOf: labelOf,
    // The server says its time every few seconds, down the event stream.
    sync: sync,
    // The server's time, as the clock is counted with.
    now: serverTime,
    // Count the time that the device slept while it was offline.
    allowForSleep: function () {
      allowed = true;
    },
    horn: horn,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
