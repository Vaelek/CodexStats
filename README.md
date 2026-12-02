# CodexStats

Just a small standard-library CLI for summarizing local Codex session JSONL logs.

![alt text](docs/image.png)

![alt text](docs/image-1.png)

```powershell
python .\codexstats.py
python .\codexstats.py --project D:\code\Python\codexstats --since 2026-12-01
python .\codexstats.py --session 01a238 --json report.json
python .\codexstats.py --json                 # JSON to stdout
python .\codexstats.py --discover            # projects and sessions
python .\codexstats.py --discover projects
python .\codexstats.py --list sessions --json # discovery as JSON
python .\codexstats.py --tui              # interactive browser and live monitor
```

By default it scans `~/.codex/sessions` recursively. 
Use `--logs DIR` to select another log directory. 
`--session` matches an ID or filename substring;
`--project` matches a working-directory substring; 
`--since` and `--until` filter by session date (`YYYY-MM-DD`).  An asterisk marks a session whose last recorded token-usage turn has no matching completion event in the log.
`--discover` (alias `--list`) prints available projects and sessions; pass `projects`, `sessions`, or `all` to select what to show (the default is `all`).
Discovery honors the same filters and can be exported with `--json`.
`--tui` opens a full-screen, color terminal dashboard. 

Changing logs refresh every two seconds. The TUI uses only the standard library and requires an interactive terminal.

Reports include recorded token values, cached and derived uncached input, per-turn input growth, quota snapshots when changed, tool-call counts, and compaction markers. Missing values remain absent in JSON or display as `?`;
uncached input is derived as input minus cached input only when those values are available. 
Logs without token usage still appear if they contain metadata or activity events.
