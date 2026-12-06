# MCP tools for competition administration

Alongside the public, read-only [MCP tools](mcp.md) at `/mcp/`, `tournamentcontrol.competition` publishes a second [Model Context Protocol](https://modelcontextprotocol.io/) server for *competition administrators*, intended to be mounted at `/admin/mcp/`. It does the work an administrator does in the admin site: building a competition up from scratch, clubs, people and team squads, scheduling, result entry, referee appointments and live streaming.
The read-only tools are available on it too, with administrator visibility (disabled competitions and draft divisions included).

The tools live in `tournamentcontrol/competition/mcp/admin/` and are served by `AdminMCPView` in `tournamentcontrol/competition/mcp/views.py`.

## Authentication

The administration endpoint requires a signed-in **staff** user, the same gate as the admin site.
A client identifies itself the way any other HTTP client of the site does:

- a Django **session cookie**, recognised by the authentication middleware;
- an OAuth 2.0 **bearer token** in the `Authorization` header, handed to the configured authentication backends with `django.contrib.auth.authenticate` so a backend that understands access tokens can turn it into `request.user`.

An anonymous caller is answered with `401 Unauthorized` and a `WWW-Authenticate: Bearer resource_metadata="…"` challenge (RFC 9728).
That header is what lets an MCP client find out, with no configuration beyond the URL, how to obtain a token:

1. it fetches the **protected resource metadata** named in the challenge (`/.well-known/oauth-protected-resource/admin/mcp/`), which names the authorization server;
2. it fetches the **authorization server metadata** (RFC 8414) to find the authorization, token and registration endpoints;
3. it **registers itself** dynamically (RFC 7591) as a public client with its redirect URL;
4. it opens the browser on the **authorization endpoint**; the person signs in to the site (the usual login page) and approves the client;
5. it exchanges the code for an access token and a refresh token with **PKCE** (RFC 7636), and retries the call with the token.

This is the flow in the MCP authorization specification and it is what Claude Code, Claude.ai and ChatGPT connectors, Cursor and the MCP inspector all implement.
Tokens are bound to the resource they were requested for (RFC 8707), so a token obtained for `/admin/mcp/` is not accepted anywhere else on the site.

### The authorization server: django-oauth-toolkit

Rather than ship a bespoke authorization server, the project relies on [django-oauth-toolkit](https://django-oauth-toolkit.readthedocs.io/) (3.4 or later), which implements everything the flow needs: PKCE, dynamic client registration, the RFC 8414 and RFC 9728 discovery documents, resource indicators, refresh token rotation and hashed-at-rest tokens, and gives users a page to review and revoke the clients they have authorised.
It is installed with the `competition` extra.

1. Add the application and its authentication backend:

    ```python
    INSTALLED_APPS = [
        ...
        "oauth2_provider",
        ...
    ]

    AUTHENTICATION_BACKENDS = (
        "django.contrib.auth.backends.ModelBackend",
        "guardian.backends.ObjectPermissionBackend",
        "oauth2_provider.backends.OAuth2Backend",
    )
    ```

2. Configure the provider for public MCP clients:

    ```python
    OAUTH2_PROVIDER = {
        "PKCE_REQUIRED": True,
        "COMPLIANT_BCP_RFC9700_PKCE_METHOD": True,
        # Claude Code redirects to http://localhost:<port>/callback.
        "ALLOWED_REDIRECT_URI_SCHEMES": ["https", "http"],
        "SCOPES": {
            "competition": "Read and administer competitions on your behalf",
        },
        "DEFAULT_SCOPES": ["competition"],
        "ACCESS_TOKEN_EXPIRE_SECONDS": 3600,
        "REFRESH_TOKEN_EXPIRE_SECONDS": 60 * 60 * 24 * 30,
        "ROTATE_REFRESH_TOKEN": True,
        # Public clients authenticate with PKCE alone.
        "OAUTH2_TOKEN_ENDPOINT_AUTH_METHODS_SUPPORTED": [
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
        # MCP clients register themselves before the person has signed in.
        "DCR_ENABLED": True,
        "DCR_REGISTRATION_PERMISSION_CLASSES": (
            "oauth2_provider.dcr.AllowAllDCRPermission",
        ),
        "OAUTH2_PROTECTED_RESOURCE_NAME": "Tournament Control",
    }
    ```

3. Route the endpoints.
   The discovery documents must be served from the site root (`/.well-known/...`); the authorization server itself can live under a prefix:

    ```python
    from oauth2_provider.urls import metadata_urlpatterns

    urlpatterns = [
        path("admin/mcp/", include("tournamentcontrol.competition.mcp.admin.urls")),
        path("admin/", site.urls),
        path("mcp/", include("tournamentcontrol.competition.mcp.urls")),
        path("o/", include("oauth2_provider.urls", namespace="oauth2_provider")),
        path(
            "",
            include(
                (metadata_urlpatterns, "oauth2_provider"), namespace="oauth2_discovery"
            ),
        ),
        ...,
    ]
    ```

4. Run `migrate` to create the provider's tables, and serve the site over HTTPS (the discovery documents and the token endpoint are only trusted over `https`; `http` is accepted for `localhost` during development).

A person can see and revoke the clients they have authorised at `/o/authorized_tokens/`. The `OAUTH2_PROVIDER` setting is documented in full by django-oauth-toolkit; the `MCP_NAME`/`MCP_INSTRUCTIONS` settings of the public server have `TOURNAMENTCONTROL_MCP_ADMIN_NAME` and `TOURNAMENTCONTROL_MCP_ADMIN_INSTRUCTIONS` counterparts for this one (the instructions fall back to the public ones).

### Connecting Claude Code

```bash
claude mcp add --transport http tournamentcontrol-admin https://example.com/admin/mcp/
```

The first call is refused with the challenge above, and Claude Code offers to authenticate (`/mcp` → the server → *Authenticate*): it opens the browser on the site's login page, the person signs in and approves the client, and the token is stored for future sessions and refreshed as it expires.
The same URL works as a custom connector in Claude.ai, where the flow is identical.

## Authorization

Being signed in is not enough: each tool checks the model permission the equivalent admin view checks, accepted either globally or on the specific record through django-guardian, exactly as `generic_edit` and `generic_delete` in `touchtechnology.common.sites` do.

| Tools | Permission |
| --- | --- |
| `create_*` | `competition.add_<model>` |
| `link_competition_clubs`, `unlink_competition_clubs` | `competition.change_competition` (globally or on the competition) |
| `set_team_squad` | `competition.add_teamassociation` for a person new to the team, `competition.change_teamassociation` for one already in it and `competition.delete_teamassociation` for one removed by `replace` (globally or on the record); `competition.add_person` for a new person; for a team without a club, what giving it one by hand takes (see [Teams without a club](#teams-without-a-club)) |
| `remove_team_member` | `competition.delete_teamassociation` (globally or on the record) |
| `update_*`, `reschedule_match`, `swap_match_allocations`, `set_match_referees`, `record_match_result`, `enable_*_live_stream`, `disable_*_live_stream`, `resync_match_live_stream`, `resync_season_stream_event` | `competition.change_<model>` (globally or on the record) |
| `delete_*` | `competition.delete_<model>` (globally or on the record) |
| `list_season_stream_keys`, `list_streamed_grounds` (they reveal stream keys) | `competition.change_season` for the season |
| `list_people` (it reveals contact details) | `competition.change_person`, or `competition.change_club` for the club when `club_id` is given |
| other `list_*` tools and the inherited read tools | a staff user |

A superuser has every permission.
Anyone else needs the permissions granted from the admin site's users and groups pages, or on individual competitions, seasons and teams from their permissions tab.

## Tools

Every tool that changes data returns `saved: true` with the record as saved; a tool that cannot proceed returns an error result whose message explains why (missing permission, record not found, a validation failure from the form, or a rule such as "the stream key is in use").

### Building a competition

| Tool | Does |
| --- | --- |
| `list_competitions()` | Every competition, enabled or not, with its seasons. |
| `get_competition(competition_id)`, `get_division(division_id)`, `get_stage(stage_id)` | One record in full, as its `update_*` tool returns it, including the text of its scoreboard and overlay templates; each needs the change permission that its `update_*` tool needs. |
| `create_competition`, `update_competition(competition_id, …)`, `delete_competition(competition_id)` | Title, short title, enabled, notes, clubs, upstream URL (the organisation's page on MySideline or revolutioniseSPORT; `CompetitionForm`). |
| `create_season(competition_id, title, …)`, `update_season(season_id, …)`, `delete_season(season_id)` | Time zone, start date, mode (season or tournament), hashtag, statistics, complete, live stream flag and privacy, YouTube credentials, upstream URL (the page listing the season's draws on the competition's provider; see [upstream.md](upstream.md)) (`SeasonForm`). |
| `list_venues(season_id)` | Venues and grounds with time zones and coordinates. |
| `create_venue(season_id, title, latitude, longitude, zoom, …)`, `update_venue`, `delete_venue` | `VenueForm`. |
| `create_ground(venue_id, title, …, live_stream)`, `update_ground`, `delete_ground` | `GroundForm`, with the YouTube stream kept in step as the admin's ground view does. |
| `create_division(season_id, title, points_formula, …)`, `update_division`, `delete_division` | `DivisionForm`, including the points formula validation. |
| `create_team(division_id, title or club_id, …)`, `update_team`, `delete_team` | `TeamForm`; `abbreviation` (up to 3 letters, stored upper case) is shown on scoreboards ahead of the club's, and `""` clears it; a team with matches cannot be deleted (see `withdraw_team` under [Withdrawals](#withdrawals)). |
| `create_stage(division_id, title, …)`, `update_stage`, `delete_stage` | `StageForm`. |
| `create_pool(stage_id, title)`, `update_pool(pool_id, team_ids, …)`, `delete_pool` | `StageGroupForm`; membership can only change while the pool has no matches. |
| `create_match(stage_id, home_team_id, away_team_id, date, time, place_id, …)`, `update_match`, `delete_match` | `AgentMatchEditForm` (or `AgentMatchStreamForm` in a live streamed season), then the scheduling rules below for the date, time and place. A side can instead be an eval (`home_team_eval` "P1", "G2P3", "S1G1P2", or "W"/"L" with `home_team_eval_related_id`), validated as described under [Draws](#draws). `create_match(is_bye=true)` creates a bye (one team, no time or place); `update_match(is_bye=true, clear_away_team=true)` converts an unplayed match into a bye, releasing its time, ground and referees, and `update_match(is_bye=false, away_team_id=…)` turns an unprocessed bye back into an unscheduled match. |

`get_team` on this server also lists the team's squad (see [Clubs, people and squads](#clubs-people-and-squads)).

Only the arguments given to an `update_*` tool are changed: the form is bound to the record's current values with the changes laid over them, so the validation and side effects of a form submission from the admin site apply (for example changing a division's points formula recalculates its ladders, and changing a venue's time zone recomputes kick-off instants).

#### Scoreboards

The tools take the scoreboard fields of the admin forms (see [Scoreboards](compops.md#scoreboards)), validated by the same forms:

| Tools | Scoreboard arguments |
| --- | --- |
| `create_division`, `create_divisions`, `update_division` | `periods`, `period_minutes`, `break_minutes`, `half_time_minutes`, `period_name`, `scoreboard_template`, `overlay_template` |
| `create_stage`, `create_stages`, `update_stage` | the same seven |
| `create_match`, `update_match` | `periods`, `period_minutes`, `break_minutes`, `half_time_minutes`, `period_name` |
| `create_competition`, `update_competition`, `create_season`, `update_season` | `scoreboard_template`, `overlay_template` |
| `create_venue`, `update_venue` | `scoreboard_auto_start` |

An overlay template is a whole 1920x1080 frame laid over a ground's live stream; like a scoreboard template, the one nearest the match is used, stage first.
Each template is tried out before it is saved (`scoreboard.check_template`), so one that does not compile or has no `{% board %}` is refused.
On a stage or a match each timing value left empty is its parent's.
To empty one again, `update_stage` and `update_match` take `clear_periods`, `clear_period_minutes`, `clear_break_minutes` and `clear_half_time_minutes`, and `period_name=""`, `scoreboard_template=""` or `overlay_template=""` empties the text.
A division always has a number of periods and a break length, so `update_division` takes only `clear_period_minutes` (a board with no clock) and `clear_half_time_minutes` (half time as long as the other breaks).

The records these tools return carry the same fields.
`get_season` adds them to the season, its divisions, stages and venues, and `get_match` gives a match's own timing and `scoreboard_timing`, the timing its board runs after the match, stage and division are taken in turn.

A template is a whole page, so a response that lists many records gives `has_scoreboard_template` and `has_overlay_template`, whether the record has a template of its own, in place of the text:

| Tool | Template text | `has_scoreboard_template`, `has_overlay_template` |
| --- | --- | --- |
| `list_competitions` | | each competition and season |
| `get_competition` | the competition | each of its seasons |
| `get_season` | the season | each division and stage |
| `get_division` | the division | each of its stages |
| `get_stage` | the stage | |
| `create_competition`, `update_competition` | the competition | each of its seasons |
| `link_competition_clubs`, `unlink_competition_clubs` | the competition | |
| `create_season`, `update_season` | the season | |
| `create_division`, `update_division` | the division | each of its stages |
| `create_stage`, `update_stage` | the stage | |
| `create_divisions`, `create_stages` with `verbose=true` | | each division or stage |

The results of the tools that create or update a record carry the text, so a change can be confirmed.
To read a template back later, use `get_competition`, `get_season`, `get_division` or `get_stage`.

#### Bulk creation

Records of the same kind are best added in one call:

| Tool | Does |
| --- | --- |
| `create_grounds(grounds=[{venue_id, title, …}, …])` | Several grounds, each with the arguments of `create_ground` except `live_stream` (use `enable_ground_live_stream` afterwards, so a refused batch never leaves streams behind on YouTube). |
| `create_divisions(divisions=[{season_id, title, …}, …])` | Several divisions, each with the arguments of `create_division`. |
| `create_teams(teams=[{division_id, title or club_id, …}, …])` | Several teams, each with the arguments of `create_team`; one call can enter a club's team in every division. |
| `create_stages(stages=[{division_id, title, …}, …])` | Several stages, each with the arguments of `create_stage`; one call can add the same stages to every division. |
| `create_pools(pools=[{stage_id, title, …}, …])` | Several pools, each with the arguments of `create_pool`. |
| `create_people(people=[{club_id, first_name, last_name, gender, …}, …])` | Several people, each in the club it names (see [Clubs, people and squads](#clubs-people-and-squads)). |

A bulk tool takes up to 50 items, each with the arguments of the single-record tool including its parent, so one call can fill several parents; an argument the single-record tool does not take is refused.
The records are created in the order given (each ordered after those before it) through the same form as the single-record tool, in one transaction: if any item is refused nothing is saved, and the error names every item that failed and why.
The response lists each record's id, title and slug, or the full record with `verbose=true`.

Titles, short titles, labels and names are stored as plain text and escaped when rendered, so "Hit & Run" is stored as typed (slug `hit-run`).
The server never escapes them; some MCP clients HTML-escape the arguments they relay, so entities in these fields ("Hit &amp; Run") are decoded before saving.

### Clubs, people and squads

A person belongs to a club (`Person.club`), a team's squad is drawn from the people of its club, and a team's club is one of its competition's clubs.
These tools go through the forms the admin site and the club registration pages use, so the three agree on every rule.

| Tool | Does |
| --- | --- |
| `list_clubs(query, competition_id, limit, offset)` | The clubs, with the competitions each is linked to. |
| `create_club(title, short_title, abbreviation, email, website, twitter, facebook, youtube, competition_ids)`, `update_club(club_id, …, status, primary_person_uuid, primary_position)` | `ClubEditForm`. `competition_ids` links the new club to competitions in the same call. The primary contact is one of the club's own people. A club cannot take the address (slug) of another: the public site finds a club by its slug alone. |
| `link_competition_clubs(competition_id, club_ids)`, `unlink_competition_clubs(competition_id, club_ids)` | Add clubs to, or remove them from, a competition's clubs through `CompetitionForm`, leaving the others as they are (`update_competition(club_ids=…)` replaces the full list). The response says which were `linked` and which `already_linked` (or `unlinked` and `not_linked`). Unlinking keeps the club, its people and the teams it entered. |
| `list_team_roles(competition_id)`, `create_team_role(competition_id, name)` | The roles a competition's teams give their people (Captain, Coach, Manager; `TeamRoleForm`). |
| `list_people(club_id, team_id, query, limit, offset)` | People by club, by team and/or by name, with their contact details; at least one filter is required. `uuid` identifies a person to the other tools. Seeing them takes the permission the admin site asks for (see [Authorization](#authorization)); `get_team` lists a squad by name for any administrator. |
| `create_people(people=[…])`, `update_person(person_uuid, …)` | `PersonEditForm`: names, gender (`M`, `F` or `X`), date of birth, email and phone numbers. A person's club is changed from the admin site (a transfer). |
| `delete_person(person_uuid)` | Refused for a person with statistics recorded or in a team of a season that has started (`Person.objects.deletable()`, the rule of the admin's delete view), and while other records still name them. |
| `get_team(team_id)` | As the read tool, with `people`: the squad as `[{id, person: {uuid, name}, number, is_player, roles: [{id, name}]}]`, in the order of `TeamAssociation.Meta.ordering` (players first, by number). |
| `set_team_squad(team_id, members, replace)` | Adds people to a team, or changes those already in it, through `TeamAssociationFormSet` (up to 100, all or none). A member is `{person_uuid, number, is_player, role_ids}`; `{first_name, last_name, gender, date_of_birth, email, mobile_phone}` in place of `person_uuid` creates the person in the team's club first. Only what is given changes for a person already in the team; `clear_number` takes their number away and an empty `role_ids` their roles. `replace=true` makes the squad exactly the members given. The response lists `people_created`, `added`, `updated`, `removed`, `club_created` and the squad as saved. |
| `remove_team_member(team_id, person_uuid)` | Takes one person out of a team; the person is kept. |

`update_team(club_id=…)` and `create_team(club_id=…)` are refused for a club that is not linked to the team's competition, with a message naming the `link_competition_clubs` call that fixes it.

#### Rules shared with the admin site

These live in the models and forms, so the admin site, the club registration pages and the tools apply the same ones:

- **People come from the team's club.** `TeamAssociationForm` only offers `team.club.members`; the tool names the person's own club when it refuses one.
- **A number is worn once in a team.** `TeamAssociationForm` checks a number against the rest of the team, and `TeamAssociationFormSet` compares the people saved together, so two people can exchange numbers in one submission.
  Only a number that was changed is checked: a team that already has a number twice can still be saved as it stands.
- **A person with statistics for a team stays in it** (`TeamAssociationQuerySet.removable()`). `set_team_squad(replace=true)`, `remove_team_member`, the registration formset and the admin's delete view all refuse to take them out.
- **Roles belong to the competition** (`competition.team_roles`).

#### Teams without a club

A competition without clubs is valid (a social competition, where the team is all there is), but a person cannot exist without a club.
A team without a club is therefore given one before it has people, by `Team.ensure_club()`:

1. the team takes the club of its competition that has its name (or the address a club of its name would have), if there is one; otherwise
2. a club named after the team is created, added to the competition's clubs and given to the team.

A club is not created when a club outside the competition already has the name: the same people may have entered another competition, but that is not assumed.
The error names that club and says to add it to the competition's clubs and give it to the team (`link_competition_clubs`, `update_team`), or to create a club of another name (`create_club`).

`set_team_squad` does this in the same transaction as the squad, so "add these players to this team" is one call and nothing is kept if the squad is refused.
In the admin site, adding a person to a team without a club leads to a page that offers to give the team its club; before, that page raised an error.
Both ask `Team.ensure_club_permissions()` what it takes, which is what doing it by hand takes: `competition.change_team` on the team and, when a club has to be created, `competition.add_club` and `competition.change_competition`.

Once a competition has a club it is a competition with clubs: the team form offers a club for every team in it (the name of a team is then optional and defaults to its club's), and the public site lists the club with the season's clubs.

This is a stopgap for the data model, in which a person has exactly one club; [#649](https://github.com/goodtune/vitriolic/issues/649) proposes people in teams without a club and membership of several clubs.

### Draws

Rather than create a season's matches one call at a time, an agent sets up the same inputs an administrator gives the admin site's Draw Generation wizard and asks the server to build the draw.
The wizard's form (`DrawGenerationForm`), the division structure builder and `build_draw` share `tournamentcontrol.competition.draw.services.generate_stage_draw`, so the same inputs always build the same matches.

| Tool | Does |
| --- | --- |
| `list_draw_formats(teams, is_final, include_text)` | Draw formats, filtered as the wizard does: an odd team count rounds up and formats for that number or one fewer suit. |
| `get_draw_format(draw_format_id)`, `preview_draw_format(text, teams)` | A format's rounds and matches as structured data, with warnings (a team twice in a round, W/L references to a later match, byes, pairings covered). Preview does not save. |
| `create_draw_format(name, text, teams, is_final)`, `update_draw_format`, `delete_draw_format` | `DrawFormatForm`, whose line-numbered validation errors are returned as the admin form shows them. The `create_draw_format` description carries the format syntax. Formats are global; deleting one needs `competition.delete_drawformat` and leaves matches built from it untouched. |
| `list_season_exclusion_dates`, `add_season_exclusion_dates(season_id, dates)`, `delete_season_exclusion_dates` | Several dates per call; adding an existing date is a no-op. Matches already on an added date are listed, not moved. |
| `list_division_exclusion_dates`, `add_division_exclusion_dates(division_id, dates)`, `delete_division_exclusion_dates` | The same for one division. |
| `list_timeslots(season_id)`, `create_timeslot(season_id, start, interval, count, start_date, end_date)`, `update_timeslot`, `delete_timeslot` | Time slot rules (`SeasonMatchTime`): `start=18:40, interval=50, count=3` gives 18:40, 19:30 and 20:20. |
| `get_timeslots(season_id, date)` | The kick-off times the rules produce (`Season.get_timeslots`). |
| `build_draw(builds, dry_run, replace_existing, verbose)` | Builds stages or pools from formats in one atomic call (up to 50). Each build gives `stage_id` or `pool_id`, `draw_format_id` or `draw_format_text`, `start_date`, `rounds` (repeating the format), `offset` and `alternate_home_away_on_repeat`. Dates follow the season's mode and skip excluded dates; W/L references are wired to `*_eval_related`. `dry_run` returns the plan (exactly what a real run saves) without saving; existing matches are refused unless `replace_existing`, which deletes those without results. |

An eval on `create_match` / `update_match` (`AgentMatchEditForm`) is checked before it is saved: a side is one of a team, an undecided team or an eval; a positional eval must name an earlier stage (by default the one this stage follows), an existing pool and a position within its team count; a W or L eval needs a related match of the same division in an earlier stage or an earlier round of the same stage, which rules out self references and cycles.
Placeholder sides are serialised with their eval: `{"id": null, "title": "Winner Semi 1", "eval": "W", "eval_related_id": 599}`, and a side with nothing to decide it is titled "TBA".

### Scheduling

Every tool that sets a match's date or time applies the same rules (`tournamentcontrol.competition.mcp.admin.scheduling.ScheduleValidator`):

1. the date is not before the season starts nor excluded for the season or the division (`Match.clean`);
2. when the season has time slot rules, the time is one of the date's slots ("19:00 is not a time slot on 2026-10-14; valid: 18:40, 19:30, 20:20");
3. the teams' time preferences are respected (`MatchScheduleForm`);
4. unless `ignore_clashes`: no other match at the same place and time, no team playing twice at the same time, and no declared team clash, checked against the database and against the other matches of the same batch.

`ignore_clashes` waives rules 3 and 4 only, as in the admin scheduler; it never waives an excluded date or a time slot.
A match has no database constraint against two matches sharing a place and time, so the tools take a row lock on the season while they check clashes and save, and concurrent calls are applied one after the other.

| Tool | Does |
| --- | --- |
| `reschedule_match(match_id, date, time, place_id, ignore_clashes)` | Sets the date, time and/or place of one match. The kick-off instant is recomputed in the place's time zone. |
| `schedule_matches(items, ignore_clashes, atomic, verbose)` | The same for up to 500 matches at once. With `atomic` (default) nothing is saved unless every item is valid, and every failing item is reported by index; otherwise the valid items are saved. |
| `auto_schedule(season_id, date, place_ids, stage_ids, ignore_clashes, dry_run)` | Fills a date's time slots × grounds grid with that date's unscheduled matches: matches in division, stage, pool, round and id order each take the first free cell, slots earliest first and grounds in the order given, skipping cells that break a rule for that match. |
| `swap_match_allocations(match_id, other_match_id, ignore_clashes)` | Exchanges the date, time and place of two matches of the same season; every rule above applies to each match in its new slot. |

A match that is live streamed is not moved off a streamed ground and is never swapped: remove its live stream first.
Moving it between streamed grounds resynchronises its broadcast.

### Withdrawals

| Tool | Does |
| --- | --- |
| `withdraw_team(team_id, from_date, void_played_results, dry_run)` | Takes a team out of its division part way through a season. Each unplayed match of the team on or after `from_date` (default: its first unplayed match) becomes a bye for the opponent through `utils.convert_to_byes`, the block `regrade` uses: the team's side is cleared, `is_bye` set, the time and ground released and the referee appointments removed, while the date is kept so the bye is listed by `list_matches_awaiting_results` and processed with `record_match_result(bye_processed=true)`. A match whose other side is already empty is deleted. Played matches, forfeits and processed byes are kept; `void_played_results` sets `include_in_ladder=false` on them and the ladder signals rebuild the totals. The team is removed from other teams' clash lists. Refused while the team is in an unplayed match of a later stage or in a live streamed match; `dry_run` reports the plan without saving; a second call changes nothing. The response lists `converted_to_bye` (with the time and ground released), `deleted`, `kept_with_results`, `blocked`, `clashes_removed` and `warnings` (a points formula without a `bye` term). Every other match keeps its id, time, ground, referees and broadcast. |

### Results and referees

| Tool | Does |
| --- | --- |
| `list_matches_awaiting_results(season_id, division_id, date)` | Matches that have kicked off without a result, and byes not yet processed once their season has played their day, exactly as the admin dashboard, the home page's "Enter results" task and the season's set-up checklist count them (`dashboard.matches_require_basic_results`). Processed byes, washouts, matches left out of the ladder, matches in a complete season and matches mirrored from an upstream provider (their results come from the provider) are left out. |
| `record_match_result(match_id, home_team_score, away_team_score, is_forfeit, forfeit_winner_id, bye_processed)` | Enters or revises a result through `MatchResultForm`; the ladders are updated by the same signals as the admin. |
| `list_season_referees(season_id)` | The referees registered for the season. |
| `set_match_referees(match_id, referee_ids)` | Replaces the appointments through `MatchRefereeForm`. |

### Live streaming

| Tool | Does |
| --- | --- |
| `list_season_stream_keys(season_id)` | The stream keys not tied to a ground (used by ad-hoc events), with their YouTube stream ids and usage. |
| `list_season_stream_events(season_id)` | The ad-hoc live stream events (broadcasts that are not a match). |
| `list_streamed_grounds(season_id)` | The grounds that are camera positions, with their stream keys and upcoming streamed matches. |
| `create_season_stream_key(season_id, title)` | Creates the YouTube stream and stores its key. |
| `delete_season_stream_key(season_id, stream_key_id)` | Refused while an event uses it; the stream is removed from YouTube first. |
| `enable_ground_live_stream(ground_id)` | Creates the ground's YouTube stream and returns its key. |
| `disable_ground_live_stream(ground_id)` | Refused while an upcoming match on the ground is set to be streamed; removes the stream from YouTube. |
| `enable_match_live_stream(match_id)` | Requires a streamed ground; queues the broadcast creation and binding (`sync_live_stream`). |
| `disable_match_live_stream(match_id)` | Requires the match to be streamed; queues the broadcast removal. |
| `resync_match_live_stream(match_id)` | Runs `sync_live_stream` in the request: creates the broadcast of a streamed match that has none, otherwise updates its title, description, schedule and stream binding (removes it when the live stream was withdrawn). A title YouTube rejects as too long is retried in its [shorter forms](live-stream-templates.md#titles-youtube-rejects). Returns `action` (`created`, `updated` or `removed`), the broadcast id, its link and the bound stream; a rejection by YouTube is the error result. Safe to repeat. |
| `create_season_stream_event(season_id, title, start, stop, description, stream_key_id)` | `LiveStreamEventForm`; the broadcast is created on YouTube first (its id is the event's id), then the binding and thumbnail are queued (`sync_live_stream_event`). Times without an offset are in the season's time zone. |
| `update_season_stream_event(season_id, event_id, …)` | Only the arguments given change; an empty `stream_key_id` detaches the key and `live_stream: false` withdraws the broadcast. Queues the synchronisation. |
| `delete_season_stream_event(season_id, event_id)` | The broadcast is removed from YouTube first; one already gone counts as removed. |
| `resync_season_stream_event(season_id, event_id)` | Runs `sync_live_stream_event` in the request: updates the broadcast's title, description, schedule and stream key binding, or removes it for a withdrawn event. Returns `action`, the broadcast id, link and bound stream; a rejection by YouTube is the error result. A broadcast that no longer exists on YouTube cannot be recreated under the event's id, which is reported as an error. Safe to repeat. |

The YouTube side effects are the ones the admin views perform around the forms (`edit_ground`, `edit_livestreamkey`, `delete_livestreamkey`, `edit_livestreamevent`, `delete_livestreamevent`, `edit_match`, `resync_match_live_stream`); they need the season's YouTube credentials and authorisation, which are configured from the admin site.
The `enable`, `disable`, `create` and `update` tools queue the broadcast synchronisation as the admin views do; the `resync` tools run it before answering so the outcome can be reported.

### Compact responses

`create_match`, `update_match`, `reschedule_match`, `record_match_result` and `create_team` take `verbose`. With `verbose=false` a match is returned as its identifiers and scheduling fields only:

```json
{"saved": true, "match": {"id": 451, "round": 1, "date": "2026-10-07",
 "time": "18:40", "place_id": 22, "home_team_id": 31, "away_team_id": 38,
 "status": "upcoming"}}
```

`build_draw`, `schedule_matches` and `auto_schedule` are compact unless `verbose=true`.

## Changelog

- **Clubs, people and squads.** `list_clubs`, `create_club`, `update_club`, `link_competition_clubs`, `unlink_competition_clubs`, `list_team_roles`, `create_team_role`, `list_people`, `create_people`, `update_person`, `delete_person`, `set_team_squad` and `remove_team_member`; `get_team` lists the squad.
  A team without a club is given one when it gets a squad, from the tools and from the admin site.
  Three rules are now applied by the admin site as well as the tools: a number is worn once in a team, a person with statistics for a team is not taken out of it, and a club cannot take the address of another (see [Clubs, people and squads](#clubs-people-and-squads)).
- **Byes awaiting results.** `list_matches_awaiting_results`, the admin dashboard's Awaiting Scores, the home page's "Enter results" task and the season's set-up checklist share one definition of a match waiting for a result.
  A processed bye is never listed, even one given a kick-off time, and a bye not yet processed is listed once its own season has kicked off a match on its day or later: the day of another season, or of the server's clock, no longer counts.
- **Bulk creation.** `create_grounds`, `create_divisions`, `create_teams`, `create_stages` and `create_pools` add several records in one call, all or none (see [Bulk creation](#bulk-creation)).
  Rebuilding the demo competition takes 7 calls for its records instead of 40.
- **Byes and withdrawals.** `create_match(is_bye=true)` creates a single bye; `update_match` gained `is_bye`, `clear_home_team` and `clear_away_team` to convert an unplayed match to a bye (releasing its slot and referees) and an unprocessed bye back to a match; the new `withdraw_team` turns a team's remaining matches into byes for the opponents without rebuilding the draw. `delete_team` points to it.
- **MySideline matches.** `list_matches_awaiting_results` (like the admin dashboard's Awaiting Scores and the season results page) no longer lists matches mirrored from MySideline, whose results come from MySideline.
  The dashboard's Awaiting Detailed Results widget and the detailed results on the season results page leave them out as well.
- **Draw building and batch scheduling.**
  Draw format, exclusion date and time slot tools, `build_draw`, `schedule_matches` and `auto_schedule`; eval fields on `create_match` / `update_match`; time slot rules enforced on every scheduling path; a team can no longer be scheduled twice at the same time (unless `ignore_clashes`).
- **Response size.**
  The match tools listed under [Compact responses](#compact-responses) gained `verbose`. It defaults to `true` (the full match, as before) for this release; the next release will default it to `false`. Clients that read the full match from these tools should pass `verbose=true` explicitly.
- **Escaped titles.**
  Match titles rendered as HTML escape team and pool titles (they were inserted with `|safe`, so markup in a title reached the page); the plain-text forms (`get_home_team_plain`, the REST API and the MCP tools) return titles as written.
- **Placeholder titles.**
  A side of a match with no team, undecided team or eval is titled "TBA" (it was the string "None") in the MCP tools, the REST API and the web pages; an eval that cannot be read is shown as written.

## Tool annotations

The read tools carry `readOnlyHint: true`; every tool that changes data is published with `readOnlyHint: false`, `destructiveHint: true` where it deletes or withdraws something, `idempotentHint: true` where repeating it has no further effect, and `openWorldHint: true` where it also acts on YouTube.
Clients use these to decide when to ask the person before running a tool.

## Testing

```bash
uvx tox -e dj52-py313 -- tournamentcontrol.competition.tests.test_mcp_admin tournamentcontrol.competition.tests.test_mcp_admin_draw tournamentcontrol.competition.tests.test_mcp_admin_people
```

The tests call the toolset directly with a fake request, drive the tools over JSON-RPC through the HTTP endpoint with a session, and run the complete OAuth flow (registration, authorization with PKCE, token exchange, refresh) against django-oauth-toolkit before calling the tools with the bearer token. `tests/e2e/test_mcp_admin_client.py` rebuilds a demo competition (three divisions, 153 matches including finals) with the MCP client: 40 calls create its records one at a time (competition, season, venue, grounds, divisions, stages and teams), then 11 calls set up the time slots, exclusions and draw formats, build the draw and schedule it, where building and scheduling the matches one at a time took about 150.
