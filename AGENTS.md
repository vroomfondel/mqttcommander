# AGENTS.md

CLI for managing Tasmota devices via MQTT (discovery, commands, OTA upgrades), built on `mqttstuff`. Code, docs and
commit messages are in English.

## Commit messages

Format:

```
<summary>

- <change 1>
- <change 2>
```

Rules:

- Subject: just the summary, no type or scope prefix (no `feat:`, `fix:`, `docs:`, no `feat(<area>):`), no trailing
  period, at most 72 characters.
- Summary in English, imperative mood, capitalized: `Add`, `Update`, `Remove`, `Fix`, `Bump`.
- One blank line, then a bullet list (`- `), one bullet per logical change, each starting with a capitalized imperative
  verb and ending with a period.
- Put file names, modules, classes, functions, config keys and env vars in backticks: `mqttcommander/cli.py`,
  `MqttCommander`, `config.local.yaml`.
- A version bump is its own bullet: `- Bump version to X.Y.Z.`
- Describe what the diff changes. Do not invent motivation, test results or deployment state.
- No emojis, no em dashes, no `Co-Authored-By` or other trailers, no closing remarks.
- Never copy secret values (tokens, passwords, private keys) or personal data (names, addresses, IPs, hostnames) from
  the diff into the message; name the variable or file instead.
- Output only the commit message, without a code fence.

Example:

```
Declare requests dependency and raise minimums

- Add `requests` to the dependencies in `pyproject.toml`.
- Raise the `mqttstuff` and `pydantic` minimum versions.
- Bump version to 0.0.7.
```

## Code

- Code comments: one line, only for constraints (what breaks, which version, which upstream bug), no em dashes.
- Black with line length 120, isort, mypy clean (`make prepare` runs tests and pre-commit).
- Markdown tables are column-aligned.
- Never put real credentials in this repo; secrets live in untracked `*.local.*` files (`config.local.yaml`,
  `repo_scripts/include.local.sh`), which are never committed or printed.
