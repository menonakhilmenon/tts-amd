---
description: "Generate a commit message from staged/unstaged changes, commit, and push to remote"
model: "zai-coding-plan/glm-5.1"
---

Use a subagent (task tool, subagent_type: "general") to perform all git operations. Do NOT run any git commands directly in the main context — delegate everything to the subagent.

The subagent should:

1. Run `git status`, `git diff HEAD`, and `git log --oneline -10` in parallel to understand the current state.

2. Stage all relevant changed and untracked files (avoid committing secrets like `.env`, credentials, keys). Draft a concise commit message that summarizes the changes — focus on the "why", follow the style of recent commits.

3. Commit with the message, then run `git status` to verify success.

4. Push to the remote. If the current branch has no upstream set, push with `-u origin <branch>`.

5. Return the final commit hash and pushed branch.

Report the subagent's result (commit hash and branch) back to the user.
