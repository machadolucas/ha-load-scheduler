# Load Scheduler

The `load_scheduler` hub plans flexible loads against price and optional solar
forecasts. Each load is a config subentry with its own device, target and
actuation policy. Read the [architecture and contracts](docs/architecture.md)
and [card data and resource notes](docs/card.md) for the part you change.

## Planning and control boundaries

- Add scheduling policy to HA-free code and pass in an aware clock. Do the
  arithmetic in UTC and resolve daily windows in local time. Preserve
  quarter-hour reservations, contiguous runs and min-run/min-off constraints.
  Keep boosts and one-shot requests out of the ordinary plan that
  `keep_plan` compares.
- Preserve actuator precedence: manual override, low-temperature floor,
  buy-price keep-on, schedule, divert, then off. The temperature floor must
  still work when planning fails. A relay returning from unavailable has
  recovered, and ownership of a commanded run persists until off is observed.
  In coexist mode, leave externally started runs alone.
- Numeric feedback uses watts and binary feedback uses on/off. When feedback
  is unavailable, live state and delivery measurement fall back to the
  controlled entity. Test both recovery and the missing-feedback path.
- Use `_async_read_recorder` for recorder reads. Its caller waits at most ten
  seconds, and a late answer can trigger a replan. Use the real test database
  in [test_recorder.py](tests/ha/test_recorder.py) and the unfrozen-clock cases
  in [test_stalled_recorder.py](tests/ha/test_stalled_recorder.py).
- For display, use `LoadPlan.shown_periods`. The actuator's `periods` clips
  running periods to the present. Each schedule sensor write also creates
  a recorder row. Route counters through `sensor._PROGRESS` and keep bulky
  attributes out of recorder history. [test_steady_plan.py](tests/ha/test_steady_plan.py)
  counts the writes. Keep the two bundled cards build-free and update their
  sensor, editor and contract tests together.
- Remove credentials and household identifiers from captured price/solar
  payloads before adding them as fixtures.

## Checks

Use the locked development environment (`uv sync --locked`). Find the minimum
supported Core in `hacs.json` and the development Core and test-plugin overrides
in `pyproject.toml`. Run the checks that match the change:

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest tests/test_engine.py tests/test_keep_plan.py
node tests/frontend/card_editor_test.mjs
uv run pytest --cov=custom_components/load_scheduler --cov-fail-under=90
tools/test_core.sh "$(jq -r .homeassistant hacs.json)"
```

[Tests](.github/workflows/test.yaml) runs the locked checks and minimum Core on
pushes and pull requests. The newest Core check runs on Mondays and on manual
dispatch. [Validate](.github/workflows/validate.yaml) runs hassfest and HACS.

## Releases

For a release, update the integration manifest version, `pyproject.toml` and
the local project entry in `uv.lock` together. Update [CHANGELOG.md](CHANGELOG.md),
push the release commit to `origin/main` and check CI for that commit. Check
current releases with `gh release list` and publish `vX.Y.Z` with
`gh release create`. The GitHub release creates the tag HACS sees. See the
[README branding notes](README.md#integration-icon) for bundled artwork.
