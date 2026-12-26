# Claude Code instructions

## Primary context source

**Always read and follow the project instructions in `.github/copilot-instructions.md`** which contains:

- Repository structure overview (Django reusable apps for sporting clubs)
- Development workflow and testing guidelines (`tox`)
- Detailed Django best practices and patterns
- Test writing guidelines using `django-test-plus`
- Security and permission testing requirements
- Model field and admin view testing patterns
- Import organization and positive assertion requirements

## Key project context

This is a Django-based repository providing reusable applications for sporting club websites, including:

- Common utilities (`touchtechnology/common`)
- Admin building blocks (`touchtechnology/admin`)
- Content management (`touchtechnology/content`)
- News system (`touchtechnology/news`)
- Competition management (`tournamentcontrol/competition`)
- Tournament Ops site (`tournamentcontrol/competition/compops`, see `docs/compops.md`)

## Test structure

- **Unit tests**: Use Django test framework with `django-test-plus`, located within each module
- **E2E tests**: Use Playwright with `pytest-django`, located in `tests/e2e/`
- **E2E in CI**: runs on pushes to `main`, and on a pull request only while it carries the `e2e` label; add the label for changes a browser would notice
- **Execution**: Run via `tox` for full suite or specific environments

### Pictures in pull requests

- The E2E workflow publishes, in the pull request's Artifacts tab, only the screenshots the pull request description names in a hidden line: `<!-- screenshots: name, explorer:name -->`.
  A name is the file name without `.png`; a shell prefix posts it from that shell only.
  Find names in the test code or the E2E job summary, and re-run the job after editing the line.
- Show a new view or page, and the admin pages of a new model: add or extend an E2E test, add the `e2e` label and name its screenshot.
- Show a visible change with the few screenshots that tell the story, usually one to five, at most 10 a shell.
- Show nothing for a change with no visual effect: write no selection line.
- If a change cannot be explained in plain English in under 200 words, add a Mermaid diagram to the description and keep the words to 200 at most.

### Taking screenshots

Take your own screenshots of a new or changed page with the local harness.
`harness/README.md` says what it needs; the example name `pr` can be any name.

- Set up once: `harness/pg.sh start`, `harness/db.sh pr`, `harness/seed.sh pr`, then `harness/serve.sh pr 8300`.
  Run `harness/stop.sh pr` when you are done.
- An admin page: `harness/shots.sh --name pr --only <page> --widths 1440 --no-video`.
  The page names are in `state/pr/pages.json` under the state root after the first run.
- A public view, or a state that only a test sets up: `harness/test.sh pr e2e -- e2e/<test>.py`.
  It needs the database but not the seed or the server; set `SCREENSHOTS_DIR` to an absolute path to choose where the pictures go.
- Use only the harness seed or the test factories, never a deployment's database or copied production data.
- The harness runs `manage.py` for you.
  This is the one allowed exception to the rule against running management commands.

### Running tests

- Run `tox -l` to list the environments.
  Pick the latest Django/Python combination.
- Run `tox -e <env>` to run all tests for the environment.
- Run `tox -e <env> -- tournamentcontrol.competition` to run all the tests for that module.
  You can add more modules.
- Run `tox -e <env> -- tournamentcontrol.competition.tests.test_competition_admin.GoodViewTests.test_competition` to run a specific test.
- You can combine various fragments, but always use the full dotted address (for example `package.module.Class.test_method`) and never a path (such as `package/module.py::Class::test_method`).

## Writing migrations

- A deploy runs old and new code against one database for a while, and old code leaves a new column out of its `INSERT`
- A new column must be nullable (`null=True`) or carry `db_default=`; `test_migration_safety` enforces it (see `docs/migrations.md`)
- Remove a column over two releases: one that stops reading and writing it (nullable or with `db_default=` if old code still inserts without it), then a later one that drops it

## Important reminders

- Follow existing code patterns and Django idioms
- Always use named URLs and proper template path methods
- Test both positive outcomes and security/permission scenarios
- Assert the expected value with `assertEqual`; never `assertNotEqual`, `assertIsNotNone` or `assertTrue`/`assertFalse`
- Use the `django-test-plus` idioms: no `html=` argument to `assertResponseContains` (give it the whole element), no assigned response (`response = self.get(...)`), `self.assert_http_###_name()` rather than `.status_code`, with `assert_http_302_found(url=...)` rather than `assertRedirects`, plus `assertLoginRequired`, `assertResponseHeaders` and `get_check_200`. For a query string pass `data=` on the request; `self.reverse()` cannot take `query=`, so use `django.urls.reverse(..., query=...)` only when the URL string itself is needed
- Build class-level test data in `setUpTestData`; never override `setUpClass` without calling `super()`
- Before opening a PR, run the environment with no selector (`tox -e <env>` alone) as CI does; module order changes what leaks between tests
- A new admin delete route needs a case in `tests/e2e/admin_delete.py`; `test_every_delete_route_has_a_case` enforces it
- Build strings with f-strings, except logger calls (printf-style lazy arguments), SQL placeholders and `_()` strings; modernise `%`, `.format()` and `super(Class, self)` only in files the PR already modifies
- Use ORM relations instead of manual queries
- Never perform `git add .` - always be explicit about the files you add
- Never make up ways to run the tests, follow the instructions (`harness/test.sh` is allowed for [screenshots](#taking-screenshots))
- Python `import` statements must ALWAYS appear at the head of a file.
  The ONLY exception is if doing so would create a cycle, but you should try to remove the cycle first
- Never run Python scripts directly using `python script.py` - always use the proper Django management command interface or test framework
- Never try to run Django management commands, this is a library, not a Django project; the one exception is the harness, for [screenshots](#taking-screenshots)
- Write Markdown files one sentence per line, in Australian English, with headings in sentence case; run `tox -e vale` on any Markdown you change (see `docs/style.md`)
- In pull request descriptions, issues and comments keep each paragraph on one line: GitHub shows every line break there as a break

## Continuous Improvement

**Keep this CLAUDE.md file synchronized with `.github/copilot-instructions.md`** - whenever that file changes structure or content, update this summary to reflect the current guidance and maintain alignment with project standards.
