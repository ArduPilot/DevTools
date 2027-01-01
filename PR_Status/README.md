# PR_Status

Builds a static HTML page showing the status of your open GitHub PRs. It needs Python 3.8+ (standard library only) on Linux or macOS, and a GitHub token (see below).

## Install

    # copy pr_status.py, template.html and config.example.json into one directory
    ./pr_status.py --init              # writes ~/.config/pr_status/config.json for your token's login
    ./pr_status.py -v                  # first run
    xdg-open ~/.config/pr_status/pr_status.html

Then add the cron line that `--init` prints, e.g.

    */15 * * * * /usr/bin/python3 /path/to/pr_status.py

Options: `-c CONFIG`, `--init`, `-v`, `--json FILE` to dump the data.

The config is the first that exists of: `-c`, `$PR_STATUS_CONFIG`, `$XDG_CONFIG_HOME/pr_status/config.json` (default `~/.config/...`), then `config.json` next to the script. Relative `output`, `token_file` and `shepherd` paths are relative to the config file. `config.example.json` lists every key.

GitHub's search sometimes leaves PRs out without reporting an error. The script remembers the PRs on the last page (in `.<page name>.known.json` next to the page), and looks up any that search missed directly, so they don't drop off the page.

The script never changes the existing page if a fetch fails (the `devcall`, dependency and `shepherd` lookups are the exceptions, see below). It exits non-zero, so cron mails you the error. A response that has data but also partial errors is not a failure: GitHub returns these when some PRs are hidden from the token, for example by an organization's 2FA policy. The errors are logged, and the page is written without the PRs that came back empty.

## Token

The script tries these in order: `$GH_TOKEN` / `$GITHUB_TOKEN`, then `token_file`, then `gh auth token`.

`gh auth token` uses the desktop keyring, so it only works while you are logged in, and cron's `PATH` may not include `gh`. To run headless, put a token in a file with `chmod 600` and set `token_file`. A classic token with the `repo` scope (or `public_repo` for public repos only) is enough. A project-based `apreview` also needs `read:project`.

## Page

- **✓** marks a PR as dealt with. Ticks are stored in the browser's localStorage along with a fingerprint of the PR. When the fingerprint changes, the tick clears and the row gets an orange bar saying why. It stays cleared even if the PR goes back to how it was (CI failing then passing again), until you tick it again.
- **New** counts comments and reviews by others since you ticked the PR. For a PR you have never ticked, it counts since your own last comment, review or commit (a commit counts only if you wrote it).
- The comment count adds inline review comments from the last 30 reviews only, to keep the query small, so it can be low on heavily reviewed PRs.
- With `depends` in `reset_on`, a PR that names other PRs or issues it depends on gets a tag for each, such as "needs #123" or "#123 merged". Its tick clears when one of them is merged or closed. A dependency is a reference straight after "depends on", "requires", "needs", "based on", "builds on", "on top of", "blocked by" or "waiting for", where that phrase starts a line or sentence of the PR body. Examples: `Depends on #123 and ArduPilot/mavlink#45`, `**Requires:** https://github.com/ArduPilot/ardupilot/pull/123`, `This branch is based on #123`, or a bare `Depends on:` followed by a list of references. The same phrases elsewhere in a sentence, as in "nothing here depends on #5", and references in parentheses don't count. Editing a dependency out of the body later doesn't clear the tick. If the lookup fails, the page is still written, and the header says "dependency status unavailable".
- Closed and merged PRs disappear on the next run. Their ticks are pruned once the PR has been missing for a week, so a run that misses PRs by mistake doesn't lose ticks.
- The PR's branch is shown under its title and links to the branch on GitHub. It's shown as `owner:branch` when it's in a repo that belongs to neither the PR's repo nor its author, such as someone else's fork. It's included in the search.
- For a PR from another repo, such as a fork, where CI ran on the branch, the CI column also shows a smaller "fork:" badge for the CI that ran on the branch there, e.g. on push. It links to that repo's Actions runs for the branch. The column sorts on the PR's own CI.
- Click a column header to sort it. Type to search; all words must match. `/` focuses the search box, and Esc or the × button in the box clears it.
- With `shepherd` set, a Shepherd tab appears while any PR is being shepherded, is blocked waiting for your answer, is done but still open, or could be shepherded (see below). The URL fragment `#shepherd` selects that tab, including across reloads. The search box works there too, matching the PR, title, branch, state, goals and question text, and its columns sort the same way. Each tab keeps its own search and sort.
- The page reloads itself every `refresh_seconds`. The "updated" time turns red after `stale_minutes`.

## config.json

