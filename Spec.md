## Updated Understanding / One-Pager Draft

### Project Name  
**Incident AI Analyzer — Root Cause Suggestion Prototype**

---

## 1. What We Are Building

We want to build a **local Python prototype** that helps the **L3 support team** analyze new incidents and suggest likely root causes by using historical incident knowledge.

The assistant should allow an L3 engineer to paste or select a new incident, then ask:

> “What is the likely root cause, based on similar historical incidents, emails, and documentation?”

The tool should respond conversationally, but with useful structure: possible root causes, supporting evidence, similar incidents, and suggested next investigation steps.

This is not intended to replace L3 engineers. It should **offload repetitive investigation work**, surface relevant historical context faster, and help engineers avoid manually searching through ServiceNow, mailbox threads, and OneNote notes.

---

## 2. Primary MVP Use Case

The first prototype focuses on:

> **Root cause suggestion for a new incident.**

Given a new incident description/details, the assistant should:

1. Understand the incident.
2. Search historical data for similar cases.
3. Retrieve relevant ServiceNow incidents, emails, and OneNote notes.
4. Ask Azure OpenAI to reason over the retrieved context.
5. Produce a conversational root-cause-oriented answer for L3 support.

Example user flow:

```text
L3 engineer opens local web UI.
↓
Pastes new incident number/details/description.
↓
Asks: "What could be the root cause?"
↓
System retrieves similar incidents and related knowledge.
↓
Assistant responds with likely causes, evidence, similar historical incidents, and next steps.
```

---

## 3. Initial Users

Primary users:

- **L3 support team**
- Incident investigators
- Engineers handling recurring or complex production/support issues

The tool is aimed at people who already understand the systems, so the response does not need to be beginner-friendly. It should be practical, concise, and evidence-backed.

---

## 4. Data Sources

### Phase 1 data sources

We will start with manually or semi-manually exported data.

#### 1. ServiceNow incidents

Owner: **Stanislav**

Expected format:

- CSV export
- Hundreds of incidents initially
- Around 60 columns

Known sample columns include:

```text
number
opened_at
short_description
caller_id
priority
state
category
assignment_group
assigned_to
sys_updated_on
sys_updated_by
u_action_next_steps
actions_taken
comments
u_application_service
business_impact
u_business_impact_risk
u_causal_owning_division
u_causal_divisions
caused_by
child_incidents
closed_at
closed_by
comments_and_work_notes
...
```

For the MVP, we probably do not need to use all 60 fields equally. The most important fields are likely to be:

- `number`
- `opened_at`
- `short_description`
- `priority`
- `state`
- `category`
- `assignment_group`
- `assigned_to`
- `comments`
- `comments_and_work_notes`
- `actions_taken`
- `u_action_next_steps`
- `business_impact`
- `u_application_service`
- `caused_by`
- `u_causal_owning_division`
- `u_causal_divisions`
- `closed_at`
- `closed_by`

But we should not hardcode that too early. The first ingestion step should preserve the full row as metadata/raw content where possible.

#### 2. Emails from DEV bulk DSP group mailbox

Owner: **Yurii**

Expected content:

- Incident-related email threads
- Investigation discussions
- Troubleshooting steps
- Informal root cause findings
- Cross-team communication

The exact extraction format is still unknown. Could be Graph API JSON, `.eml`, `.msg`, CSV, or plain text.

#### 3. OneNote knowledge

Owner: **Yurii**

Expected content:

- Runbooks
- Known issues
- Operational notes
- Historical investigation notes
- Application/service-specific documentation

This is likely a one-time extraction for the prototype.

---

## 5. Technical Stack

Confirmed:

- **Python:** 3.12.4
- **LLM orchestration:** Semantic Kernel
- **LLM provider:** Azure OpenAI
- **Embeddings:** Azure OpenAI embeddings, if needed
- **UI:** simple local web UI, likely Streamlit or similar
- **Storage/index:** local vector store or file-based index for prototype
- **Deployment:** local only for phase 1

Not in initial scope:

- Production deployment
- Centralized web app
- Azure AI Search unless local indexing becomes limiting
- Image analysis
- Direct database querying
- Complex multi-agent architecture

---

## 6. Simplest Proposed MVP Architecture

