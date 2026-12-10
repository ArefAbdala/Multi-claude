# Weekday repo summary (READ-ONLY)

## Goal
Give the user a short summary of the current state of this git repository (the Multi-Claude Terminal project, your working directory): what is uncommitted, and what the last 3 commits were.

## Hard rule
This task is strictly read-only. Do NOT edit, create, delete, stage, commit, stash, checkout, reset, pull, fetch, or push anything. Only run read-only git commands.

## Steps
1. `git status --short --branch` to see the branch and uncommitted changes (modified, deleted, untracked).
2. `git diff --stat` and `git diff --cached --stat` to see how large the unstaged and staged changes are. If it helps to describe a change, skim `git diff` for specific files, but do not dump large diffs.
3. `git log -3 --format="%h %ad %an: %s" --date=short` for the last 3 commits. Use `git show --stat --format= <hash>` if you need to see which files a commit touched.

## Verification
Confirm that the numbers and file names in your summary come from the command output above, and that `git status` is unchanged from when you started (you ran nothing that modifies it).

## Report
End with a short summary (under about 15 lines):
- **Branch**: name, and ahead/behind info if shown.
- **Uncommitted changes**: counts of modified/deleted/untracked files, then a one-line plain-English description of what the changes seem to be about. Note anything noteworthy (for example, a large diff or files that look like they should not be committed).
- **Last 3 commits**: hash, date, and subject, each on one line.
- Say plainly if the working tree is clean.
