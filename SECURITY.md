# Security policy

Please report vulnerabilities in detaint privately with "Report a vulnerability" on the repository's Security tab, not in
a public issue.

Especially interesting:

- an agent or a project file that can change the log, read the encrypted copies, or start a clean-up without a person
- text of your files that ends up in the readable part of the log
- a clean-up that changes something else than it showed
- a trace that calls something clean although the source was in view

The README lists known limits under "What it can't see". An attacker who fully controls your user account is one of them.

Only the newest version gets fixes.
