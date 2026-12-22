# Security Policy

## Reporting a vulnerability

Sonar is a single-maintainer project. Report vulnerabilities privately by opening a security advisory on the GitHub repository (Security tab → "Report a vulnerability"). Please do not open public issues for vulnerabilities. Expect acknowledgment within a few days; this is a hobby project, not a company.

## Scope and trust model, stated plainly

Sonar's threat surface is small by design — the README states the trust assumptions in full. The short version:

- The baseline file is operator-curated input. Unit names from it are passed to `systemctl` as argv after a `--` separator — they can never read as options.
- Everything Sonar writes lives in two XDG directories; the state directory is safe to delete wholesale.
- All sessions on a machine share one machine-state file. A same-user process that can write the state file can influence what sessions read. That is the documented trust boundary, not a vulnerability — but crossing it (e.g. a symlink escape, a path traversal in state handling, injection through unit names into hook output) absolutely is.
- The hook runs on every prompt submit with a hard time budget; anything that lets external input inflate that cost is in scope.

## Supported versions

Only the latest release. There is no backporting infrastructure.
