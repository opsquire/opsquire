# Contributing to opsquire

Bug reports, ideas and pull requests are welcome. Report a vulnerability privately instead, as
[SECURITY.md](SECURITY.md) says.

## Pull requests

- Keep each one to a single change, with tests for what it changes. `bash scripts/ci.sh` runs every check the
  repository runs; [Development](README.md#development) lists them one by one.
- Title it `area: summary` (`ui:`, `plans:`, `home:` ...), the way the commit history reads: release notes are
  grouped by that prefix. The description says why.
- Every pull request runs the checks. It merges, by squash, once they pass, the CLA is signed and a maintainer
  approves it.

## The Contributor License Agreement

Before your first pull request can merge, sign the Contributor License Agreement. The CLA assistant comments on
the pull request with a link; signing takes one click with your GitHub account and covers all your later pull
requests. You keep the copyright in your contribution. The agreement lets the maintainer distribute it under the
project's license, [FSL-1.1-ALv2](LICENSE), and under other terms later. It is based on the Apache Software
Foundation's Individual Contributor License Agreement. If your employer has rights to your work, get its permission
first.

## After the merge

Opsquire is developed in a private repository and published here one release at a time. A merged pull request is
brought into that repository with you as co-author and ships in the next release, whose notes list it.
