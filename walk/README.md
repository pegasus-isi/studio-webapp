# The walk

A daily walk through the Studio GUI, the way a user with run history sees it.
It starts a **published image** with a seeded home and drives it with
Playwright. It is not part of the PR gates: it tests what was shipped, after
the fact, and exists because of #730, where a status the API could not
serialise emptied Analyses in production while every gate was green.

```sh
./run.sh                                   # walk :develop on this machine
IMAGE=ghcr.io/pegasus-isi/studio-webapp:main ./run.sh
KEEP=1 ./run.sh                            # leave the Studio up to look around
./daily.sh                                 # :develop and :main, dated reports, file issues
```

Needs docker and python3. Node is optional: without `npx`, Playwright runs from
its own image (`PLAYWRIGHT_DOCKER=1` forces that). **Run it on amd64.** Under
emulation on Apple Silicon `opencode` dies in QEMU, the chat checks fail, and
each crash used to leave a 10 GB core in the home (`run.sh` now turns cores
off).

## What it does

| File | Role |
|---|---|
| `seed_home.py` | Writes a home with one project per run outcome (succeeded, failed, removed) and one never run. Stdlib only. |
| `run.sh` | Seeds, starts the image through `../local-test-instance.sh`, waits for it, runs Playwright, saves the container log, stops it. |
| `tests/guard.ts` | Applied to every test: fails on a 5xx from Studio or an uncaught page exception; records 4xx and console errors without failing. `expectNotBroken()` fails on wording a user reads as broken. |
| `tests/walk.spec.ts` | The walk itself. |
| `summarize.py` | `report/results.json` → `report/summary.md`, failures first. |
| `daily.sh` | Walks each image, keeps `../reports/<date>/<tag>/`, and calls `file_issue.py`. |
| `file_issue.py` | One open GitHub issue per failing image; a later failing walk comments on it, the first passing walk closes it. Needs a token, does nothing without one. |

## Keeping it honest

- **A new run status goes into `seed_home.py` the day the scanner learns it.**
  The walk only covers the outcomes it seeds.
- The seeded records are raw stampede rows: step exit codes are wait statuses
  (256 is "exited with 1").
- The walk's container has no HTCondor token, so it says nothing about a run
  that is actually queued or running. That needs a live tier against a pool.
- `expectNotBroken()` matches Studio's own failed-load wording. "Something went
  wrong" is deliberately not in it: it is the heading of a failed run's card.

## The scheduled run

`daily.sh` from cron on an amd64 host with docker:

```
17 11 * * *  $HOME/studio-walk/walk/daily.sh >> $HOME/studio-walk/daily.log 2>&1
```

Reports land in `reports/<date>/summary.md` beside the checkout
(`reports/latest` points at the newest) and are kept 30 days. To have failures
filed as issues, put a fine-grained token with Issues read/write on this
repository in `~/studio-walk/.github-token`, mode 0600.
