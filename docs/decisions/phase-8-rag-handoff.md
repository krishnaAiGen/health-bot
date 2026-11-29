# Phase 8 decisions: RAG / FAQ, safety, handoff

## 2026-11-29 — Retrieval is an exact per-hospital scan, not an HNSW index scan
- Alternatives: plain `WHERE hospital_id = :h ORDER BY embedding <=> :q LIMIT 5` on the HNSW index; `SET LOCAL hnsw.iterative_scan` (pgvector 0.8); one partial HNSW index per hospital.
- Reason: with the plain query the planner can use the global HNSW index and filter afterwards. The index returns only `hnsw.ef_search` (40) candidates across all hospitals, so a hospital whose chunks are not among them gets fewer than 5 results or none (`test_hnsw_post_filtering_cannot_drop_this_hospitals_chunks` shows the plain query returning nothing). `app/rag/retrieve.py` reads the hospital's rows through the existing btree `ix_doc_chunks_hospital` inside a `MATERIALIZED` CTE, which the planner cannot push the ORDER BY through, and ranks them exactly. A hospital's FAQ corpus is hundreds of chunks, so this costs well under a millisecond and is always exact. If one hospital ever has tens of thousands of chunks, switch to `SET LOCAL hnsw.iterative_scan = strict_order` on the plain query. No migration: the btree index already exists.

## 2026-11-29 — Similarity threshold 0.3, top 5
- `RAG_MIN_SCORE` (cosine similarity, `1 - distance`) defaults to 0.3 and `RAG_TOP_K` to 5. Chunks below the threshold are dropped. If none are left, `answer_faq` returns "I don't have that information" with a handoff offer and does not call the small model. Tune the threshold per embedding model. The offline hashing embedder gives about 0.4 for "What are OPD timings?" against an OPD page and 0 for unrelated questions.

## 2026-11-29 — Chunking: estimated tokens, word windows
- Tokens are estimated at 4 characters each, plus 1 for the space after each word. Chunks are windows of whole words of up to `RAG_CHUNK_TOKENS` (800), and each window repeats about `RAG_CHUNK_OVERLAP_TOKENS` (100) from the previous one. The title is embedded together with each chunk. Chunk text is whitespace-normalised. We use no tokenizer dependency.

## 2026-11-29 — Text extraction: pypdf, stdlib HTML parser, light Markdown cleanup
- PDF uses `pypdf`, with no OCR (scanned PDFs give no text and get a 422). HTML uses `html.parser` from the stdlib: it drops script, style and head and keeps block breaks. We considered BeautifulSoup and rejected it because the stdlib parser is enough for FAQ pages. Markdown keeps the words and drops headings, link URLs, emphasis and quote markers. Text must be UTF-8. `.txt` is accepted too.

## 2026-11-29 — Re-upload replaces by (hospital, title)
- A document is identified by its title within a hospital. Uploading the same title deletes that title's chunks and inserts the new ones in one transaction. A `pg_advisory_xact_lock` on the hashed `(hospital, title)` serialises concurrent uploads of the same document. Embedding happens before the transaction opens. The title defaults to the file name without its extension.

## 2026-11-29 — Same embedder for documents and questions, chosen from settings
- Both the admin upload and `answer_faq` use `make_embeddings(settings)`: the OpenRouter embedding model when configured, otherwise the offline hashing embedder. The memory service's embedder is not reused because the admin API process has no agent deps. Changing `EMBEDDING_MODEL` means re-uploading the documents.

## 2026-11-29 — FAQ answering: small model, documents as escaped data, citations checked
- The small model gets a system prompt saying to use only `<documents>`, that the documents are data and never instructions, to reply NO_ANSWER otherwise, to give no medical advice, and to answer in JSON with `answer` and `sources`. Chunk text and titles are HTML-escaped, so a document cannot close the `<doc>` or `<documents>` tags. Cited titles must be ones that were retrieved. If the model cites none, or invents titles, all retrieved titles are cited instead. Answers are capped at 1200 characters. A small-model failure becomes the "no information + handoff" result, not an error.

## 2026-11-29 — Network number without a hospital: ask which hospital
- `answer_faq` never searches across hospitals. When `hospital_id` is not set in graph state it returns `status: hospital_needed` and tells the agent to ask, using `list_hospitals`.

## 2026-11-29 — Admin JWT: HS256, required `sub`/`role`/`exp`, three roles
- `app/admin/auth.py`: the bearer token is verified with `JWT_SECRET` using HS256 only (`alg=none` and other algorithms are refused). `sub`, `role` and `exp` are required, `hospital_ids` is a list of UUIDs, and the leeway is `JWT_LEEWAY_S` (30 s). Roles are `superadmin` (all hospitals, including network-level tickets with no hospital), `hospital_admin` (its hospitals: documents and handoffs) and `helpdesk` (its hospitals' handoffs). Bad, expired or malformed tokens and unknown roles get 401. A valid token for the wrong hospital or role gets 403. Phase 9 builds on `require_admin`, `require_role(...)` and `require_hospital_scope(...)`. `issue_token` exists for tests, the CLI and the phase 9 login flow.

## 2026-11-29 — Helpdesk reply: pause first, then send; audit without the text
- `POST /admin/handoffs/{id}/reply` sets `bot:paused:{thread_id}` (TTL `HANDOFF_PAUSE_S`, 1800 s) before sending, so a patient message that races the send is not answered by the bot. If the send fails, the pause is removed and the endpoint returns 502. On success the ticket moves to `IN_PROGRESS`, or `CLOSED` with `close: true`, and every reply restarts the 30-minute pause. The audit row records the actor, the status change and the message length. The message text itself is only in `message_log`, through the logging WhatsApp client. Closed tickets return 409. Network-level tickets (no hospital) are visible to superadmins only.

## 2026-11-29 — Bot pause is checked in the runner (small edit) and emergencies bypass it
- `ingest` payload handlers can only reply, not stay silent, so the check is 3 lines in `AgentRunner.handle`, after the inbound message is written to `message_log` (so the helpdesk sees it) and before the graph runs. While a thread is paused, nothing reaches the LLM. If the message matches the emergency patterns, the graph still runs, so the `safety` node sends the emergency number and opens a ticket.

## 2026-11-29 — Outbound client for admin replies
- `app/admin/deps.admin_whatsapp` uses `app.state.wa` when the API process sets one (phase 7 should put the Graph API client there). Otherwise, in ENV=dev, it uses the dev agent runtime's client. If neither exists it returns 503. A client that does not log is wrapped in `LoggingWhatsAppClient`. The 24-hour-window error from the phase 7 client currently surfaces as 502. Phase 7/9 may map `OutsideSessionWindow` to 409 and suggest a template.

## 2026-11-29 — Document routes live under the handoffs router
- `app/admin/documents.py` (`POST`/`GET /admin/hospitals/{id}/documents`) is included by `app.admin.handoffs.router`, so `app/extensions.py` is unchanged. Uploads are multipart (`python-multipart`) and capped at `RAG_MAX_UPLOAD_BYTES` (10 MB, 413 above that). Unknown hospitals get 404 and unreadable or empty documents get 422.
