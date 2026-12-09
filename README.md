# Incident AI Analyzer

Local Python prototype: an L3 investigation assistant for DataScope Plus incidents. Retrieves historical evidence from an indexed knowledge base (ServiceNow incidents, email threads, OneNote runbooks) and produces grounded root cause suggestions with cited evidence.

## Prerequisites

- Python 3.12+
- Azure OpenAI access (endpoint, API key, deployment names)

## Setup

```powershell
# Run the setup script (creates venv, installs dependencies)
.\setup.ps1

# Copy and fill in environment variables
Copy-Item .env.example .env
# Edit .env with your Azure OpenAI credentials
```

Required `.env` values for the episodic KB flow:

- `AZURE_OPENAI_ENDPOINT`
- `AZURE_OPENAI_API_KEY`
- `AZURE_OPENAI_CHAT_DEPLOYMENT` (e.g. `gpt-4o`)
- `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` — must return 1536-dim vectors
  (`text-embedding-ada-002`, or `text-embedding-3-*` with `dimensions=1536`)

## Episodic Knowledge Base (Slice 1)

The Slice-1 flow reads email + ServiceNow exports, extracts episodes / symptoms /
causes / fixes via Azure OpenAI, and stores them in `data/kb.sqlite3` (SQLite +
sqlite-vec). Queries retrieve similar past symptoms and return a grounded answer
with INC citations — or abstain when no evidence clears the similarity threshold.

```powershell
.venv\Scripts\Activate.ps1

# 1. Build the KB from data/export_emails/*.json + data/export_servicenow/*.csv
python script_build_kb.py

# 2. Ask a question against the KB
python script_query_kb.py "why is the FPC report empty for client X?"
```

`script_build_kb.py` is idempotent per message `content_hash`, so re-running it will
not create duplicate messages. Building is the slow step (Azure embedding batches +
one extraction call per incident).

## Run the Inbox Watcher

Processes `.msg`/`.eml` files dropped into the watched folder and writes a
Teams-ready HTML answer per message.

```powershell
.venv\Scripts\Activate.ps1
run_inbox_app.cmd
```

## L3 feedback

Every Inbox answer cites its evidence with labels (`[F1]` a fix, `[D1]` a documentation fact)
and ends with an **Answer ID** (`<ticket>_<YYYYMMDD-HHMMSS>`, the Outbox file stem). Inbox stores
what it posted and the evidence behind each label in `data/feedback.db` (`FEEDBACK_DB`); a failing
write is logged and never stops the answer going out. Feedback is measured only: it never
changes the KB, ranking or a prompt.

**Reply format** (in the Teams thread of the answer): the first word is the verdict,
`Correct`, `Partial`, `Wrong`, `Useless` or `Missed`; then any comment. Optional marks per label,
`F2 helped`, `F1 stale`, `D1 not relevant`, and corrections `system=DSEI`, `app=COX`.

**`INC_Feedback` contract** (`INBOX_FEEDBACK_SUBDIR`, under `INBOX_BASE_DIR`): Power Automate
writes one UTF-8 JSON file per reply event. Each poll, before incidents, Inbox imports settled
files into `data/feedback.db` and moves them to `archive/`; a file that breaks the contract goes
to `error/`; a database error leaves it for the next poll.

```json
{
  "schema": 1,
  "event": "created",
  "reply_id": "1729500000000",
  "parent_message_id": "1729490000000",
  "parent_text": "<h2>Ticket number: INC0012345</h2> … <p>Answer ID: INC0012345_20261021-091200</p>",
  "author_upn": "jane.doe@company.com",
  "author_name": "Jane Doe",
  "created_at": "2026-10-21T09:30:00Z",
  "modified_at": null,
  "text": "<p>Partial. F2 helped, F1 stale</p>"
}
```

Required: `schema` (must be `1`), `reply_id`, `parent_text` (the Answer ID is read from its
footer), `author_upn`, `created_at`, `text` (may be `""` for `deleted`). Optional: `event`
(`created` default, `edited`, `deleted`), `parent_message_id`, `author_name`, `modified_at`
(used as the reply time when present).

## Run Ingestion

```powershell
# TODO: ingestion CLI not yet implemented
```

## View Token/Cost Usage

Every Azure OpenAI call (chat, inbox, embeddings) is logged to `data/usage.db`.

```powershell
python script_usage_report.py            # all time
python script_usage_report.py --today
python script_usage_report.py --month     # since the 1st of this month
python script_usage_report.py --year      # since Jan 1st this year
python script_usage_report.py --days 7    # last 7 days
```

To clear recorded stats, delete `data/usage.db` (recreated automatically on next call).

New model deployments must be priced in `src/incident_analyzer/usage/pricing.py`
(`_PRICES` dict) — an unpriced model still logs tokens but is called out separately
in the report instead of being silently costed as `$0`.

