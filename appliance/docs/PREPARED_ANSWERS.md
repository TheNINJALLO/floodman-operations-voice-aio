# Common caller questions

The approved document `knowledge/02-common-service-questions.md` contains 45
short answers, caller phrasings and service-specific follow-ups. The running
copy lives under `DATA_DIR/knowledge` and can be edited in the existing
Knowledge area. Avery can answer these questions immediately during a call
and leave any pending contact or confirmation step in place.

Each section is YAML beneath a Markdown `##` heading. `questions` lists complete
caller phrasings. `followups` lists wording that needs the recent service topic,
such as "How does it work?". `answer` is the spoken reply. `source` identifies
an approved fact document, and `source_sha256` binds the reply to its reviewed
body. The digest uses SHA-256 of UTF-8 body text with whitespace collapsed.
Source documents must remain approved and unchanged. Any substantive edit
disables affected prepared replies until the replies and digest are reviewed.
Do not update a digest merely to silence a stale-source warning.

The matcher removes social introductions and supports a few harmless spelling
variants. A whole service name in a simple question can use its reviewed
“How does it work?” answer. Negation, prices and safety questions do not
match that shortcut. Regional answers come from the approved service-area
document. Town lookups use the live city list and leave property eligibility
unchanged. Callers can ask to hear the previous answer again.

For more detailed questions, Avery sends relevant approved facts to the
selected model. Grok account replies can use two short sentences to explain
what Floodman checks and why. If a process answer times out, Avery can use
the approved description of the named service. When a service name is unclear,
Avery asks for a description of the problem. Prepared catalog bodies are
excluded from ordinary fact retrieval.

The existing Knowledge approval switch disables a whole bank. Source withdrawal
also disables its replies. Invalid entries fail open to the existing answer
path. New source files, drafts and learned
observations do not silently add approved replies. Review is still required.

For an existing installation, back up data and add only the new catalog to
`DATA_DIR/knowledge` before starting the new image. Verify its source hashes
against the installed approved documents. Preserve all existing knowledge
edits and keep the knowledge directory in place. Fresh installations receive the
catalog in the normal knowledge template. Deleting or unapproving the runtime
catalog is respected across restarts.

Deterministic emergency routing and protected decisions run before answers.
No consent, suppression, DNC, quiet-hour, verification, routing or billing
decision is made by a prepared reply. Per-call diagnostics record the matched
FAQ ID without copying caller text. Tests cover every caller phrasing, topic
switches, later intake stages, ambiguous wording, source edits, approval and
the existing emergency route.
