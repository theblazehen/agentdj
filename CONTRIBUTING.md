# Contributing

Issues and pull requests are welcome. For anything larger than a fix, open an issue first so we can
agree on the shape.

## Set up

```sh
uv sync            # add --extra face etc. to work on a sensor
mise run lint      # ruff check and ruff format --check
mise run test      # pytest
```

Without mise: `uv run ruff check .`, `uv run ruff format --check .`, `uv run pytest -q`.

## Ground rules

- Tests use the fakes in `tests/`: no network, no devices, no real player except the one test that
  starts a muted `mpv`. A change in behaviour comes with a test that fails without it.
- Every field a sensor stores is declared with a retention. A sensor never stores camera frames,
  audio or typed text, and never logs or wakes with typed text.
- Heavy imports (mediapipe, onnxruntime, model2vec, essentia) stay inside `start()` or the analyzer
  subprocess.
- [docs/design.md](docs/design.md) describes how things work today. Update it in the same pull
  request when behaviour changes.
- Add a line to [CHANGELOG.md](CHANGELOG.md) under "Unreleased" for anything a user would notice.

## License

By contributing, you agree that your contribution is licensed under the
[AGPL-3.0-or-later](LICENSE), like the rest of the project.
