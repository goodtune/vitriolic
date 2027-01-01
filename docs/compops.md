# Tournament Ops

`tournamentcontrol.competition.compops` is a mountable site for running a tournament day: a results and live-stream dashboard for the ops desk and a commentary booth per streamed ground.
Pages update live over Server-Sent Events using [Datastar](https://data-star.dev) (vendored, 1.0.4); the rest of the admin is untouched.

## Mounting

```python
# urls.py
from tournamentcontrol.competition.compops.sites import CompOpsSite

urlpatterns += [path("compops/", CompOpsSite().urls)]
```

Install the extra: `pip install vitriolic[async]` (adds `datastar-py` and `redis`).
Nothing happens unless the site is mounted.

Add `"touchtechnology.common.middleware.DatastarMiddleware"` to `MIDDLEWARE`; it sets `request.datastar`, and `CompOpsSite()` raises `ImproperlyConfigured` without it.

Do not use `"django.middleware.gzip.GZipMiddleware"`. It compresses each chunk of an async stream as a separate gzip member, and browsers decode only the first.
The page gets its opening snapshot and no live update after it.
Use `"touchtechnology.common.middleware.GZipMiddleware"` in its place.
It leaves `text/event-stream` responses uncompressed and compresses everything else as Django's does.
To leave out more types, subclass it and extend `excluded_content_types`. The system check `tournamentcontrol.competition.E005` fails while Django's is in `MIDDLEWARE`.

The templates use template partials (`{% partialdef %}` and `{% partial %}`) without `{% load %}`, and the views render a partial by name, for example `day.html#results`. Django 6.0 and later have partials built in and need no settings.
Django 5.2 needs three settings, set out in [Template partials on Django 5.2](#template-partials-on-django-52).

The booth refuses an action with a normal 200 response that carries the reason in the lamp.
Datastar drops the body of non-200 responses, so a refusal that used an error status would never reach the page.
The lamp, like a ground's block in the day page's streams column and a result row with an open Edit or a refused save, is then held: the snapshot a reconnect sends passes over it, and the next action, or a push about the same ground or match, releases it.
The template comment above `match_row` in `day.html` explains the mechanism.

## Pages

The site has three levels, each leading down to the next.

- The home page (`compops:index`) lists every season, whether or not it is enabled.
  The seasons being played come first, each with a button that opens today's page, or the next day with matches on a rest day.
  The next five seasons to start and the last five to end follow, and then every season under its competition.
  A season with no dated matches appears only in that last list.
- The season page (`compops:season`) lists the season's days with matches.
  Each day shows how many matches it has and whether its results are all in, still to enter today, or missing from a day gone by.
  Those who may open the season's booths get a link to them.
- The day page (`compops:day`) is the dashboard.
  In its streams column, each ground's name leads to that ground's booth for those who may open it.
- A booth (`compops:booth`) shows today at its ground.
  A stream usually starts before its match does, to introduce it.
  So when nothing is on air, and no match that has kicked off is still to be ended, the lamp is the next match's: it names that match, shows STANDBY once the match is armed, and puts it on air before its kick-off time.
  It follows the ground: its lamp is the match on air, or the next to go, and its strip is the match before, the match now and the match after by the clock.
  The match now changes at the next match's kick-off time, not when a match ends.
- A booth opened on one match (`compops:booth-match`) is that match's, whatever the clock says.
  Its lamp, its buttons and its panes are about that match, and its strip is the matches either side of it.
  Each match in a strip or a runsheet is a link to its own booth, so a commentator can be sent the address and get set before their match starts.
  One match of a ground is on air at a time: while another is, the view says which, links to it and offers no button to go on air.
  The page sends its match as the `view` signal with every request it makes, its event stream among them; "Follow the ground" leads back.
- The arrows in a booth's header step to the ground's nearest earlier and later days with matches, as `?day=YYYYMMDD`.
  Another day's booth is for looking over: it shows that day's matches and panes, and has no button that acts on the broadcast.
  Its top bar leads back up to the season and the home page, and steps to the nearest earlier and later days with matches.

Someone who is not staff gets a shorter home page: the seasons whose booths they may open, each leading to its booths (see [Who can do what](#who-can-do-what)).

A season is placed by the date where it is played, from its `timezone`.
Any day of any season can be opened, so a past day can be corrected or shown in training, and a coming one explored before it starts.

## Scoreboards

Every ground of a season has a scoreboard: the score of the match being played, and a clock that counts its periods down.

| Page | Route | For |
| --- | --- | --- |
| The board | `compops:scoreboard` | a large screen at the ground |
| The overlay | `compops:scoreboard-overlay` | a 1920x1080 frame over the live stream, with nothing behind it |
| The scorer | `compops:scorer` | a phone, with a button to add one and to take one off for each team |
| The timekeeper | `compops:timekeeper` | whoever sounds the hooter: one button that starts the clocks of every field of a venue |

`compops:scoreboard-index` lists a season's grounds with a link to each page.

The board, the overlay and their events are served for a disabled competition or season and for a draft division, on purpose: a screen at the ground must not go dark because of a publishing switch (see [What the public site shows](visibility.md)).

### The score

The scoreboard keeps a progress score on the match (`home_team_progress_score` and `away_team_progress_score`).
It is not the result.
The result is still `home_team_score` and `away_team_score`, entered on the ops page, and only the result moves a ladder.
Until a progress score is kept, the board shows the result if the match has one.

Each press of a scorer's button is published on a channel of its own, `season:<id>:scoreboard`.
The boards of that ground are sent the new score at once.
The day page is told on the season's own channel, for [the line under the match](#the-result-and-the-scorers), with an event that is not kept: the ops desk's activity does not list the presses.

### The event log

Each press is also recorded as a `MatchEvent`: what happened in the match, when, and who recorded it.

| Kind | Recorded when |
| --- | --- |
| `start` | a press really started the clock, from the scorer's page or the venue's timekeeper |
| `score` | the scorer pressed "+" for a team; it has one point |
| `dismissal` | someone added one in the admin; the scorer's page does not record them yet |
| `correction` | the scorer pressed "−", or someone corrected an event in the admin |

An event also keeps where the scoreboard clock was: the period and the seconds left of it.
A match with no clock, or an event out of a period, has neither.

Nothing in the log is edited or deleted to put a mistake right.
A correction is a new event that reverses an earlier one, and an event is reversed once at most.
The live events are those that are neither corrections nor reversed.
"−" reverses the team's latest live score.
A team whose score was kept before the log, with no live score to reverse, only has one taken off.

The events are the record, and the progress scores are their running total, kept for the boards to read.
Each press changes both in one transaction, under a lock on the match's row, so two scorers pressing at once are written one after the other and neither press is lost.
`Match.recount_progress_scores()` sets the progress scores to what the live score events add up to.
Nothing in the log saves the match, so the log never moves a ladder.

A match is in progress (`Match.in_progress`, `Match.objects.in_progress()`) when it is not a bye, has no result and has started: it has a start event, a live score or a clock started by hand.
A venue whose clocks start on time records no start event, so a match there is in progress from its first score.

### When the connection drops

The scorer's page keeps every press on the phone until the server confirms it, so a scorer can keep a whole match with no connection.
A strip at the bottom of the page says how things are:

| It says | What to do |
| --- | --- |
| All scores sent | nothing |
| 3 scores waiting to be sent | keep scoring; they are sent when the connection is back |
| No connection for 5 minutes or more | keep scoring, and keep the paper scorecard as well |
| Sign in again to send 3 scores | follow the link, sign in on the tab it opens, and come back |
| The score was changed elsewhere | choose "Add mine", or "Discard mine" if the other phone recorded the same scores |
| 1 score by another scorer is on this phone | send it as yours, discard it, or leave it for the scorer who made it |
| 2 scores are more than 12 hours old | send them or discard them |
| 3 scores could not be sent | ask whoever runs the competition; the phone keeps them |
| A score was not counted, and why | put it right, then press "Dismiss" |
| A score had already reached the server | check the score before adding it again, then press "Dismiss" |

For scorers:

- Open the match and sign in while there is still a connection.
  Without one the page cannot be opened, nor usefully loaded again, and it cannot move to the next match.
- Keep the page open until it says "All scores sent".
  Scores are sent only while a scorer's page is open; any scorer's page on the same phone sends them, whichever match it shows.
- Scores are kept in one browser, at one address of the site.
  Clearing the browser's data loses them, and so can private browsing.
- Who scored can be named, changed or cleared before the score is sent.
  If that player has left the team by the time the name arrives, the score still counts and the page says that the name was not saved.

For deployments:

- The page suggests the paper scorecard after `COMPOPS_SCORER_PAPER_MINUTES` without a connection.
- A press is tried again after a second, then at longer intervals up to 30 seconds, and at once when the browser says that it is online or the page is shown again.
  Only a 200 that names a press removes it from the phone.
- Until they are sent, a phone's scores are not on the boards, the overlay or the public match page, and the server cannot tell that they exist.
  Check the score with the scorer before entering a result.
- Deploy away from match days, and load any open scorer's page again afterwards.
  An open page goes on with the script it has, and sends its presses to the buttons' own addresses, as does a browser with no script.
- A release before this one has no address for these presses.
  After a rollback, a phone holds the ones it has and says so, and sends them once the address is there again; it never sends them by the buttons' own addresses, which could count them twice.
- A site that replaces `compops/scorer.html` has to take its forms' `data-press` attributes, the `data-` attributes of `#scorer`, `.sc-row` and `.sc-who`, and `#sc-waiting` from this one.
  To name a score before it is sent, it also has to draw the question (`.sc-who` and `.sc-pick`) for a team that has no score yet, with its `data-pick` and `data-show` attributes.
  Without `data-presses-url` the buttons work as they did before.

What is stored is in `localStorage`, one key for each press, with the keys of the match, the user and the player and a label of the ground and time, and nobody's name.

The clock on the page goes on without a connection.
If the device sleeps meanwhile, the page allows for it by the time of day; setting the device's clock by hand while offline can put the time of a press out.

### Presses sent by a script

The scorer's page sends its presses to `compops:scorer-presses` (`<competition>/<season>/match/<match>/presses/`).
Its buttons also have addresses of their own, used when the script is not there; those presses have no id, and are counted as they arrive.

Each press has an id that the browser makes, a UUID, and is kept as one row of `ScorerPress` (`competition_scorerpress`).

| Column | What it holds |
| --- | --- |
| `id` | the press's id, unique across every match |
| `match`, `user` | the match it is for and who sent it |
| `device` | a random id that the browser keeps: up to 64 letters, digits, `-` and `_` |
| `kind` | `score`, `undo` (a score taken off), `start` (the clock) or `player` (who scored) |
| `made_at`, `received_at` | when the button was pressed, as the phone told it but never in the future, and when the press reached the server |
| `outcome` | `recorded`, `unchanged` (what it asks for was so already) or `refused` |
| `refusal` | why it was refused |
| `event` | the event it made, if any; for `player`, the score that was named |

No link of the table has a database constraint, so that a process on the release before it can still delete a match, an event or a user.
Such a delete leaves the row behind, with a link to nothing.

A `GET` answers with what the page needs before it sends anything:

```json
{"user": 7, "token": "<form token>", "score": {"home": 3, "away": 2, "event": 41}}
```

`event` is the match's last event, or `null`.
A `POST` sends a batch as JSON, with the form token in the `X-CSRFToken` header:

```json
{
  "device": "k3J9x",
  "last_event": 41,
  "confirmed": false,
  "presses": [
    {"id": "<uuid 1>", "kind": "start", "at": 1791450000000},
    {"id": "<uuid 2>", "kind": "score", "at": 1791450060000, "side": "home"},
    {"id": "<uuid 3>", "kind": "player", "at": 1791450065000, "press": "<uuid 2>", "player": "<person>"},
    {"id": "<uuid 4>", "kind": "undo", "at": 1791450070000, "press": "<uuid 2>"}
  ]
}
```

Presses are listed oldest first, and `at` is in milliseconds since 1970, by the server's clock.
`undo` and `player` name their score by `press`, the press that made it, or by `event`, its event.
A `player` of `null` says that nobody is named.
An `undo` with only a `side` takes one off a score that was kept before the event log; it is refused if the score has an event to name.

The answer says what became of each press:

```json
{
  "recorded": ["<uuid 1>", "<uuid 2>"],
  "refused": [{"id": "<uuid 3>", "code": "not-a-player", "reason": "This person does not play for that team."}],
  "changed": false,
  "score": {"home": 4, "away": 2, "event": 43}
}
```

- `recorded` lists the presses the page can forget, those that changed nothing among them.
  A press that is in neither list has not been recorded.
- An id seen before gets the same answer and changes nothing.
  An id used for another match, or by another user, is refused.
- A batch is one transaction under the match's lock, and the boards are told once.
  A refused press does not stop the others.
- An event has the time its press was made, never in the future nor before the match's day, and its period and seconds left are worked out from that time.
- A clock started late runs from when the button was pressed.
  A running clock keeps its start.
- A match that has moved to another ground, or has a result, still takes presses.
  Its result does not change.

If the oldest new press is more than 30 seconds old and another device or the admin has recorded a score, a correction or a dismissal since `last_event`, nothing new is recorded and `changed` is `true`.
The page can show its scorer the current score, and send the batch again with `confirmed` set to `true`.

| Status | Meaning |
| --- | --- |
| 200 | the batch was read; the answer says what became of each press |
| 400 | the body is not a batch |
| 401 | signed out; never a redirect to the sign-in page |
| 403 with a JSON body | the user may not keep the season's score; `reason` says so |
| 403 with any other body | the form token was refused; get a fresh one |
| 404 | no such match in the season |

### Who scored

After "+" the scorer's page asks who scored, from the scoring team's linked people who are players.
The question never holds up a press, and the scorer can skip it or keep pressing.
The page carries each team's players from the start, so it asks at once, with or without a connection.
The answer is a press of its own, sent after the score's.
Only the last answer for a score is sent, and none if the score is taken off first.
The overlay does not announce a score or a name that took more than 30 seconds to arrive.
While a score is the team's latest, the scorer can change its player or say that nobody is named.
An older score is put right in the admin.

A team with no players linked is never asked about.
A button under the teams turns the question off, and on again, for that scorer and that match.
The browser keeps the choice in `localStorage` (see `compops/scorer.js`); the server keeps nothing.

### The result and the scorers

Tournament Ops offers a match's live score when its result is entered, and saves it only when the operator saves it:

- Where a match has no result and has a progress score, its row of the results panel starts from the progress scores, marked "From the scoreboard".
- Where a match has no player statistics, the scorers modal starts each player's points from the live scores that name the player, marked the same way.

Only Tournament Ops offers it, because there one Save is one match: each row of the results panel posts only its own match (`compops:match-result`), and the scorers modal is for one match.
The admin's results page saves every row of a day with one Save, so an offer there would be saved with another match's result, even of a match still in play.
The admin offers nothing: its results page and its statistics page start empty, as before.
`MatchResultForm` offers the live score only when asked (`prefill_live_score=True`), and `MatchStatisticFormset` only when given `live_points`.

A match with a result, or with statistics, is never changed by the live score.

A line under the match tells staff when that score may be wrong, because the server cannot know of presses that still wait on a scorer's phone:

- A row with no result gives the live score and when it was last updated, in the season's time, and asks staff to check it with the scorer before they save.
  The time is when the last press for the match arrived.
  For presses with no id it is the time of the latest event, and a score kept before the event log has no time.
- A row with a result says that late scores arrived, and what the scoreboard now says.
  It does so when a score, or a score taken off, arrived more than 30 seconds after it was made and the live score is not the result.
  The line goes when the two agree, so it stays if staff decide that the result is right.
  A forfeit and a washout have no such line.

A scorer's page tells the day page about each batch of presses once, and only that line is sent, so a score being typed in the row is kept.
The line can therefore be newer than an offer already in the row's inputs; it always names the score as it is now.

### The public match page

While a match is in progress, the public match page (`match.html`) shows its live score, marked as live and not as the result, and the chronology of its live events: the time on the clock and the period, named as the scoreboard names it ("1st Half"), the team and, where it is known, the player.
It is drawn by `match_live.html` in the page's `live` block, so a project that overrides `match.html` can place it.

Where Tournament Ops is mounted, the page loads Datastar and opens the match's event stream (`compops:match-live`).
The stream sends the live block again whenever a scorer's press names the match, the timekeeper starts the clocks of its venue, or the match's result is saved (the block then says "Full time").
More readers add no polling: each holds the one stream.
Anyone may open the stream, but only for a public match (`MatchQuerySet.public()`): its competition and season are enabled, its division is not a draft, it is not a bye and both its teams are known.
The stream of any other match answers 404, and the page shows no live block for it.
The check is made again on each send: a match whose division goes back to draft while the stream is open is sent the block empty.
The stream stays open, because Datastar would only reconnect and get the 404.
A site that shows only some competitions (the `competition` argument of `CompetitionSite`) is not known to the stream, so the stream checks only what holds for every site.
It sends nothing the page does not show: never who kept the score.

Tournament Ops needs ASGI and is optional.
Where it is not mounted, the page shows the live score as it was rendered, with no stream.

### The admin

A match's page in the admin lists its events, in both shells.
An event can be added, with the players of the two teams to choose from, and a score is counted in the progress score as it is added.
"Correct" records a correction that reverses the event, and takes a score off the progress score.
An event's player can be changed in the admin, from its team's players.
No one can delete an event, not even a superuser: the log is the record.

### The clock

Nothing is stored or pushed for the clock while it runs.
It counts from one moment, through the periods and breaks of the match's division:

- A division gives `periods` (2 unless changed), `period_minutes` and `break_minutes`.
- A division may also give `half_time_minutes`, for a sport whose half time is longer than its other breaks.
  It is the length of the break in the middle of a match with an even number of periods.
  Netball plays quarters with 4 minutes between them and 12 at half time, so its break length is 4 and its half time length is 12.
  Left empty, half time is as long as any other break; a match with an odd number of periods has no half time.
- A stage, or one match, may give any of the four for itself.
  Each number is the match's own if it has one, else its stage's, else its division's.
  Rugby sevens plays halves of 7 minutes and its final halves of 10, so the finals stage (or the final alone) sets a period length of 10 and takes the rest from the division.
- A match that gets no period length from any of them has a board with the score and no clock.

The board names each period from how many the match has:

| Periods | Each is called | The breaks |
| --- | --- | --- |
| 1 | nothing: no name is shown, and no dots | none |
| 2 | 1st Half, 2nd Half | Half time |
| 4 | 1st Quarter to 4th Quarter | Quarter time, Half time, Three-quarter time |
| any other | 1st Period, 2nd Period and so on | Break, but Half time in the middle of an even number |

"Period name" on a division, a stage or a match gives another word for a sport that has one: with "Chukka" the periods are 1st Chukka, 2nd Chukka and so on, and each break is a Break.
A sport with a period name still has a Half time once "Half time length" gives it a length of its own.
Like the timing, the name is the match's own if it has one, else its stage's, else its division's.
- A venue has "Start scoreboard clocks on time" (`scoreboard_auto_start`), which is on unless changed.
  With it on, the clock runs from the match's scheduled time.
  With it off, the clock waits until it is started: by the venue's timekeeper for every field together, or by a ground's scorer for that ground alone.

The server works out where the clock is each time it renders the board, and the page's script counts on from the same numbers.
The server sends its own time too, with each board and every 10 seconds (`COMPOPS_SCOREBOARD_SYNC`) down the board's event stream, so a screen whose clock is wrong, or drifts, still counts the official time.
The script goes by the times it was sent in the last two minutes, and takes a correction up gradually, so the clock does not stall or skip when one arrives; a clock that is more than two seconds out is put right at once.
The script draws the clock only when what it shows is due to change, and again before the next frame whenever a live update changes the page, so the board never shows the time the server drew it with.

### The timekeeper

One hooter starts every field of a venue, so a venue's clocks are started together.
The timekeeper's page of a venue (`compops:timekeeper`) is linked from the season's list of scoreboards, for someone who may keep its scoreboards.
It shows the round being played (the latest kick-off of the day at the venue) and the next to come, each with the matches on its fields.
A round whose clocks wait has one button, "Start 6 clocks", and one press gives every match of the round the same start.
A clock that a ground's scorer has already started keeps its own start, and a second press changes nothing.
Every board, overlay and scorer's page of the venue is sent its board again at once.

At a venue whose clocks start on time there is nothing to press, and the page says so.

A break starts the moment a period ends.
Before a match and between periods, the clock counts down to the next start in another colour.
In the last minute of a period the clock shows seconds to a tenth (`59.9` down to `0.0`).
The dots under it are the periods and the breaks between them.
A horn sounds when a period starts or ends; a browser plays no sound until the page has been touched, so the board has a button to turn the horn on.

### Which match the board shows

The board shows the match being played on its ground.
Before the first match of the day, and from two minutes after a match's clock ends, it shows the next match with a countdown to its start.
A match with no clock, or whose clock was never started, keeps the board until the next match's scheduled time.
The page asks for the board again every 20 seconds, so it moves on by itself.

### Branding

Override the small templates the board includes, in `tournamentcontrol/competition/compops/scoreboard/`:

| Template | Where | Given |
| --- | --- | --- |
| `_brand.html` | above the score | `season`, `ground` |
| `_logo.html` | each team's circle | `team` (`None` until it is decided), `code` |
| `_sponsors.html` | below the clock | `season`, `ground` |
| `_style.html` | in the page's head | nothing; set the `--sb-` variables of `scoreboard.css` in a `<style>` |

Leave `scoreboard.html` as it is.
The live updates find the score, the clock and the dots by the ids in its `board` partial, and the script counts the clock from the data attributes of `#sb-clock`.

No model has a logo yet, so `_logo.html` shows a few letters for the team, its `code`.
The code is the first of these that is set:

1. the team's own abbreviation
2. its club's abbreviation
3. the first three letters or digits of its name, in upper case, which is "TBA" for a side not yet decided

The code is a label for the board, not a key for a flag or a club.
A template that shows something for the club, such as a flag, reads `team.club.abbreviation` itself.

To put an animated background behind every board, set `COMPOPS_SCOREBOARD_BACKGROUND` to a background theme, such as `"green-gold"` (see [Backgrounds](backgrounds.md) for the themes and how to add one).
The board puts the theme's colour, then its image, on the page's `<body>`, outside the `board` partial, so a live update never starts the animation again.
The overlay never shows it.
The project's URLconf must include `touchtechnology.common.urls`, which serves the image; without it, or with a theme that can't be drawn, the board logs a warning and shows no background.

A project can also replace the whole page for every board of the site: put its own `tournamentcontrol/competition/compops/scoreboard.html` ahead of this one on the template path.
That template must keep the `board` partial, and inside it the ids and the data attributes of `#sb-clock`.

### The overlay

The overlay is a page of its own, `overlay.html`, drawn as a 1920x1080 frame.
Every size in `overlay.css` is in `--u`, one pixel of that frame, so a browser source of any 16:9 size (such as 1280x720) shows the same frame, scaled.
Along the bottom is the score bar: each team's logo and name, the two scores and the clock between them.
Above the bar is the event, and below it the division and the period.
A match with no clock shows its kick-off time where the clock would be.
The four corners are left for logos at the top and watermarks at the bottom.

Brand it as the board is branded: override the small templates it includes, in `tournamentcontrol/competition/compops/overlay/`.

| Template | Where | Given |
| --- | --- | --- |
| `_logo_left.html` | the top left corner | the board's context; empty unless overridden |
| `_logo_right.html` | the top right corner | the board's context; empty unless overridden |
| `_watermark_left.html` | the bottom left corner | the board's context; empty unless overridden |
| `_watermark_right.html` | the bottom right corner | the board's context; empty unless overridden |
| `_title.html` | above the score bar | the board's context; the competition and the season unless overridden |
| `_style.html` | in the page's head | nothing; set the `--ov-` variables of `overlay.css` in a `<style>` |

Each team's logo is `scoreboard/_logo.html`, the same template as the board's.
Until a model holds team logos it shows the team's letters; an override that draws an `<img>` or an `<svg>` has it fitted whole inside the cap at the end of the bar, whatever its shape, and nothing of it reaches past the cap.
A corner holds an `<img>` or an `<svg>` of any shape: it is fitted inside the corner, against the frame's edge.
`--ov-home-bg` and `--ov-away-bg` colour the two ends of the bar, and `--ov-accent` the line under the event and the name of the period.

#### Who scored

When a scorer names who scored, the overlay sweeps the scorer across the whole bar, in the scoring team's colour (`--ov-home-bg` or `--ov-away-bg`): how far into the match it was scored, the player's shirt number and name, and the team.
After `COMPOPS_OVERLAY_SCORED_SECONDS` (8 unless changed) it sweeps off again, and the bar beneath shows the new score.
How far into the match is counted from where the clock was: a score with 4:31 left of the first of two 20-minute halves was scored at 15:29.

A score whose scorer is never named is not shown, and neither is the scorer of a score that a correction took off.
A score is also passed over if it, or the name last given to it, reached the server more than 30 seconds after the button was pressed (see [Presses sent by a script](#presses-sent-by-a-script)).
A page that opens shows nothing it has already missed: only a scorer named while it is open is swept across the bar.

The board carries the latest score that names its scorer in `#sb-scored`, which is hidden.
`scoreboard.js` copies it into `#sb-flash` when a newer one arrives, and adds the class `on` to it for as long as the setting says, then `out` while it goes.
`#sb-flash` has `data-ignore-morph`, so the live updates that arrive while it shows leave it alone.
Later, the team colours will come from the database; for now they come from the template.

The overlay asks for its own copy of the board (its `board` signal is `overlay`), so the live updates replace the `overlay` partial of `overlay.html`.
Leave that template as it is, or keep the partial, its ids and the data attributes of `#sb-clock` in a template that replaces it.

### Write a whole page in the admin

A competition, a season, a division and a stage each have a "Scoreboard template" field and an "Overlay template" field in the admin.
Each holds a whole page, as a Django template: the scoreboard template draws the boards of that scope, and the overlay template draws their overlays, in place of the usual ones.
The template nearest the match is used: its stage's, else its division's, else the season's, else the competition's, else the project's template.
A ground with no match today takes the season's, else the competition's.
A scope's scoreboard template never draws its overlays, and its overlay template never draws its boards.

`docs/examples/scoreboard-split.html` is a scoreboard template to start from: the scores on the left, the clock on the right, the event's badge above the clock, and a picture behind them.
`docs/examples/overlay-broadcast.html` is an overlay template to start from: the 1920x1080 frame of the usual overlay, with placeholder logos in the four corners and the round and the field at the top.

The look is the designer's.
The live updates need four things of the template, and it is the designer's work to keep them:

| In the template | What it is for |
| --- | --- |
| `{{ scripts }}` in the head | Datastar and the clock's script |
| `{{ attrs }}` on the `<body>` | opens the event stream |
| `{% board %}` and `{% endboard %}` | around a part that changes during a match; the updates replace what is between them |
| `{{ clock_attrs }}` on the clock's element, with `#sb-time` inside it | what the script counts the clock from, and where it writes the time |

A template may have more than one board, such as an overlay's score bar at the bottom of the frame and the round at the top.
Give each a name of its own in quotes, `{% board "where" %}`; the name is the `id` of the element the tag draws, and a board with no name is `board`.
The updates send every board and replace each by its name, so what is outside the boards, such as a logo, is drawn once and never sent again.

A template sweeps who scored across its own bar as the usual overlay does: put `#sb-scored`, hidden and inside a board, with what to show and `data-event`, `data-side` and `data-seconds` from `scored`, and `#sb-flash`, with `data-ignore-morph`, where to show it (see `docs/examples/overlay-broadcast.html`).

`#sb-label` (the phase's name, such as "1st Half"; empty for a match of one period), `#sb-dots` (one `li` for each period and break; `dots` is empty for a match of one period) and `#sb-sound` (the button that turns the horn on) are used if they are there.
The script sets the class of the clock's element to the phase (`before`, `period`, `break`, `over` or `ready`), for the template's styles to colour.
`{{ styles }}` is the usual style sheet, for a template that wants to start from the usual look.

The form tries a template before it saves it, and refuses one that does not compile, has no `{% board %}`, or gives two boards the same name.

A template written in the admin is given less than a template of the project's, because whoever may edit a stage may write one:

- It has Django's own tags and filters and `{% board %}`.
  It cannot `{% load %}` a tag library, or include or extend another template.
- It is given plain values, never a model: `competition`, `season`, `venue` and `ground` (each a `title`, most a `slug`), `match` (`pk`, `time`, `label`, `round`, `division`, `stage`), `home` and `away` (`name`, `code`, `score`), `clock` (`periods`, `period_minutes`, `break_minutes`, `half_time_minutes`), `moment` (`kind`, `label`, `display`, `period`), `dots`, `scored` (`pk`, `side`, `number`, `name`, `time`, `seconds`; `None` until a scorer is named), `background` (`url` and `colour` of the project's background; `None` unless `COMPOPS_SCOREBOARD_BACKGROUND` is set) and `variant` (`display` or `overlay`).
  A model would let a template read anything it leads to, such as a season's YouTube secrets.

Images are the designer's to host: a template names them by address, or draws them itself as the example does.

A page that is open takes up a new template by itself.
Each board says which template drew it; when an update brings a board drawn by another, or by an edited one, the page loads itself again.

### Not yet

The clock cannot be paused or put right, and there is no extra time.
The scorer's page records no dismissals or substitutions.

## Template partials on Django 5.2

Skip this section on Django 6.0 and later.

On Django 5.2 the partials come from [django-template-partials](https://pypi.org/project/django-template-partials/) 25.3 or later.
Install it yourself.
A dependency cannot be limited to one Django version, so the `async` extra leaves it out.

Three settings go together, and each fails in its own way when it is missing:

| Setting | When it is missing |
| --- | --- |
| `"template_partials"` in `INSTALLED_APPS` | `CompOpsSite()` raises `ImproperlyConfigured` when the URLconf loads |
| `"template_partials.templatetags.partials"` in the `builtins` of the template `OPTIONS` | the pages fail with `TemplateSyntaxError`: `Invalid block tag ... 'partialdef'` |
| the template loaders wrapped in `template_partials.loader.Loader` | the live updates fail with `TemplateDoesNotExist`, as they render a partial by name |

### A project that sets no loaders

This is the usual case, with `APP_DIRS` or without it.
Add the app and the builtins:

```python
INSTALLED_APPS = [
    # ...
    "template_partials",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "builtins": ["template_partials.templatetags.partials"],
            "context_processors": [
                # ...
            ],
        },
    },
]
```

Nothing else is needed.
When Django starts, the app removes `APP_DIRS` and puts the filesystem and app directories loaders, inside a cached loader, inside its own loader.
It finds the engine by its name, which for `DjangoTemplates` is `django`. An entry with a different `NAME` is left alone: wrap its loaders as in the next section.

### A project with its own loaders

The app replaces `loaders` that are not wrapped yet.
It does this without a message, and it uses its own list, so a loader of yours is gone and its templates are not found.
Wrap your loaders yourself, before you add the app:

```python
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "OPTIONS": {
            "builtins": ["template_partials.templatetags.partials"],
            "context_processors": [
                # ...
            ],
            "loaders": [
                (
                    "template_partials.loader.Loader",
                    [
                        (
                            "django.template.loaders.cached.Loader",
                            [
                                "myproject.loaders.TenantLoader",
                                "django.template.loaders.filesystem.Loader",
                                "django.template.loaders.app_directories.Loader",
                            ],
                        ),
                    ],
                ),
            ],
        },
    },
]
```

The app sees that the first loader is its own and leaves the list as it is.
These rules are easy to break:

- The `template_partials.loader.Loader` entry must be the first loader, and it must be a tuple (or list) of the loader and the loaders it wraps.
  A cached loader around it, or a plain string, does not work.
- Put all your loaders inside it, including the cached loader if you use one.
  A loader outside it never sees the `#name` of a partial.
- Remove `APP_DIRS`. Django does not accept `APP_DIRS` and `loaders` together.
  Add `"django.template.loaders.app_directories.Loader"` to the list instead.

### Checks

When the URLconf mounts `CompOpsSite`, `manage.py check` reports a missing setting with the lines to add: `tournamentcontrol.competition.E002` for the builtins and `E003` for the loaders.
The app needs no check, as `CompOpsSite()` refuses to mount without it.
The check reports nothing on Django 6.0 and later, and nothing when the site is not mounted.

It finds the site by its app name, `compops`. A site that you mount under another `app_name`, or from a content node (a database row), is not seen.
To turn a check off, put its id in `SILENCED_SYSTEM_CHECKS`.

## Who can do what

| Page or action | Needs |
| --- | --- |
| Ops dashboard pages | login and `is_staff` |
| The home page | login, and `is_staff` or a booth permission on some season |
| Enter or edit a result | `is_staff` and `competition.change_match` on the match (guardian object or global) |
| Enter scorers | `is_staff`, `competition.add_simplescorematchstatistic` and `change_simplescorematchstatistic` |
| Start, test or stop a broadcast; whole-slot actions | `is_staff` and `competition.stream_season` on the season |
| Watch the booth: the lamp, the strip, the runsheet and the panes | login and `competition.commentate_season` (or `competition.stream_season`) on the season; staff status is not needed |
| See a ground's scoreboard or its overlay | nothing; anyone with the address may |
| Keep a scoreboard: change the score, start the clock, start a venue's clocks together | login and `competition.score_season` on the season; staff status is not needed |
| Send a match's presses in a batch (`compops:scorer-presses`) | login and `competition.score_season` on the season; staff status is not needed |
| Say who scored the team's latest score, from the scorer's page | login and `competition.score_season` on the season; staff status is not needed |
| See a match's live score and events on the public match page, and its stream | nothing; anyone may, for a public match only |
| Add an event to a match, or correct one, in the admin | `is_staff` and `competition.add_matchevent` |
| Change an event's player in the admin | `is_staff` and `competition.change_matchevent` |
| Go on air, end the broadcast or arm the next one from the booth | login and `competition.stream_season` on the season; staff status is not needed |

Every dashboard action is part of the dashboard, so it needs `is_staff` as well as its own permission.
Only the booth works without staff status.

Both booth permissions are season permissions, held for one season (a guardian object permission) or for every season (a global permission).
A permission on a season covers every streamed ground and every match of that season.

`competition.commentate_season` is for people who follow the broadcast but do not run it, such as a communications team.
They see the on-air lamp, kept live, and the team sheets, results, ladder and leaders, with no button that acts on the broadcast.
The home page (`compops:index`) is their front door: for someone who is not staff it lists only the seasons whose booths they may open, each leading to its list of booths (`compops:booth-index`).
It refuses someone with no such season, and the rest of the site refuses anyone who is not staff.
Grant it to a group, and add people to the group:

```python
from django.contrib.auth.models import Group
from guardian.shortcuts import assign_perm

comms = Group.objects.get(name="Comms team")
assign_perm("competition.commentate_season", comms, season)
```

Grant a scorer `competition.score_season` in the same way; it lets them keep the scoreboard of every ground of the season, and nothing else.
The home page is a scorer's front door too: it lists the seasons whose scoreboards they may keep, each leading to its list of scoreboards (`compops:scoreboard-index`), where every ground has a link to its scorer's page.
Someone who may both open a season's booths and keep its scoreboards gets the booths from the season's row, and a Scoreboards button beside it.

Grant the commentator pair who run the broadcast `stream_season` in the same way:

```python
assign_perm("competition.stream_season", user, season)
```

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `COMPOPS_EVENTS_BACKEND` | `"tournamentcontrol.competition.compops.events.memory.MemoryBackend"` | dotted path to the event bus class; the memory backend works for one server process only, so use `"tournamentcontrol.competition.compops.events.redis.RedisBackend"` with more than one worker or with the Celery refresh task |
| `COMPOPS_EVENTS_OPTIONS` | `{}` | keyword arguments for the backend class; the Redis backend needs `{"url": "redis://localhost:6379/0"}` |
| `COMPOPS_EVENTS_KEEPALIVE` | `20` | seconds between SSE keep-alive comments |
| `COMPOPS_SCOREBOARD_SYNC` | `10` | seconds between the times a scoreboard is told the server's time |
| `COMPOPS_OVERLAY_SCORED_SECONDS` | `8` | seconds an overlay shows who scored across its bar |
| `COMPOPS_SCORER_PAPER_MINUTES` | `5` | minutes without a connection before a scorer's page suggests keeping the paper scorecard as well; `None` for never |
| `COMPOPS_SCOREBOARD_BACKGROUND` | `None` | a background theme to put behind every board (see Branding); `None` for none |
| `COMPOPS_ACTIVITY_LENGTH` | `50` | events kept for the activity feed |

## Serving

The two `events/` endpoints are async streaming views and need an ASGI server. granian 2.8.3 or later:

```
granian --interface asgi --workers 2 --http auto myproject.asgi:application
```

`manage.py runserver` is WSGI and cannot serve the streams; for local work use `granian --reload --interface asgi` or `uvicorn --reload`.

Behind nginx, disable buffering for the stream locations (the responses also send `X-Accel-Buffering: no`) and set `proxy_read_timeout` above the keep-alive interval.
Serve HTTP/2 to browsers so one person can keep the ops page and two booths open.
Do not put `GZipMiddleware` in front of the streams.

The `events/` endpoints log and keep streaming when a single push fails to render.
They also validate their database connection around each push.

## Tenants

On a [django-tenant-schemas](https://pypi.org/project/django-tenant-schemas/) site, one event bus serves all the tenants.
Each tenant has its own tables, so two tenants can have a season with the same id.
The bus keeps the events of each tenant apart: it names the channel of a season from the schema that the database connection points at.
For season 3, the Redis backend uses these names:

| Site | Channel | Recent events |
| --- | --- | --- |
| The tenant with the schema `alpha` | `compops:alpha:season:3` | `compops:alpha:season:3:recent` |
| A single-tenant site | `compops:season:3` | `compops:season:3:recent` |

An event goes to the tenant whose schema the connection points at when the event is published.
A request to the site of a tenant points the connection at the schema of that tenant.
Outside a request, use `tenant_context`, or a Celery task that runs in the schema of the tenant.
An event that is published in the public schema goes to the public schema only, and no tenant's page shows it.

## Broadcast status

`Match.live_stream_status` and `LiveStreamEvent.live_stream_status` record YouTube's lifecycle status after every transition made from the site.
Both columns are 20 characters wide and store YouTube's `lifeCycleStatus` values, including the transient `liveStarting` and `testStarting`. The site writes the status without model signals, so a stream transition does not recalculate ladders.

Changes made in YouTube Studio are picked up by the Celery task `tournamentcontrol.competition.tasks.refresh_all_live_stream_status`; schedule it every minute:

```python
CELERY_BEAT_SCHEDULE = {
    "refresh-live-stream-status": {
        "task": "tournamentcontrol.competition.tasks.refresh_all_live_stream_status",
        "schedule": 60.0,
    },
}
```

The task checks each season with `live_stream=True` that has matches dated from yesterday to tomorrow (by the UTC date).
For each such season, it checks the match broadcasts and season events dated today in the season's time zone.

The task isolates each season, so one season's expired credentials do not stop the others.
For a season whose authorisation has expired, it logs one error line on each run.
It skips a season that nobody has authorised.

The task runs in a Celery worker, which is a different process from the web server.
The memory backend (`MemoryBackend`) cannot send events from one process to another, so the pages do not see the changes that the task finds.
Use the Redis backend (`RedisBackend`) when you schedule the task.

The task checks the seasons of the schema that it runs in.
Celery beat sends its tasks from the public schema, where the task finds the seasons of no tenant.
In a multi-tenant project, schedule a task that sends `refresh_all_live_stream_status` once for each tenant, in the schema of that tenant.
With the `CeleryApp` of [tenant-schemas-celery](https://pypi.org/project/tenant-schemas-celery/), a task that you send in `tenant_context` runs in the schema of that tenant:

```python
from celery import shared_task
from tenant_schemas.utils import (
    get_public_schema_name,
    get_tenant_model,
    tenant_context,
)

from tournamentcontrol.competition.tasks import refresh_all_live_stream_status


@shared_task
def refresh_every_tenants_live_stream_status():
    tenants = get_tenant_model().objects.exclude(schema_name=get_public_schema_name())
    for tenant in tenants:
        with tenant_context(tenant):
            refresh_all_live_stream_status.delay()
```

Put this task in `CELERY_BEAT_SCHEDULE` in place of `refresh_all_live_stream_status`.

### When YouTube must be authorised again

The YouTube authorisation of a season can expire, or somebody can revoke it.
Then nobody can start, test or end a broadcast from the site, and the page shows one of these messages after the name of the match or event:

| Message | What it means | Who can act |
| --- | --- | --- |
| "The YouTube authorisation for this season has expired or been revoked." | The authorisation worked before and no longer does. | An administrator, with the YouTube button on the admin's seasons list. |
| "YouTube access has not been authorised for this season." | Nobody has authorised the season. | The same. |
| "YouTube could not be reached. Try again." | A temporary fault. The authorisation may be good. | The person who saw the message, by trying again. |

A broadcast that is on air stays on air until somebody ends it.
Someone with access to the channel can end it in YouTube Studio before the season is authorised again, and the message says so when the action was to end a broadcast.
The site learns of a change made in YouTube Studio only when the status refresh above is scheduled, and only once the season is authorised again.

Each refused action writes one warning to the log.
It names the season and, on a multi-tenant site, the schema:

```text
compops stream transition of Field 1 · Australia v New Zealand failed for Harbour League 2026 (season 12, schema harbour): The YouTube authorisation for this season has expired or been revoked. An administrator must authorise it again from the YouTube button on the admin's seasons list.
```

The Celery tasks that call YouTube write the same warning, then fail with `RefreshError`.
They do not try again, because that cannot help.
The tasks that send a thumbnail write the warning and stop, without an error, when nobody has authorised the season.

## Tests

Unit tests are plain django-test-plus `TestCase` classes; the SSE views are tested with `async def` methods and `self.async_client`. The e2e tests run under a uvicorn server started in the test process (`asgi_live_server` in `tests/e2e/conftest.py`) because the WSGI `live_server` cannot serve an endless stream.
The fixture bounds uvicorn's shutdown with a one second graceful timeout.
The e2e tox environment runs Redis in docker and uses the Redis backend. `tox -e e2e` declares its containers with one `docker = db` entry and one `docker = redis` entry, one per line.
