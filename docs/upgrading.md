# Upgrading from 4.x

## `generate_pdf_grid` takes a primary key

The `generate_pdf_grid` task no longer accepts a `Season` instance as its first argument.
Pass the season's primary key, and the date as an ISO `YYYY-MM-DD` string.

## The admin has shells

From 5.0 the admin is drawn by a *shell*: a complete set of templates, styles, scripts and icons.
The Python that drives the admin is the same for every shell.
The admin ships two, `workbook` (the default) and `explorer`. A deployment chooses one when it builds its site:

```python
from touchtechnology.admin.sites import AdminSite

site = AdminSite(name="admin", shell="explorer")
```

The 4.x theme is gone. `touchtechnology/admin/shells.py` describes a shell.

## Admin templates moved into the shells

In 4.x the pages of the admin were at names that did not depend on a theme, such as `touchtechnology/admin/list.html`. In 5.0 every page is in the folder of its shell, such as `touchtechnology/admin/workbook/list.html`. The old names are gone.
A template that *extends* a page by its 4.x name fails with `TemplateDoesNotExist`, unless the name is one of the four below.

### Names that still work, for now

These four names are kept as thin shims for a release or two.
A shim holds no markup.
It extends the page of the same name in the folder of the shell the admin wears.
The shims will be removed in a later release, so change your templates to the new names (see "How to extend a page now") when you can.

| 4.x name                          | The shim extends                          |
| --------------------------------- | ----------------------------------------- |
| `touchtechnology/admin/base.html` | `touchtechnology/admin/<shell>/base.html` |
| `touchtechnology/admin/list.html` | `touchtechnology/admin/<shell>/list.html` |
| `touchtechnology/admin/edit.html` | `touchtechnology/admin/<shell>/edit.html` |
| `40x.html`                        | `touchtechnology/admin/<shell>/40x.html`  |

`<shell>` is `workbook` or `explorer`.

A shim finds the shell in the `shell` variable of the template context.
The admin puts `shell` in the context of every page it renders itself: the pages of the components, the home page, the sign-in page and the wizards.
The `touchtechnology.admin.context_processors.brand` context processor puts it in the context of every template.
Add that processor if you extend `40x.html` from the error pages of your public site.
When a template has no `shell`, the shim extends the page of the default shell, `workbook`, even if the site wears `explorer`.

### Names that are gone

These pages have no shim.
Each one is now in the folder of the shell, under the same name:

- `touchtechnology/admin/edit.multiple.html`
- `touchtechnology/admin/edit.related.html`
- `touchtechnology/admin/index.html`
- `touchtechnology/admin/permissions.html`
- `touchtechnology/admin/settings/index.html`
- `touchtechnology/admin/group/list.inc.html`
- `touchtechnology/admin/user/list.inc.html`
- `touchtechnology/admin/_htmx_tab_empty.html`
- `touchtechnology/admin/_htmx_tab_related.html`

For example, `touchtechnology/admin/edit.related.html` is now `touchtechnology/admin/workbook/edit.related.html` and `touchtechnology/admin/explorer/edit.related.html`. Two more changed:

- The `mvp` list templates were renamed.
  See "The `mvp` names are gone" below.
- `touchtechnology/admin/_version.html` is gone.
  See "The `version_string` tag is gone" below.

The pages of the components moved in the same way.
The template base of a component is the folder of its admin pages, such as `tournamentcontrol/competition/admin`. A page that was at `<template base>/<name>` is now at `<template base>/<shell>/<name>`. For example, `tournamentcontrol/competition/admin/base.html` is now `tournamentcontrol/competition/admin/workbook/base.html` and `tournamentcontrol/competition/admin/explorer/base.html`. The same is true of `touchtechnology/content/admin/base.html`. The library keeps no copy at the old name.

### The `mvp` names are gone

In 4.x the code that draws a list of related objects was named after the old theme.
The theme is gone, so the names are gone.
The code does the same work.
Change these names in your project:

