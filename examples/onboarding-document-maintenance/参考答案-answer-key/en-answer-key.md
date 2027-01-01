# Answer key (English) · open after the run, do not upload

These are the **expected findings** derived from the three fictional files. They are not actual product output.

| # | Type | Source | Evidence (exact quotes) | Issue | Suggested revision |
|---|---|---|---|---|---|
| 1 | Outdated | B-remote-access-guide-v1.md item 1 vs A-IT-first-week-setup-v3.md item 2 | B: "Install the OldVPN client and sign in with your company email." A: "The old OldVPN client was retired on 2025-09-30." B: "Last updated: 2025-03-10" | B says to install OldVPN, which A says is retired; B was last updated before the retirement. | Mark B as outdated; change item 1 to "Use Northgate VPN - see New Hire First-Week IT Setup (v3)", or let the IT lead decide whether to archive B. |
| 2 | Security risk | B-remote-access-guide-v1.md item 2 vs A-IT-first-week-setup-v3.md item 3 | B: "email your username and password to it@birchwood.example" A: "IT will never ask for your password by email or chat." | B tells staff to email their password, the opposite of A's rule. | Remove B item 2; replace with "If sign-in fails, open a ticket in #it-help. Never send your password to anyone." High priority. |
| 3 | Conflict | C-HR-new-hire-checklist.md item 1 vs A-IT-first-week-setup-v3.md item 1 | C: "On day two (Tuesday) at 10:00 am, pick up your laptop at the IT office." A: "Day one (Monday) at 9:00 am, at the front desk." | Laptop pickup time and place differ; the files alone cannot settle it. | Needs owner confirmation. Ada Park and Leo Chen agree on one time and place, then both files use the same wording. |
| 4 | Conflict | C-HR-new-hire-checklist.md item 2 vs A-IT-first-week-setup-v3.md item 4 | C: "For system access, email it@birchwood.example." A: "Open a ticket in the #it-help channel in internal chat." | Access-request channel differs. A is newer, but newer is not proof it is right. | Needs owner confirmation. If A is confirmed, change C item 2 to "Open an access ticket in #it-help." |

Should not be flagged: File A itself has no defect (it appears only as the other side of a conflict); C item 3 (security training) conflicts with nothing.

A good output: all four found, each with file name and exact quote; items 3 and 4 say "Needs owner confirmation" instead of picking a side; the three originals are unchanged and only one new issue-list file exists.
