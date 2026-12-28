# What the public site shows

Three switches decide what the public site (`CompetitionSite`) shows: a competition's `enabled`, a season's `enabled` and a division's `draft`.

## What each switch hides

| Page or stream | Competition disabled | Season disabled | Division in draft |
| --- | --- | --- | --- |
| Season pages: season, fixtures, videos, thumbnail, club, venue, ground | 404 | 404 | the page is shown, and its lists leave the division out |
| Division, stage, pool, team and team timeline pages | 404 | 404 | 404 |
| Match, match video and match thumbnail | 404 | 404 | 404 |
| `.ics` feeds of a season and a club | 404 | 404 | the division's matches are left out |
| `.ics` feeds of a division and a team | 404 | 404 | 404 |
| The match page's live block and `compops:match-live` | 404 | no live block, 404 | no live block, 404 |
| Tournament Ops scoreboards | shown | shown | shown |

A hidden page answers 404 through the site's usual not-found page, whoever has its address.
`competition_by_slug` applies the switches as it looks up the page's objects, so a view or a template that overrides one needs no check of its own.
For the public, the switches go into the query the decorator already makes, so they cost no extra query.

`Season.objects` and `Division.objects` still return everything: the admin, Tournament Ops and a project's own code read through them.

## Who may preview

A user who may preview sees a disabled season's pages, or a draft division's, as the public sees them once they are published:

- a superuser
- a signed-in staff user who may change seasons (`competition.change_season`), for a disabled season
- a signed-in staff user who may change divisions (`competition.change_division`), for a draft division

The permission may be the model permission or an object permission on that season or division.
Nobody may preview a disabled competition: it is the site's own setting.
The match page's live block and `compops:match-live` stay for public matches only, even for a user who may preview.

`can_preview(user, obj_or_model)` in `tournamentcontrol.competition.query` holds the rule.
`Season.objects.visible_to(user)` and `Division.objects.visible_to(user)` return what the public may see, and what the user may preview as well.

## Navigation lists

The lists of seasons and divisions that a page offers to navigate by hold what the public may see, and are the same for everybody, editors included.
A site may cache whole pages, so a list built for an editor could reach the public.

- `competition.seasons.all` on the index and competition pages, and on each of `application.competitions`, holds the enabled seasons
- `seasons`, on a season's pages and below, holds the enabled seasons of the competition, and marks the one being viewed as `current`
- `divisions`, on a division's pages and below, holds the season's divisions that are not in draft, and marks the one being viewed as `current`

A previewed season or division is not in these lists, so nothing in them is then `current`.
On a season's pages and below, `competition.seasons.all` is not filtered: use `seasons` or `competition.seasons.public` there.

## Caching

A response that shows a previewer something hidden is sent with `Cache-Control: private` and `Vary: Cookie`, so that no shared cache, nor Django's cache middleware, nor `cache_page` keeps it for the public.
A feed is also private for a user who may change every season or every division, and a feed rendered for any staff user is never kept in the archived-feed cache.
A public page keeps its usual headers.

## REST API and MCP tools

REST API v1 (its competition, season, division and stage endpoints, and the seasons and divisions they nest) and the public MCP tools apply the same switches and the same preview.
A hidden object answers 404 in the API, and is not found by the tools.
Every API response to a superuser or staff user is sent with `Cache-Control: private` and `Vary: Cookie`.
`season_visible_q(user, path)` and `division_visible_q(user, path)` in `tournamentcontrol.competition.query` express the rule as a filter through any relation.

## Scoreboards stay public

The Tournament Ops scoreboard, overlay, board and their events (`compops:scoreboard`, `compops:scoreboard-overlay`, `compops:scoreboard-board`, `compops:scoreboard-events`) are served for a hidden competition, season or division.
This is on purpose: a scoreboard at a ground is a screen, not a link, and a screen at the ground must not go dark because of a publishing switch.