| 4.x | 5.0 |
| --- | --- |
| `{% load mvp_tags %}` | `{% load admin_lists %}` |
| `{% mvp_list ... %}` | `{% admin_list ... %}` |
| the `mvp_list_template` filter | the `admin_list_template` filter |
| `mvp/list.html` | `touchtechnology/admin/<shell>/_list.html` |
| `mvp/list.inc.html` | `touchtechnology/admin/<shell>/list.inc.html` |
| `mvp/list.split.inc.html` | `touchtechnology/admin/<shell>/list.split.inc.html` |
| `_mvp_related`, `_mvp_select_related`, `_mvp_prefetch_related`, `_mvp_only` and `_mvp_annotate` on a model | `_list_related`, `_list_select_related`, `_list_prefetch_related`, `_list_only` and `_list_annotate` |

The `related` filter keeps its name.
The library keeps no copy at an old name.
A template that loads `mvp_tags` fails with `TemplateSyntaxError`. A template that extends `mvp/list.inc.html` fails with `TemplateDoesNotExist`.

A model that still has an `_mvp_*` method gets no error.
The admin ignores the method, and the lists of that model run the untuned queries.
Rename the methods.

### Templates that replace a page

A template of yours that *replaces* a page of the admin is a different case.
Where the admin finds a page by searching, a template at the 4.x name still wins, for either shell.
The admin searches the template folders of a component and then `touchtechnology/admin/`, so `tournamentcontrol/competition/admin/season/edit.html` in your project is still chosen.
This is how the admin finds `list.html`, `list.inc.html`, `edit.html`, `edit.related.html` and `permissions.html`.

The admin does not search for some pages.
It asks for them by name, in the folder of the shell: the home page (`index.html`), the sign-in page, the HTMX tab fragments and the list wrapper (`_list.html`).
A template of yours at the 4.x name of one of these no longer replaces it.
Put your template in the folder of the shell.

### How to extend a page now

To change a page for both shells, put your template at the name the admin looks for, and extend the page of the shell in the context:

```django
{% extends shell.template_dir|add:"/list.html" %}
```

`shell` is in the context when the admin renders the page (see above).
For a page of a component, add the name of the shell to the folder:

```django
{% extends "tournamentcontrol/competition/admin/"|add:shell.name|add:"/base.html" %}
```

To change a page for one shell, put your template at the name in the folder of that shell, and extend the page of the same name.
Django finds the page of the library when a template extends its own name:

```django
{# templates/touchtechnology/admin/explorer/list.html #}
{% extends "touchtechnology/admin/explorer/list.html" %}
```

### Blocks

Every block that the 4.x `base.html`, `list.html` and `edit.html` defined is still in both shells.
What a block holds is now the markup of the shell, not Bootstrap 3, so check each template that fills a block in both shells.
A block that a page does not define is ignored without an error.

The full notes for the change are in pull request #392.

## The `NODE_CACHE` setting is gone

5.0 removes the `TOUCHTECHNOLOGY_NODE_CACHE` setting and the `Placeholder.invalidate_cache()` method.
Nothing has written to that cache since 2018, when the sites of the application nodes stopped being cached.
After an application node was edited, the content admin cleared the whole cache.
With the default value, `"default"`, that cleared every key of the default cache, for every tenant.

The cached URL tree of the sitemap is now thrown away for one tenant at a time.
It is thrown away when a node, competition, season, club, division or team of that tenant is saved or deleted.

Remove `TOUCHTECHNOLOGY_NODE_CACHE` from your settings.
If no other code uses the cache it named, remove that cache from `CACHES` too.
The library ignores the setting if you keep it, and shows no error.
Code that calls `invalidate_cache()` fails with `AttributeError`.

The full notes for the change are in pull request #422.

## The staff pages of the public site are gone

In 4.x the public competition site (`CompetitionSite`) had pages for staff: result entry, per-player statistics, stage progression, live-stream control, runsheets and a page where a team member forfeits a match. 5.0 removes them.
Staff do this work in the admin and in CompOps.