## Run Tests

```powershell
pytest
```

## Lint & Format

```powershell
ruff check src/ tests/
ruff format src/ tests/
```

## Project Structure

```
src/incident_analyzer/
├── config.py          # Settings (pydantic-settings, reads .env)
├── ingestion/         # Data source adapters (ServiceNow, Email, OneNote)
├── index/             # Episodic knowledge store (SQLite + sqlite-vec)
├── agent/             # Grounded answer builder (markdown / HTML)
├── inbox/             # Folder watcher that answers dropped emails
└── usage/             # Azure OpenAI token/cost tracking
```

## Architecture

Four modules with strict dependency boundaries:

```
ui → agent → index ← ingestion
```

- **ingestion**: Transforms raw exports into `Message`s behind the `Ingestor` protocol
- **index**: Builds and retrieves the episodic knowledge base via `EpisodicStore`
- **agent**: Grounded answer builder that cites retrieved evidence
- **inbox**: Folder watcher that turns dropped emails into grounded answers
* [Automatically close issues from merge requests](https://docs.gitlab.com/user/project/issues/managing_issues/#closing-issues-automatically)
* [Enable merge request approvals](https://docs.gitlab.com/user/project/merge_requests/approvals/)
* [Set auto-merge](https://docs.gitlab.com/user/project/merge_requests/auto_merge/)

## Test and Deploy

Use the built-in continuous integration in GitLab.

* [Get started with GitLab CI/CD](https://docs.gitlab.com/ci/quick_start/)
* [Analyze your code for known vulnerabilities with Static Application Security Testing (SAST)](https://docs.gitlab.com/user/application_security/sast/)
* [Deploy to Kubernetes, Amazon EC2, or Amazon ECS using Auto Deploy](https://docs.gitlab.com/topics/autodevops/requirements/)
* [Use pull-based deployments for improved Kubernetes management](https://docs.gitlab.com/user/clusters/agent/)
* [Set up protected environments](https://docs.gitlab.com/ci/environments/protected_environments/)

***

# Editing this README

When you're ready to make this README your own, just edit this file and use the handy template below (or feel free to structure it however you want - this is just a starting point!). Thanks to [makeareadme.com](https://www.makeareadme.com/) for this template.

## Suggestions for a good README

Every project is different, so consider which of these sections apply to yours. The sections used in the template are suggestions for most open source projects. Also keep in mind that while a README can be too long and detailed, too long is better than too short. If you think your README is too long, consider utilizing another form of documentation rather than cutting out information.

## Name
Choose a self-explaining name for your project.

## Description
Let people know what your project can do specifically. Provide context and add a link to any reference visitors might be unfamiliar with. A list of Features or a Background subsection can also be added here. If there are alternatives to your project, this is a good place to list differentiating factors.

## Badges
On some READMEs, you may see small images that convey metadata, such as whether or not all the tests are passing for the project. You can use Shields to add some to your README. Many services also have instructions for adding a badge.

## Visuals
Depending on what you are making, it can be a good idea to include screenshots or even a video (you'll frequently see GIFs rather than actual videos). Tools like ttygif can help, but check out Asciinema for a more sophisticated method.

## Installation
Within a particular ecosystem, there may be a common way of installing things, such as using Yarn, NuGet, or Homebrew. However, consider the possibility that whoever is reading your README is a novice and would like more guidance. Listing specific steps helps remove ambiguity and gets people to using your project as quickly as possible. If it only runs in a specific context like a particular programming language version or operating system or has dependencies that have to be installed manually, also add a Requirements subsection.

## Usage
Use examples liberally, and show the expected output if you can. It's helpful to have inline the smallest example of usage that you can demonstrate, while providing links to more sophisticated examples if they are too long to reasonably include in the README.

## Support
Tell people where they can go to for help. It can be any combination of an issue tracker, a chat room, an email address, etc.

## Roadmap
If you have ideas for releases in the future, it is a good idea to list them in the README.

## Contributing
State if you are open to contributions and what your requirements are for accepting them.

For people who want to make changes to your project, it's helpful to have some documentation on how to get started. Perhaps there is a script that they should run or some environment variables that they need to set. Make these steps explicit. These instructions could also be useful to your future self.

You can also document commands to lint the code or run tests. These steps help to ensure high code quality and reduce the likelihood that the changes inadvertently break something. Having instructions for running tests is especially helpful if it requires external setup, such as starting a Selenium server for testing in a browser.

## Authors and acknowledgment
Show your appreciation to those who have contributed to the project.

## License
For open source projects, say how it is licensed.

## Project status
If you have run out of energy or time for your project, put a note at the top of the README saying that development has slowed down or stopped completely. Someone may choose to fork your project or volunteer to step in as a maintainer or owner, allowing your project to keep going. You can also make an explicit request for maintainers.
