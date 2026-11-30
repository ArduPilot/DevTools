# /reviewprs

The ArduPilot AI pull-request review system: a Claude Code slash command that
reviews the open PRs carrying a review label, cross-checks each one with a
second independent AI reviewer, publishes an HTML report and posts the findings
back to the PR.

It lives in its own repository: **https://github.com/ArduPilot/APReview**

That repo holds the command itself (`commands/reviewprs.md`), the scripts that run
it unattended on a dedicated box (`runner/`), and the operational notes
(`docs/review-box.md`). Install the command with:

```sh
git clone https://github.com/ArduPilot/APReview.git
cp APReview/commands/reviewprs.md ~/.claude/commands/
```
