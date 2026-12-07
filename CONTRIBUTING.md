# Contributing

Issues and pull requests are welcome.

- The plugin must stay standard-library only and run on Python 3.11, the
  version the DroppedNeedle image ships.
- Run the checks from the README's **Tests** section before opening a pull
  request; CI runs the same ones.
- Keep `plugin.toml`'s `version` unchanged in feature pull requests. Releases
  bump it separately (see **Releasing** in the README).
- Never paste real API keys, magnet links or tracker URLs into issues, logs or
  test fixtures.