| key | meaning |
|---|---|
| `github_user` | your login. "Others" means anyone but you. If empty, it is the token's login. |
| `searches` | GitHub search qualifiers, one search each, merged. `{user}` is replaced by `github_user`. e.g. `"review-requested:{user}"` |
| `include_repos` | fnmatch patterns such as `"ArduPilot/*"`. An empty list means all repos. |
| `exclude_repos` | fnmatch patterns to drop. |
| `ignore_users` | logins whose comments don't count as activity. |
| `ignore_bots` | ignore GitHub App/bot accounts. |
| `reset_on` | what clears a tick: `activity` (comment or review by others), `ci_failure` (CI enters or leaves failing), `ci` (any CI state change), `branch_ci_failure` (CI on the PR's branch in its own repo, e.g. your fork, enters or leaves failing), `branch_ci` (any change in that CI), `review_decision`, `conflict` (ignored while GitHub reports the merge state as unknown), `apreview` (APReview verdict), `push` (new head commit), `devcall` (enters or leaves the `devcall` filter), `depends` (a PR or issue it depends on is merged or closed, see above) |
| `apreview` | optional, default `{"user": "AP-Review"}`; `null` hides the APReview column. Where the verdict comes from: the `field` single-select (default `Result`) on org project `project_owner`/`project_number`, and/or the `Verdict: X` line (plain or bold) in the first five lines of the newest comment by `user`. When both exist, the newer one wins. The default reads only the bot's comment. To also use the project's field (which needs the `read:project` token scope), use `{"user": "AP-Review", "project_owner": "ArduPilot", "project_number": 33, "field": "Result"}`. |
| `devcall` | adds a `label` tag, in front of the GitHub labels, to PRs that match `filter` (project board filter syntax, e.g. `"status:ReadyForDevCall is:open"`) on the public org project `project_owner`/`project_number`. It is read with an anonymous REST request, which needs no token. If the request fails, the page is still written without the tags, and the header says so. Leave it empty to turn it off. |
| `output` | where the HTML page is written (default `pr_status.html` beside the config). New HTML and `--json` outputs are private to the current user. Updates preserve existing permissions. |
| `title` | page title (default "`<user>` PR Status"). |
| `refresh_seconds`, `stale_minutes`, `token_file`, `page_size` | as named. If GitHub returns 502s, lower `page_size`. |
| `ci_status` | optional URL of a `ci_status.py` page to link to from the header. |
| `shepherd` | optional path to the `/shepherd` skill's `shepherd.py` (in [`../Shepherd`](../Shepherd)). While a live Claude session has a PR active or blocked, or a shepherded PR is done (all four goals pass) but still open on this page, the page gets a Shepherd tab listing those PRs (filtered by `include_repos` and `exclude_repos`), with each one's goals, fix rounds and pending question. The AP-Review column shows the verdict (accept, comment or request changes) as on the PRs tab, marked "(old)" when it is for an earlier head. A done PR that is still a draft says to mark it ready for review; one already marked ready says it is waiting to be merged. Done PRs stay listed after their session exits, but not once the PR has new commits, a new base, a merge conflict, CI that is no longer passing, or an available APReview verdict that is stale or no longer ACCEPT, or a later session has worked on it, and drop off as soon as the PR is merged or closed. A live session's running PR is listed even when the page's search doesn't include it. Any other draft PR on the page with the `AIReview` label is listed last, as a "candidate", with its AP-Review, CI and merge state and the `/shepherd` command that starts it. Under each PR it shows how to find its session, so you can answer: the session's title, Emacs buffer (from claude-code.el), terminal, directory, a claude.ai link if the session has used Remote Control, and a `claude --resume <id>` command that uses the recorded profile and working directory. For an active or blocked PR with no recorded loop job, the tab prompts you to restart the loop with `/shepherd status` in its session. Blocked PRs also show the `/shepherd resume` command to answer with. Click any of these commands to copy it. Last-check ages appear once Shepherd records a check with a timezone offset. The "updated" column is the age of the last activity on the PR, blank for one the page's search doesn't include. The data is from each session's last tick (`shepherd.py status --all --cached --json --done --stale`), so it makes no GitHub calls. If it fails, the page is written without the tab, and the header says so. The tab puts session ids, terminal names, directories and question text in the page, so don't turn it on for a page you host publicly. |

## CI queue page

`ci_status.py` writes `ci_status.html`, a page showing who is holding a repo's GitHub Actions queue. It is not specific to you, so it can be hosted for everyone; ArduPilot's is at https://firmware.ardupilot.org/Tools/CIJobs/. It shows:

- running and queued jobs, in total and per runner label, and the age of the oldest queued job
- running and queued jobs per owner, and per PR or branch
- distinct head commits seen in push-triggered workflows, workflow runs and cancelled runs per owner and per branch over the last `--hours` (default 24)

New CI HTML, JSON and daily log files are owner-only. Updates preserve existing file permissions.

A run makes about 200 API calls and takes 20-30s, so run it every 10-15 minutes, e.g.

    */10 * * * * /usr/bin/python3 /path/to/ci_status.py --pr-status pr_status.html

Options: `--repo` (default `ArduPilot/ardupilot`), `-o OUTPUT`, `--hours`, `--refresh`, `--stale`, `--token-file`, `--pr-status URL` to link back to a PR status page, `--json FILE`, `--lock FILE` to keep the lock out of a web directory, `--log-dir DIR` to append each run's findings as a JSON line to `DIR/YYYY-MM-DD.jsonl` (UTC) for trend graphs (its 24h owner totals are rolling, so they overlap between lines), `-v`. It finds a token the same way as `pr_status.py` and needs `pr_status.py` and `ci_template.html` beside it.