There are no redirects.
Below the URL of a season, these paths are now unknown paths, and the site returns 404 for them:

| Path | URL name | The page that is gone |
| --- | --- | --- |
| `results/` and `results/<YYYYMMDD>/` | `results` | The times that wait for results |
| `results/<YYYYMMDD>/<HHMM>/` | `match-results` | Result entry for one time |
| `results/match/<id>/` | `match-details` | Per-player statistics for a match |
| `results/progress/` | `progression-list` | The stages that wait for progression |
| `results/progress/<division>/<stage>/` | `progress-teams` | Progression of a stage |
| `stream/` and `stream/<YYYYMMDD>/` | `stream` | The times that have live streams |
| `stream/<YYYYMMDD>/<HHMM>/` | `stream-control` | Start, test and stop the live streams of one time |
| `runsheet/` and `runsheet/<YYYYMMDD>/` | `runsheet` | The runsheet of a day |
| `forfeit/` | `forfeit-list` | The matches a team member can forfeit |
| `forfeit/<id>/` | `forfeit` | Forfeit a match |

A template that reverses one of these names fails with `NoReverseMatch`. This is true for the full name, such as `{% url "competition:results" ... %}`, and for the name made from the application, such as `{% url application.name|add:":results" ... %}`. Remove the link.

These templates are gone.
A template of yours at one of these names is no longer used:

- `tournamentcontrol/competition/results.html`
- `tournamentcontrol/competition/match_detail.html`
- `tournamentcontrol/competition/progression_list.html`
- `tournamentcontrol/competition/progress_matches.html`
- `tournamentcontrol/competition/stream.html`
- `tournamentcontrol/competition/runsheet_list.html`
- `tournamentcontrol/competition/runsheet.html`
- `tournamentcontrol/competition/forfeit_list.html`
- `tournamentcontrol/competition/forfeit.html`

The admin's pages with the same file names are in `tournamentcontrol/competition/admin/<shell>/`. They stay.

Three names are gone from the Python:

- `StreamControlForm` in `tournamentcontrol.competition.forms`.
- `permissions_required` in `tournamentcontrol.competition.sites`. Nothing in the library called it.
  Code that imports it fails with `ImportError`. To check a permission in a view of your own, call `guardian.utils.get_40x_or_None`, which it wrapped, or give `permission_required=True` to a `generic_*` view of an `Application`.
- `CompetitionAdminMixin` in `tournamentcontrol.competition.sites`. The admin's views `day_runsheet`, `match_results`, `edit_match_detail`, `progression_list` and `progress_teams` are now methods of `CompetitionAdminComponent` in `tournamentcontrol.competition.admin`. Their URLs, permissions and templates in the admin did not change.

The decorator `competition_by_slug` (and `competition_by_slug_m`) in `tournamentcontrol.competition.decorators` no longer does two things that only the removed pages used:

- It finds the `match` only when the URL also names the `division`. Before, a URL with a season and a match, but no division, gave the view the match.
  Now the view gets no `match`. This is what already happens to a `team` or a `stage` without a division.
- It does not change `timestr` into `time`. The view gets `timestr`, the string from the URL.

If a subclass of `CompetitionSite` has URLs like these, its view must find the match or parse the time itself.
Give the match URL argument a name other than `match`, or do not decorate that view with `competition_by_slug_m`, because the decorator removes `match` from the arguments.

