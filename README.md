# ArduPilot DevTools

Tools for ArduPilot developers, mostly around AI-assisted review and PR
workflow. Each directory has its own README with install notes.

| Dir | What |
|---|---|
| [`Shepherd/`](Shepherd/) | `/shepherd` Claude Code skill: takes a draft AIReview PR to clean Claude and Codex reviews, AP-Review ACCEPT and green CI, fixing and pushing in a loop. Includes the `claude-push-gate` hook and `git-allow-push`, which limit Claude's pushes to branches you allow, and the `codex-session` wrapper. |
| [`PR_Status/`](PR_Status/) | static HTML page showing the status of your open GitHub PRs (CI, reviews, conflicts, AP-Review), plus a CI queue page |
| [`claude/`](claude/) | Claude Code slash commands and scripts: `/cost` quota view, `/codex` second opinion, `/handover` |
| [`codex/`](codex/) | Codex CLI tools: a skill that asks Claude for a review, and `codex-usage` quota view |

Licensed under the GNU General Public License v3; see [`LICENSE`](LICENSE).
