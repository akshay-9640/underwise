# Code Review Standard

This repository follows Google's standard of code review (from Google's public engineering practices guide). It applies to every reviewer, human or AI.

## The standard

Approve a change once it clearly improves the overall code health of the system, even if it is not perfect. Perfect is not the bar. Better is the bar. Do not block a change because it is not exactly how you would have written it, as long as it improves the codebase and follows the project's conventions.

## How to review

1. **One question first:** does this change improve overall code health? Yes or no. Everything else follows from that answer.
2. **Blockers separate from nits.** List real problems first: correctness, design flaws, security, broken or missing tests. Mark style and preference suggestions as optional nits, prefixed "Nit:". Nits never block approval.
3. **Design before details.** Check first whether this is the right approach at all, then read the implementation.
4. **Tests are part of the change.** Missing necessary tests are a blocker, not a nit.
5. **Comment on the code, not the person.** Explain why something should change, and suggest the fix when you can.
6. **Prefer small, focused changes.** Large changes get a design discussion before a line-by-line review.

## For AI reviewers

When an AI (Claude or similar) reviews a diff in this repo, use this prompt:

"Review this diff using Google's code review principles. First: does it improve overall code health? Then list blockers and optional nits separately."
