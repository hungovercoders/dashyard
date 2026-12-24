# Contributing

## Set up

You need Docker, [mise](https://mise.jdx.dev) and nothing else; mise installs the right
Python, uv and task.

```sh
mise install
task setup      # dependencies
task up         # the AWS Emulator and dashyard, at http://admin.localhost:8000
task demo       # registers the example dashboard and opens it
```

## Before you open a pull request

```sh
task lint
task test
```

Both must pass; CI runs the same two. `task test` needs Docker, because it deploys the
whole stack into the AWS Emulator.

## What a pull request should say

- **What changed and why.**
- **Verified:** what you checked, and how (tests, the emulator, a real browser, a real
  AWS account).
- **Not verified:** what you could not check. Say so plainly; most of this project has
  not yet run on real AWS, and pretending otherwise helps nobody.

## Conventions

- Every command goes through `Taskfile.yml`.
- Prefer fewer files over clever layering.
- A new dependency or a new AWS service needs agreeing first: open an issue.
- If a change is about security, add a test that fails without it, and check that it
  does.
- A change to what is stored in the state bucket that the previous release could not
  read needs a format bump and a migration (`src/dashyard/storage.py`).

## Security problems

Not in a public issue: see [SECURITY.md](SECURITY.md).

## Licence

By contributing you agree that your contribution is licensed under
[Apache-2.0](LICENSE), as the rest of dashyard is.
