# Research data inventory

Input for the IRB application for studies that run Pegasus AI Studio in
research mode. It lists what is collected, where it is stored, who can reach
it, and how to export or delete one participant's data. Design and the data
dictionary are in `SPEC.md`, section "Research data".

> **Placeholders.** Anything marked `<PLACEHOLDER: …>` needs a decision by the
> study team and the IRB. The software does not supply consent wording, IRB
> language or retention periods. The full list is at the end.

## 1. When anything is collected

Research data is written only when **both** hold:

1. the container runs with `STUDIO_RESEARCH_MODE=1`, and
2. a consent record with status `granted` exists for the participant in that
   container (`~/.studio/research/consent.json`).

Consent is currently recorded by a **placeholder mechanism**: an operator runs
`python -m services.research consent grant --protocol-version <id>` inside the
container, or the participant's own browser session calls
`POST /api/research/consent` (a grant over HTTP is accepted only from a Studio
page, `Sec-Fetch-Site: same-origin`, so a script or AI tool running in the
container cannot grant on the participant's behalf). `<PLACEHOLDER: the consent form, how it is
presented, and who records the participant's agreement>`.

Withdrawal (`consent withdraw`, or `POST /api/research/consent
{"action":"withdraw"}`) stops writing at once; events still queued in memory
are dropped. Withdrawal does not delete what was already recorded; deletion is
a separate step (section 5).

Without research mode or without consent, Studio's file history (change
tracking v1) keeps working exactly as before. That history is a product
feature for the user and exists whether or not they take part in a study
(section 3.3).

## 2. What is collected

All times are UTC with millisecond precision. Every event carries: an event
id, the study id (`STUDY_ID`), a pseudonymous participant id, a per-process
session id, the event type, who acted (`user`, an AI agent, or `unknown`) and
how that was established, and a JSON payload.

| Source (switch) | Events | Content captured | Not captured |
|---|---|---|---|
| Project files (`files`) | `File.Create/Edit/Delete/Rename`, one per changed file per save; baseline snapshot; restores | A full snapshot of the project's files after every save (a "code state"), as a commit in the shadow repository | Files matching the ignore rules (secrets, environments, run output, files over 10 MiB); files whose content looks like a credential (private keys, cloud and API tokens) |
| Built-in chat (`chat`) | user message, assistant reply, each tool call and its result, approvals/denials, command runs, ratings | Message text (redacted, see §4); tool names and arguments (file bodies reduced to length + hash); command exit status | The system prompt; OpenCode chat content (only that a request was made) |
| Workflows (`workflows`) | generate, build, plan (as `Compile`), submit, cancel, delete, run stages, run status changes | Outcome, duration, short output tail (redacted) | Full run logs, data products |
| Notebook cells (`notebook`) | `Run.Program` per executed cell | Cell id, execution count, notebook path (relative to the project), cell code (redacted), error name/message (redacted), duration | Cell outputs |
| PegasusAI Bot toolbar (`bot`) | request, response, feedback rating | Cell id/type, problem label, provider/model, latency, response text (redacted), cell code (redacted), rating | The username, the notebook context and the cell outputs sent to the bot |
| Editor activity (`STUDIO_RESEARCH_EDITOR_EVENTS=1`, **off by default**) | open/close/focus/change counts | Counts and sizes only (characters added/removed, lines) | Keystrokes, text |
| Terminal commands (`STUDIO_RESEARCH_TERMINAL_EVENTS=1`, **off by default**) | one event per command line | The command line (redacted, ≤ 1 KiB) | Command output |

`STUDIO_RESEARCH_CAPTURE_TEXT=0` replaces all chat and bot text with its
length and SHA-256 hash.

**Not collected by Studio at all:** names, email addresses, IP addresses,
browser or device details, keystroke timing, screen content.

### Data held elsewhere

When the deployment routes chat through the PegasusAI Bot Server
(`PEGASUS_BOT_CHAT_ROUTE=1`), the Bot Server stores its own records in MongoDB
(`research_db`: `chat`, `cellbutton`, `feedback`), including the **raw
username**, full prompts and responses, and cell source code. That store is
outside Studio and outside this inventory's controls; it is joined to Studio's
export only by request id, and only the fields listed in §6 are carried over.
`<PLACEHOLDER: retention and access rules for the Bot Server's MongoDB>`.

## 3. Where it is stored

Everything is on the participant's container home volume (in the local
deployment, `./studio-home/` on the Docker host).

| What | Path (inside the container) | Format | Permissions |
|---|---|---|---|
| Event log | `~/.studio/research/events.db` | SQLite, one append-only `events` table (updates and deletes are refused by triggers) | file 0600, directory 0700 |
| Consent record | `~/.studio/research/consent.json` | JSON: status, protocol version, time, pseudonymous id | 0600 |
| Salt for the participant id (if `STUDY_SALT` is not set) | `~/.studio/research/salt` | random bytes | 0600 |
| Export key (if `STUDY_EXPORT_KEY` is not set) | `~/.studio/research/export.key` | random bytes | 0600 |
| Code states (file history) | `~/.studio/history/<project>.git` | bare git repositories | 0700 |
| File-history index | `~/.studio/studio.db`, table `file_changes` | SQLite | user's own |
| Exports | `~/.studio/research/exports/<stamp>/` | ProgSnap2-style CSV + folders | 0700 |

### 3.3 The file history is also a product feature

