# ArduPilot DevTools

Tools for ArduPilot developers, mostly around AI-assisted review and PR
workflow. Each directory has its own README with install notes.

| Dir | What |
|---|---|
| [`Shepherd/`](Shepherd/) | `$shepherd` in Codex and `/shepherd` in Claude Code take a draft AIReview PR to clean local reviews, AP-Review ACCEPT and green CI. Includes the push hooks, `git-allow-push` and `codex-session`. |
| [`PR_Status/`](PR_Status/) | static HTML page showing the status of your open GitHub PRs (CI, reviews, conflicts, AP-Review), plus a CI queue page |
| [`claude/`](claude/) | Claude Code slash commands and scripts: `/cost` quota view, `/codex` second opinion, `/handover` |
| [`codex/`](codex/) | Codex CLI tools: a skill that asks Claude for a review, and `codex-usage` quota view |

Licensed under the GNU General Public License v3; see [`LICENSE`](LICENSE).
