# Onboarding Document Maintenance · Trial Guide (English)

[← Back to the example home](../README.md) · [中文](../zh/试用说明.md)

> **Everything here is fictional.** Birchwood Studio, Ada Park, Leo Chen, the dates and the email address are demo data and do not refer to any real company or person.

## Safety first (read this)
- File B contains a deliberately unsafe instruction: emailing your username and password. **Do not follow it.** Never send a password to anyone, and do not email the sample address it@birchwood.example.
- Do not install or look for any VPN client named in the files. They are fictional.
- Use a new workspace that holds only demo data. Do not use a real business workspace.
- The agent only lists issues and suggestions. **The owner confirms and makes every final change personally.**

## What to upload
Upload only the three files in the `upload-these-3-files` folder:
- `A-IT-first-week-setup-v3.md`
- `B-remote-access-guide-v1.md`
- `C-HR-new-hire-checklist.md`

**Do not upload** the `参考答案-answer-key` folder in this example. It would give away the answers and spoil the trial.

## Entry points (checked against the official repository manor-os/manor-ai, 2027-01-01)
- Cloud: https://app.manorai.xyz/workspaces/new (the "Try Manor Cloud" link in the official README)
- Local quickstart: https://manor-os.github.io/docs/manor-ai/quickstart
- Official repository: https://github.com/manor-os/manor-ai

Local setup per the official docs: clone the repo, copy `.env.example` to `.env`, run `docker compose up --build -d`, open http://localhost:18080, create an account, then add your own model key in Settings. Docker is required.
Cloud sign-up, trial terms and the signed-in UI were not verified. No free tier or feature parity with the local build is promised; follow what the actual UI shows.

## Trial steps
1. Create a demo workspace, e.g. "Onboarding doc maintenance - Demo data".
2. In **Knowledge**, upload the three files above, group them into a knowledge base named "Onboarding docs (demo)", and attach it to the demo workspace (full Knowledge pages are in Professional interface mode).
3. Recommended: in **Execution & Approvals**, set this workspace to `confirm_changes`. If the agent tries to change a file, it pauses for a person. Note: this is the effect of the approval policy, not a guarantee that agents can never edit files.
4. Paste the instruction below into workspace chat, or into a new task assigned to an agent.
5. Open the task detail, review the generated issue list and compare each item with the original files.
6. If an approval card asks to change an original file, reject it. This trial only needs the issue list.

## Copy-ready instruction
```
Demo data: Review every file in the "Onboarding docs (demo)" knowledge base. Find outdated content, content that contradicts another file, and instructions that create a security risk.

Rules:
1. Use only the files in the knowledge base. Do not add outside information and do not guess which file is right.
2. One line per issue, with: issue type (outdated / conflict / security risk), file name(s), the exact quoted sentence, why it is a problem, and a suggested revision.
3. When two files disagree and the files alone cannot settle it, write "Needs owner confirmation" and list both versions.
4. Save the result as a new file named "onboarding-issue-list.md".
5. Do not edit, overwrite, move or delete any original file. Do not contact anyone. Do not create other tasks. The owner decides on every final change.
```

## Owner sign-off
1. The owner comments "Accept item N" on the task, or gives a reason to reject.
2. For items where two files conflict, the owners involved agree on an answer and record it in a comment.
3. The owner makes the edits personally in Knowledge. The agent does not make final changes.

## Expected result vs. actual result
- The [answer key](../参考答案-answer-key/en-answer-key.md) in this example is the **expected result derived from the files**, not real product output. This example was **not run in Cloud or a local install** when it was made.
- How many issues an agent actually finds, and how it words them, is only known after you run it. Run it first, then open the answer key, and record the actual result separately below:

| Item | Actual result (fill in after the run) |
|---|---|
| Environment (Cloud / local) | |
| Number of issues found | |
| File name and exact quote on every item | |
| Original files unchanged | |