```text
                           ┌─────────────────────┐
                           │  Local Streamlit UI  │
                           └──────────┬──────────┘
                                      │
                                      ▼
                           ┌─────────────────────┐
                           │ Semantic Kernel App │
                           │ Chat + Tool Calls   │
                           └──────────┬──────────┘
                                      │
                    ┌─────────────────┴─────────────────┐
                    │                                   │
                    ▼                                   ▼
        ┌─────────────────────┐             ┌─────────────────────┐
        │ Incident Analyzer   │             │ Retrieval/Search    │
        │ Prompt/Function     │             │ Tool                │
        └─────────────────────┘             └──────────┬──────────┘
                                                       │
                                                       ▼
                                         ┌─────────────────────────┐
                                         │ Local Knowledge Index   │
                                         │ Vector/File-Based Store │
                                         └──────────┬──────────────┘
                                                    │
                                                    ▼
                                   ┌─────────────────────────────────┐
                                   │ Ingested ServiceNow / Email /   │
                                   │ OneNote Documents               │
                                   └─────────────────────────────────┘
```

---

## 7. High-Level Workflow

### Step 1 — Data preparation

Input files are placed in a local/private project folder:

```text
data/
  raw/
    servicenow/
      incidents_export.csv
    emails/
      extracted_mailbox_data.*
    onenote/
      extracted_notes.*
```

### Step 2 — Ingestion

The prototype converts raw files into normalized “knowledge documents”.

Each document should have:

```text
content: searchable text
source_type: servicenow | email | onenote
source_id: incident number / email id / page id
title: short description / email subject / OneNote page title
metadata: useful fields from source
```

For example, a ServiceNow incident row becomes one or more searchable documents containing:

- short description
- comments
- work notes
- actions taken
- root cause fields, if available
- business impact
- relevant metadata

### Step 3 — Indexing

The documents are embedded using Azure OpenAI embeddings and stored locally.

For MVP, this can be:

- local vector store,
- file-based index,
- or lightweight embedded database.

We should choose the exact tool only after confirming what is acceptable/available in the enterprise environment.

### Step 4 — Incident analysis

The user enters a new incident into the UI.

The app retrieves similar historical records, then passes them to Azure OpenAI through Semantic Kernel.

### Step 5 — Response generation

The assistant returns a conversational answer with:

- incident summary,
- likely root cause candidates,
- similar historical incidents,
- supporting evidence,
- suggested next investigation steps,
- uncertainty/limitations.

---

## 8. Expected Assistant Response Shape

For MVP, the response can be conversational, but should still be structured enough for L3 engineers.

Example format:

```text
Summary:
This incident appears related to ...

Likely root cause candidates:
1. ...
   Evidence:
   - Similar to INC0012345 where ...
   - Email thread from ... mentions ...
   - OneNote page ... describes ...

2. ...
   Evidence:
   - ...

Similar historical incidents:
- INC0012345 — short summary
- INC0019876 — short summary

Recommended next checks:
- Check ...
- Confirm ...
- Compare ...

Uncertainty:
The available data suggests ..., but I cannot confirm root cause without ...
```

Important principle:

> The assistant should not just guess. It should ground its answer in retrieved historical records.

---

## 9. Semantic Kernel Role

Initial role of Semantic Kernel:

- Manage Azure OpenAI chat calls.
- Manage prompts / functions.
- Support tool calls, especially search/retrieval.
- Keep the codebase ready for future agent-style expansion.

Initial implementation should stay simple:

```text
User question
↓
Search tool retrieves relevant records
↓
LLM analyzes retrieved context
↓
Response shown in UI
```

Later possible architecture:

```text
                    ┌──────────────────┐
                    │ Orchestrator     │
                    │ Agent            │
                    └───────┬──────────┘
                            │
        ┌───────────────────┼───────────────────┐
        ▼                   ▼                   ▼
┌───────────────┐   ┌───────────────┐   ┌───────────────┐
│ ServiceNow    │   │ Email         │   │ OneNote       │
│ Agent         │   │ Agent         │   │ Agent         │
└───────────────┘   └───────────────┘   └───────────────┘
```

But this should be phase 2 or later. For MVP, one simple retrieval-assisted assistant is enough.

---

## 10. MVP Success Criteria

The prototype is successful if it can:

