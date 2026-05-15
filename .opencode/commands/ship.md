---
description: "Generate a commit message from staged/unstaged changes, commit, and push to remote"
---

Generate a commit message, commit all changes, and push to the remote.

Steps:

1. Run `git status`, `git diff` (staged + unstaged), and `git log --oneline -10` in parallel to understand the current state.

2. Stage all relevant changed and untracked files (avoid committing secrets like `.env`, credentials, keys). Draft a concise commit message that summarizes the changes — focus on the "why", follow the style of recent commits.

3. Commit with the message, then run `git status` to verify success.

4. Push to the remote. If the current branch has no upstream set, push with `-u origin <branch>`.

5. Report the final commit hash and pushed branch.