The shadow repositories under `~/.studio/history` are change tracking v1: they
exist for every user with tracking on, research or not, so the user can see
and restore earlier versions. In research mode the same repositories hold the
code states the event log points to, saved more often (one per save instead of
one per burst of saves).

## 4. Identity and redaction

- **Participant id.** `p_` + the first 16 hex digits of
  HMAC-SHA256(salt, raw id), where the raw id is `STUDY_PARTICIPANT_ID`, or
  `JUPYTERHUB_USER` if that is not set. The salt is `STUDY_SALT` (shared by
  the study, so one person's containers map to one id) or a random per-container
  file. The raw id is never written to the event log. Use an enrolment code
  for `STUDY_PARTICIPANT_ID`, not a name or email: it is visible to anyone who
  can inspect the container's configuration.
- **On export** the participant, project, request and conversation ids are
  re-keyed again with the export key, so the exported ids differ from the ones
  in `events.db`.
- **Redaction**, applied to every text field before it is stored and again at
  export: private-key blocks, cloud and API tokens (AWS, GitHub, OpenAI,
  Anthropic, Slack, Google, JWTs, bearer tokens), `password=`-style
  assignments (quoted, or unquoted when the value has a letter and a digit),
  `--token VALUE`-style command-line flags, Studio's own secrets (study salt,
  export key, internal and session secrets, research tokens, the OpenCode
  password) wherever they appear, credentials in URLs, email addresses, IP addresses, absolute
  home-directory paths (replaced by `~`) and the raw participant id or
  username (replaced by `<user>`, in any capitalisation, also in stored file
  paths). Fields named like secrets (`api_key`,
  `password`, `authorization`, …) are dropped. Text fields are capped at
  64 KiB.
- **Code states** are exported with the same redaction applied to text files
  (line structure preserved), and an export is refused (exit code 3) if a
  final scan still finds a raw identifier, the home path, an email address or a
  secret pattern; a refused export is left at `<out>.partial`, never at
  `<out>`. Project folder names are replaced by their pseudonym everywhere in
  the exported text, not only in the `ProjectID` column.
- **Residual risks.** Redaction is pattern-based: a name typed into code, a
  chat message or a file name that is not the participant's own username is
  not recognised. Project folder names are stored as typed (they are
  pseudonymised only at export). `<PLACEHOLDER: whether the study needs manual
  review of exports before release>`.

## 5. Who can access it

- **The participant**, through their own Studio session: `GET
  /api/research/status` and `GET /api/research/events` (their own events only),
  and the file history in the UI.
- **Anyone or anything running as the container's user**, including the AI
  agents' shell commands, can read the files above. Studio has no internal
  access boundary between the user and processes they start.
- **Operators with access to the host or the home volume** (the Docker host in
  the local deployment; the cluster's storage admins elsewhere).
- **Exports** are produced only from inside the container (the CLI, or the
  loopback-only, token-protected `POST /api/research/export`); they are not
  reachable through the web proxy.
- `<PLACEHOLDER: named roles on the study team who may receive exports, where
  exports are kept, and for how long>`.

## 6. Export

Inside the container (or `docker exec <container> …` from the host):

```sh
cd /opt/studio-api
python3 -m services.research export --out ~/.studio/research/exports/<name> \
    [--bot-jsonl FILE ...] [--include-provenance] [--no-text]
```

Output (ProgSnap2 v6 layout): `MainTable.csv` (one row per event),
`DatasetMetadata.csv`, `README.txt` (documents every custom column),
`CodeStates/<id>/…` (the project files at each code state, redacted),
optionally `LinkTables/X-Request.csv` and `Resources/X-BotRounds.csv` (Bot
Server records joined by request id: model, tokens, latency, timestamps,
response text; never the username, prompt, cell source or outputs) and
`X-Provenance/` (which actor last wrote each line of the final files).

`Src_PegasusAI_Hackathon_Deployment/scripts/research_demo.sh` runs a full
session and export.

## 7. Deleting one participant's data

1. Withdraw consent so nothing new is written:
   `python3 -m services.research consent withdraw`.
2. Delete their events:
   `python3 -m services.research delete --participant self --reason request --yes`
   (`--participant p_…` for a specific id in a shared log). This is the only
   operation that removes rows from the append-only table; it records the
   deletion (count, time, reason, pseudonymous id; no content) in a separate
   `deletions` table and vacuums the database so the bytes leave the file.
   `--include-exports` also removes exports under `~/.studio/research/exports`.
3. Delete their code states: `DELETE
   /api/history/<project>?confirm=<project>` per project, or remove
   `~/.studio/history/`. This also removes the user's own file history (a
   product feature), so agree it with them.
4. Remove copies made outside the container (exports already handed out, the
   Bot Server's MongoDB records for their username):
   `<PLACEHOLDER: procedure and owner>`.

Deleting the whole container home volume removes everything Studio holds.

## 8. Retention

`<PLACEHOLDER: retention period for events.db, code states and exports, and
who performs deletion at the end of the study>`. The software deletes nothing
on a schedule.

## Placeholders needing a decision

1. Consent form wording, presentation, and who records agreement (§1).
2. IRB protocol id stored with each consent record (`--protocol-version`).
3. Study id (`STUDY_ID`).
4. Retention period and end-of-study deletion owner (§8).
5. Roles allowed to receive exports, storage location and lifetime (§5).
6. Whether exports get manual review before release (§4).
7. Retention and access for the Bot Server's MongoDB (§2).
8. Procedure for deleting copies outside the container (§7).
9. Dataset contact name and email in the export's `README.txt`.
