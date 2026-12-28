# LangGraph workflow and RAG

## What it does

The LLM writes the Bicep template of each resource, starting from the template reviewed by the
team and from the documentation found by the search. The workflow checks it, previews it with
what-if, waits for a human, then deploys exactly the file that was previewed.

```mermaid
graph LR
  parse --> check --> retrieve --> generate --> validate --> what_if --> confirm --> authorize --> deploy
  parse -- missing info --> clarify --> parse
  validate -- errors --> retrieve
  what_if -- errors --> retrieve
  validate -- 3 failures --> fallback --> validate
  confirm -- new message --> parse
```

| Step | Role | LLM? |
| --- | --- | --- |
| `parse` | message to `Intent` (A1) | yes |
| `clarify` | pause until the user gives the missing information | no |
| `check` | guardrails (A3) | no |
| `retrieve` | find the 5 best passages | embeddings only |
| `generate` | write the Bicep | yes |
| `validate` | compile and apply the policy | no |
| `what_if` | preview by Azure (B3) | no |
| `confirm`, `authorize` | pause for the decision, then check expiry and cost | no |
| `deploy` | start the deployment (B3) | no |

Files: `app/workflow/graph.py` (the graph), `app/workflow/service.py` (link with the API),
`app/generation/` (prompt and validation), `app/rag/` (documents, embeddings, search).

`app/workflow/` replaces the A2 `Orchestrator` in `main.py` and keeps its confirmation rules. The
old class is still there with its tests, and its constants and `apply_defaults` are reused.

## Recovery

- A template rejected by `validate` or by what-if goes back to `retrieve` with the error. The
  search uses the error too, and the LLM receives its previous attempt.
- Only the rejected resource is written again.
- After 3 attempts the reviewed template is used, and the plan carries a warning.
- Account problems (not signed in, quota, name already taken) are not retried: a new template
  would not help.

## RAG

| Choice | Value |
| --- | --- |
| Sources | notes in `app/rag/corpus/` based on the Azure documentation, and the 4 reviewed templates |
| Split | notes by heading, 500 tokens maximum, 50 of overlap, code never cut; templates whole |
| Embeddings | `text-embedding-3-small` (`EMBEDDING_MODEL`) |
| Store | Chroma, on disk in `.chroma/`, cosine distance |
| Search | top 5, limited to the resource type and the general notes |

To add documentation, put a `.md` file in `app/rag/corpus/` with `resource_type` and `source` at
the top. The index is rebuilt when the content or the embedding model changes. The Bicep examples
in the notes are compiled by the tests.

`python -m scripts.evaluate_rag` measures how often the expected passage is found for 20 requests.

## Why a generated template can be trusted enough to preview

1. Features that read files, download modules or read keys are refused before compiling.
2. The template must compile, and type warnings count as errors.
3. Parameters, names, locations, sizes and identities must be those of the reviewed template.
   Only a short list of child resources can be added.
4. Security settings (HTTPS, TLS 1.2, no public blobs, no FTP, RBAC) cannot be weakened.
5. The compiled result is stored with the plan: what was checked is what is deployed.
6. A human confirms, and can read the Bicep in the plan card.

## Run it

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload      # then open http://127.0.0.1:8000
```

`ASSISTANT_MODE=mock` (default) needs no key and no Azure account: the graph and the search are
real, the LLM and Azure are fake. `ASSISTANT_MODE=live` uses the keys in `.env`, `az login` and
`az bicep install`, and really deploys after confirmation.

## Tests

```bash
pytest                                              # no key, no Azure account
RUN_AZURE_TESTS=1 pytest tests/test_live_azure.py   # real what-if, creates nothing
```

In PowerShell, run `$env:RUN_AZURE_TESTS = "1"` first. `.github/workflows/ci.yml` runs the first
command on every pull request and on every push to `main`. It needs no secret.

## Known limits

- Sessions, plans and deployments are in memory: a restart loses them.
- Key Vault has no child resource allowed, and pipelines are not connected to the chat.
- The corpus is small and written by hand from the documentation, it is not a full copy.