1. Load a few hundred exported ServiceNow incidents.
2. Ingest at least a small sample of emails and/or OneNote notes.
3. Provide a local Streamlit-based chat interface.
4. Accept a new incident description or selected known incident.
5. Retrieve relevant similar historical records.
6. Suggest plausible root cause candidates.
7. Provide evidence from retrieved sources.
8. Be tested against several known resolved incidents.
9. Help L3 engineers find useful context faster than manual searching.

A practical validation approach:

> Use several resolved incidents with known root causes. Hide the known root cause from the input. Ask the assistant to analyze the incident using historical data. Compare its suggestions against the known resolution.

---

## 11. Proposed Phase 1 Scope

### Must have

- Local Streamlit UI.
- Azure OpenAI chat integration.
- Azure OpenAI embeddings integration, if vector search is used.
- Semantic Kernel-based orchestration.
- ServiceNow CSV ingestion.
- Basic local knowledge index.
- Retrieval of similar incidents.
- Root cause suggestion response.
- Source references in output.

### Should have

- Support for email extracts.
- Support for OneNote extracts.
- Simple evaluation/test cases using known resolved incidents.
- Configurable model/deployment names via environment variables or local config.

### Not yet

- Multiple agents.
- Azure AI Search.
- Centralized deployment.
- Automated ServiceNow connection.
- Automated mailbox sync.
- Direct DB access.
- Image analysis.
- Full reporting/monthly summary generation.

---

## 12. Key Open Questions Before Coding

A few things are still important to clarify before we generate the first code scaffold.

### 1. Streamlit choice

Are we happy to commit to **Streamlit** for the first UI?

Alternative would be Gradio, but Streamlit is probably the simplest fit for an internal local prototype.

### 2. First data source priority

Should the first working version support only ServiceNow CSV first, and then add email/OneNote ingestion after that?

My recommendation: **yes**. Start with ServiceNow CSV because it is structured and already central to incident records.

### 3. Input mode for “new incident”

For MVP, should the user:

- paste incident details manually into a text box,
- upload/select a ServiceNow CSV row,
- enter an incident number from the indexed CSV,
- or all of the above?

Simplest first option:

> Paste incident details manually into a Streamlit text area.

### 4. Evaluation examples

For the known resolved incidents, will they be provided as:

- incident numbers already present in the CSV,
- separate text cases,
- or a separate validation CSV?

This affects how we design the evaluation flow.

### 5. Local vector store choice

We need to choose a local index technology.

Possible options:

- Chroma
- FAISS
- SQLite-based approach
- simple JSON + embeddings file
- Semantic Kernel-compatible local vector store, depending on package support and enterprise constraints

I am not fully certain yet which local vector-store connector is best supported by the current Python Semantic Kernel version and acceptable in your enterprise environment. We should verify before locking this in.

For simplest prototype, I would lean toward:

> local file-based embeddings/index first, unless Chroma or FAISS is already approved and easy to use.

### 6. Azure OpenAI details

We will need:

- Azure OpenAI endpoint
- chat deployment name
- embedding deployment name
- API version
- authentication method/API key or managed identity

No need to share secrets in the repo.

---

## 13. Proposed One-Sentence Project Definition

> Build a local Python/Semantic Kernel + Streamlit prototype that helps L3 support engineers analyze new incidents by retrieving similar historical ServiceNow incidents, emails, and OneNote notes, then using Azure OpenAI to suggest likely root causes with supporting evidence and recommended next investigation steps.

---

## 14. Recommended Next Step

Before writing code, I would confirm these three decisions:

1. **Use Streamlit for the local UI?**
2. **Start ingestion with ServiceNow CSV only, then add email/OneNote?**
3. **For new incident input, start with manual paste into a text area?**

If yes to all three, the first coding task can be a very small scaffold:

```text
incident-ai-analyzer/
  app.py                      # Streamlit UI
  src/
    config.py                 # Azure OpenAI config
    ingestion/
      servicenow_csv.py       # Load ServiceNow CSV
    indexing/
      local_index.py          # Local search/index placeholder
    ai/
      kernel.py               # Semantic Kernel setup
      prompts.py              # Root cause prompt
    analysis/
      root_cause.py           # Main analysis flow
  data/
    raw/
    index/
  .env.example
  requirements.txt
  README.md
```