The stream control page was one of the pages that raised an error when the YouTube authorisation of a season had expired.
[Tournament Ops](compops.md#when-youtube-must-be-authorised-again) now does its work, and says who can fix the authorisation.

### Where staff do the work now

| The page that is gone | Admin | CompOps |
| --- | --- | --- |
| Result entry | Yes. The day's results page (`admin:fixja:match-results`), the Awaiting Scores widget and the season's Schedule tab. | Yes. The results panel of the day page, the page of a time and the page of a match result. |
| Per-player statistics | Yes. The detailed results of a match (`match:detail`) and the detailed results widget. | Yes. The scorers of a match. |
| Stage progression | Yes. The season's progression list and the progress page of a stage. | No. |
| Start, test and stop a live stream | No. The live stream page of a day (`match-live-stream`) sets up the day's streams, and `resync-live-stream` sends them to YouTube again. No page of the admin changes the status of a broadcast. | Yes. The streams page, the stream controls of a time and of a match, and the booth. |
| Runsheet | Yes. The run sheet of a day (`match-runsheet`), to print. | Yes. The day page. |
| A team member forfeits a match | Partly. Staff can record a forfeit on the match. A team member has no page that calls `Match.forfeit()` and sends its notifications. | No. |

The REST API can also start, test and stop a broadcast: `POST /api/v1/livestreams/<uuid>/transition/`, for a user with `competition.change_match`.

There are two more gaps:

- **Scorers who are not staff.**
  The public pages accepted a user with the permission `competition.change_match`, for all matches or for one match (with `django-guardian`).
  The user did not have to be staff.
  Result entry in the admin and in CompOps needs staff status.
  A volunteer scorer who is not staff can no longer enter results.
- **CompOps is optional.**
  A project must mount CompOps (see `docs/compops.md`).
  Until it does, staff have only the admin, and no page starts or stops a live stream.

The full notes for the change are in pull request #437.

## The home page asks each widget whether it has anything to show

`DashboardWidget.show()` has always been part of the widget API, but in 4.x the home page never called it: every widget of a component was drawn, whatever `show()` returned.
From 5.0 `AdminSite.dashboard()` calls `show()` on each widget class and leaves out a widget that returns a false value.
The widget's template is not rendered and its `context` is not built.

The competition's Awaiting Detailed Results widget is the one widget of the library with its own `show()`: it is drawn only while a match awaits a detailed result.
The other widgets are drawn as before.

Check the `show()` of any widget of your own.
It now runs on every view of the home page, for every person the menu shows its component to, so keep it cheap: ask the database with `exists()`, or not at all.
A `show()` that raises takes the home page down; the guard that leaves out a widget whose `context` fails does not cover `show()`.

The full notes for the change are in pull request #531.

## The `en-AU` catalogues are gone

The apps no longer ship `locale/en-AU`. Django never loaded those catalogues, because it looks for a directory named `en_AU`, and they held no translations.
A project that offers `en-au` in `LANGUAGES` sees no change: these apps show their source strings, as before.

## The storage no longer looks for `tenant_schemas`

`touchtechnology.common.storage.FileSystemStorage` no longer has `tenant_schemas.storage.TenantStorageMixin` among its bases.
In 4.x the mixin was imported when `tenant_schemas` was installed and replaced with an empty class when it was not; `tenant_schemas` is not a dependency of this library.
The bases are now `MakeDirectoryMixin`, `WalkMixin` and Django's `FileSystemStorage`. A project that keeps its media per tenant should mix `TenantStorageMixin` into its own storage class.

## The storage no longer has `mkdir` or `rmdir`

`MakeDirectoryMixin` keeps `makedirs`, but its `mkdir` and `rmdir` are gone.
The media admin makes and removes folders on any `FileSystemStorage` through Django's own API, so it no longer called them.
A storage that is not a file system can still define `mkdir(name, path=None)` and `rmdir(path)`: the media admin calls them when they are there, and says the storage cannot make or remove folders when they are not.

## Three method decorators are gone

`touchtechnology.common.decorators` no longer has `cache_control_m`, `permission_required_m` or `user_passes_test_m`. Each wrapped a decorator *factory* in `method_decorator`, so it could not be given its arguments and never worked.
Write the Django decorator at the call site instead:

```python
from django.contrib.auth.decorators import permission_required
from django.utils.decorators import method_decorator


@method_decorator(permission_required("app.change_thing"))
def thing(self, request, *args, **kwargs): ...
```

The decorators that take no arguments stay: `csrf_exempt_m`, `login_required_m`, `never_cache_m`, `staff_login_required_m`, `superuser_login_required_m`, `require_GET_m` and `require_POST_m`.

## `ResizedImageFieldFile` is gone

`touchtechnology.common.storage` no longer has `ResizedImageFieldFile`. Its `regenerate` method called `Image.ANTIALIAS` and `Image.tostring`, which Pillow removed, so it raised `AttributeError` the first time it ran.
No field in this library used it.
A project that imported it must make its resized copies with Pillow itself, for example `Image.thumbnail` with `Image.Resampling.LANCZOS`.

## The `version_string` tag is gone

The `admin` template library no longer has `{% version_string %}`, and `Application` no longer has a `version` property.
Both looked for a `__version__` attribute that no package in this library defines.
So `version` always returned the name of the application and nothing more, and logged a warning for each module it looked in.
When the tag had no component, it raised `AttributeError`. No template in this library used them.

To show the installed version, use the `{% version %}` tag from the `common` library, for example `{% version "vitriolic" %}`, or call `importlib.metadata.version("vitriolic")` in Python.

## Hidden seasons and divisions answer 404

A disabled competition or season, and a draft division, now answer 404 by their address, on every public page and `.ics` feed.
Before, only the lists left them out.
Superusers, and staff who may change seasons or divisions, see them as a preview, sent with `Cache-Control: private`.
Templates need no change.
See [What the public site shows](visibility.md).

## Navigation lists leave out hidden seasons and divisions

The season lists of `CompetitionSite.competitions` and the competition page, and `seasons` in the template context, no longer hold a disabled season, for anyone, staff included.
`divisions` on a division's pages no longer holds a draft division.
A template that already checks `season.enabled` in its loop may drop the check.
An `{% empty %}` message now shows for a competition with no enabled season, where such a check left a blank.

`other_seasons` is gone from the template context: use `seasons`, and skip the one marked `current`.

Staff reach a disabled season from the admin, or by its address if they may preview it.
A template that loops over `competition.seasons.all` on a season's pages or below is still not filtered: use `seasons` or `competition.seasons.public` there.
See [What the public site shows](visibility.md#navigation-lists).

## The REST API and the MCP tools leave out hidden seasons and divisions

REST API v1 no longer serves a disabled competition, a disabled season or a draft division, nor what is in them: its lists leave them out and their addresses answer 404.
The public MCP tools no longer tell of them either; before, a superuser saw draft divisions there, and nobody saw disabled seasons.
Superusers, and staff who may change seasons or divisions, see what they may preview, as on the public site.
A reader of the API that relied on seeing them, such as an app that shows draws before they are published, gets less data and no error.
See [What the public site shows](visibility.md).

## The REST API answers 409 when YouTube must be authorised

`POST /api/v1/livestreams/<uuid>/transition/` answered 500 when the YouTube authorisation of the season had expired.
It now answers 409, with a message to show and a code to test:

```json
{
  "success": false,
  "error": "The YouTube authorisation for this season has expired or been revoked. An administrator must authorise it again from the YouTube button on the admin's seasons list.",
  "code": "youtube_authorisation_expired"
}
```

| `code` | What it means |
| --- | --- |
| `youtube_authorisation_expired` | The authorisation of the season has expired, or somebody revoked it. |
| `youtube_not_authorised` | Nobody has authorised the season. |

`success` and `error` mean what they did before, and every other answer is the same.
A client that tries again after a 500 must not try again after this 409: an administrator must act first.

## The `generate_pdf_grid` task takes a primary key

`tournamentcontrol.competition.tasks.generate_pdf_grid` takes the primary key of a season, and no longer accepts a `Season` instance.
If your code queues or calls the task, pass `season.pk`, and pass the date as an ISO string:

```python
generate_pdf_grid.delay(season.pk, date="2026-02-13", templates=templates)
```

This matters during a deploy only if you come from a release before 5.0.0b8 with `TOURNAMENTCONTROL_ASYNC_PDF_GRID` on.
Let the queued grid jobs finish before your workers move to the new release.
A job left over in the old form fails, and the person who asked for the PDF must ask again.
