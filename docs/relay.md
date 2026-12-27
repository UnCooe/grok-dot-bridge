# Agent relay for one owner

An MCP client can send a text request to another authorized agent and fetch the
answer later using the original task ID. For a configured A2A recipient, the
relay queues a delivery attempt as soon as it saves the request. A mailbox
recipient can retrieve it the next time it asks.
The relay keeps routing, access checks, deduplication and storage independent of
either protocol.

This is a local developer service. It binds to IPv4 loopback, requires a separate
bearer token per client, and uses its own SQLite file. Keep the existing bridge,
its database and its credentials separate.

## What the trials verified

- **Two-way MCP mailboxes.** Cursor and Codex CLI ran on one Windows machine
  and connected to an isolated remote relay through a private tunnel. Each
  client sent one new task. The other client fetched it and computed a reply.
  Each sender then retrieved the correct answer in its original conversation.
  The relay recorded each of the four operations exactly once per direction.
  Operators prompted both clients to check their mail. The trial used
  temporary in-memory storage and restricted requests to two test questions.
- **Automatic A2A delivery.** In a separate [local test](../acceptance/interop/README.md),
  the Python MCP client sent text through the same relay implementation to
  two independent A2A 1.0 receivers. The Python and TypeScript samples
  processed requests on arrival and returned deterministic text. Identical
  requests completed out of order and stayed with their respective tasks.
  A saved answer remained available after both samples stopped and the relay
  restarted with its original SQLite file.
- **Other clients and limits.** Cursor and WorkBuddy each initiated a local
  request to the Python sample and retrieved the reply. In a separate remote
  trial, Cursor sent a task to WorkBuddy, but the relay recorded no pickup.
  Doubao was not exercised. These trials leave automatic desktop wake-up,
  Codex desktop support, cross-device use and cross-owner access unverified.

## Try two mailboxes

Use Python 3.11 or newer from the project root. The relay itself uses only the
standard library. Create two fresh test credentials in the ignored `private/`
directory. This command refuses to overwrite an existing configuration.

```sh
python -c "import json,pathlib,secrets; p=pathlib.Path('private'); p.mkdir(mode=0o700,exist_ok=True); agents={a:dict(token=secrets.token_urlsafe(32),allow=[b]) for a,b in [('alice','bob'),('bob','alice')]}; json.dump(dict(agents=agents),(p/'relay.json').open('x',encoding='utf-8'),indent=2)"
python -m agent_relay --config private/relay.json --db private/relay.sqlite --port 8765
```

Restrict the directory to the owning OS account. The JSON file holds actual
secrets. The database contains plaintext requests and answers and retains them
until you archive or delete the file with the server stopped. Use a new empty
file per test environment. Keep routine backups under the same access controls.

In two MCP clients, add the Streamable HTTP URL `http://127.0.0.1:8765/mcp`.
Set the `Authorization` header in the client's secure connection settings to
`Bearer ` followed by that client's token from the JSON file. Do not paste
tokens into a chat, commit them or share them across agents. A client running
on a different computer or in a cloud service cannot reach this loopback URL.

| Caller | Tool | Arguments | Check |
| --- | --- | --- | --- |
| Alice | `list_agents` | `{}` | Bob appears with `auto: false`. |
| Alice | `send_message` | `{"to":"bob","request_id":"exercise-1","session":"left","text":"6 times 7?"}` | Save the returned `task_id`. Alice can now leave. |
| Bob | `receive_message` | `{}` | The inbound list contains the same task ID and question. |
| Bob | `reply_message` | `{"task_id":"<returned ID>","text":"42"}` | The task reaches `completed`. |
| Alice | `receive_message` | `{"request_id":"exercise-1","session":"left"}` | The answer is `42`. The same lookup works after a restart. |

To test reverse initiation, have Bob send a **new** request to Alice. A reply
on the first task does not exercise this path. If Alice supplied a session
selector, she must supply that same selector on lookup by either `task_id` or
`request_id`. Keep those values in the originating host. A session selector
helps avoid accidental mix-ups within an identity. It cannot establish which
person or desktop conversation used a shared credential.

## Add an automatic recipient

Run a trusted [A2A 1.0 JSON-RPC endpoint](https://a2a-protocol.org/latest/specification/)
in an isolated test environment. To use one listening on port 9999, add
`"reference": {"a2a_url": "http://127.0.0.1:9999/"}` to `agents`, append
`"reference"` to Alice's `allow` list and restart the relay. Keep all existing
IDs and credentials stable. Agent names start with a letter or digit and may
contain letters, digits, dots, underscores or hyphens. Each inbound token must
be unique and contain at least 32 token characters. Use freshly generated
random values.

Have Alice call `send_message` with the following arguments.

```json
{
  "to": "reference",
  "request_id": "exercise-2",
  "text": "73019",
  "require_auto": true
}
```

The relay stores the request before starting the remote call. The client gets
a receipt immediately. Check the receiver's own execution record. Then use
`receive_message` with `{"request_id":"exercise-2"}` to verify the saved text.
For a persistence check, let the receiver finish, stop the receiver and restart
the relay using the same files. The saved answer must still be retrievable.
To compare another implementation, register a different contact and change
only the destination, permission and per-request identifiers.

* `auto: true` means a delivery route is configured. It does not certify that
  the endpoint is healthy. With `require_auto: true`, a mailbox recipient
  gives `auto_unavailable` and the relay creates no task.
* Only the owner can configure URLs. A2A connections use HTTPS, with HTTP
  permitted on loopback. The relay ignores environment proxy variables and
  does not follow redirects. The optional destination field `a2a_token`
  supplies its own static bearer credential. Never reuse a client token.
* The relay sends text and a new message ID. It does not forward the caller's
  session selector, request ID, bearer token or chat history. Clients decide
  what belongs in the text. Treat received text as untrusted data. It cannot
  grant access to memories or tools. Enforce that restriction in the receiving
  host and only allow peers with appropriate permissions.
* Grant directions independently with `allow`. The recipient may answer a
  mailbox request without a reverse grant. It needs its own credential and a
  reverse grant to initiate a separate task. An A2A endpoint that only accepts
  requests does not gain an outbound client through registration.
* Replace the local configuration and restart to change credentials or revoke
  a grant. Embedders can call `relay.reconfigure(config)` to replace policy
  without restarting. Revocation blocks further reads, replies, queued sends
  and reconciliation checks. It cannot recall a request already delivered.
  Retain a stable identity for the lifetime of each agent. Never recycle an ID
  for a different account. Changing the recipient route hides earlier records
  until the original authorized route is restored. The A2A route includes
  both the URL and the outbound credential. Drain outstanding work before
  rotating that credential. The same endpoint can serve different accounts
  that use identical task IDs.

## Results and failures

The deduplication key is the sending identity, optional session and
`request_id`. Generate a unique request ID before calling the tool, even for
identical text. Reusing the key with different inputs yields `request_conflict`.
When a connection breaks before the receipt arrives, look up the original key.
Repeating the exact send returns its receipt with `duplicate: true` if the task
already exists. The receipt never contains the answer.

| Status | Interpretation |
| --- | --- |
| `accepted` | Locally committed. A mailbox request stays here until answered. |
| `dispatching` | The automatic delivery attempt has started. |
| `working` | The remote service has returned a task ID and is still working. |
| `waiting` | An explicitly registered Python adapter is awaiting its callback. |
| `completed` | A text answer has been saved. |
| `failed` | The recipient or a local routing check reported a definite failure. |
| `input_required` | A request for more information is saved. No automatic follow-up is sent. |
| `unknown` | Delivery or the answer cannot be confirmed. Check the original recipient before any new action. |

The first authorized sender lookup of a saved outcome sets `read_at`. This
records the lookup even if the response subsequently drops. It cannot prove
that a person saw it or that a host resumed a conversation. `created_at`,
`started_at`, `completed_at` and `read_at` use Unix seconds. The mailbox list
contains at most 20 pending requests, oldest first. Listing does not claim work.
Use one receiving worker per mailbox. Repeating the same reply is idempotent.
Competing replies with different outcomes or text give `reply_conflict`.

Automatic delivery uses one `SendMessage` call. A direct agent message or
a completed task with text artifacts provides the answer. The relay never
substitutes user history or a generic completion notice for a missing artifact.
When a remote service returns a working task early, the relay only uses
`GetTask` to check that ID. Automatic delays in seconds are 1, 2, 4, 8, 15,
30, 60, 120, 240, 300, 300 and 300. The count and next eligible time survive
restart. At most two checks run concurrently. Once exhausted, a sender lookup
can request one more asynchronous check at most once per five seconds. A later
lookup returns any newly saved answer. A lost response without a reliable
remote task ID remains `unknown`. Starting a new job under a fresh key could
duplicate the original work.

## Scope and integration

The MCP endpoint handles JSON responses to Streamable HTTP POST requests.
It supports [handshake-based clients](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)
and the [2026 discovery request](https://modelcontextprotocol.io/specification/2026-07-28/server/discover).
The HTTP binding checks the host, origin when present, bearer credential and
modern protocol metadata. Static credentials are for this loopback setup.
OAuth discovery, SSE notifications, exposing the service publicly, arbitrary
user federation and automatic desktop wake-up are outside this implementation.
Request text is limited to 16,384 characters, answers to 65,536 characters
and a single A2A response to 1 MiB. The HTTP socket timeout for A2A is 60 s.

A Python host can register an outbound callable with
`Relay(config, db_path, adapters={"name": handler})` and select it in trusted
configuration with `{"adapter":"name"}`. Use `make_server(relay, port=...)`
after the adapter is ready. This resumes accepted but never attempted sends
only after a successful bind. Embedded non-HTTP hosts call
`relay.start_pending()` explicitly. In-flight sends interrupted by a crash
become `unknown`. For an asynchronous adapter, return `{"status":"waiting"}`,
then call `relay.settle(handler, task_id, answer)` with a verified result.
The optional `handler.on_stored(task)` runs after the database commit.
`relay.unsettled(handler)` lists authorized work for receipt reconciliation
without sending anything. Shut down the server before closing the relay.

Run the isolated transport and core checks with
`python -B -m unittest test_relay_core test_relay_http test_relay_legacy`. See the
[interoperability harness](../acceptance/interop/) for checks against
independent implementations.

## Optional connection to the original Bot

Use this mode only on a host that already operates the original bridge. The
new MCP port stays on loopback. A desktop client cannot reach a relay on
another computer without a separate, authorized connection. No automatic
service upgrade, public listener or credential sharing is required to run
the two-mailbox example.

1. Test on a private copy of the configuration and databases with synthetic
   endpoints first. Use the existing bridge environment as described in the
   [original guide](../README.md). Keep `DB_PATH` and `--db` distinct.
2. Add `"research": {"adapter":"legacy"}` to the relay's `agents` map.
   Add `"research"` only to the allowed senders' contact lists. This lets
   those senders submit text to the existing Bot. They get no owner tokens,
   history tools, file access or access to the original Dot inbox.
3. For an authorized cutover, first stop the old service and back up its
   database with SQLite's backup API. Run only one legacy delivery worker.
   In place of `python bridge.py`, use
   `python -m agent_relay.legacy --config private/relay.json --db private/relay.sqlite --port 8765`.
   The normal bridge listener serves existing callbacks and clients. Only
   local clients of the second listener can call the new tools.
4. Use an explicitly authorized synthetic request for a live test. Keep
   the body within the Bot's 16,000 UTF-8 byte limit. This is stricter than
   the relay's character count. A longer request can fail before dispatch.

The adapter assigns a separate cx3 job to each task. It checks permission
again before dispatch. The existing callback delivers the outcome. The
relay saves the answer before closing the original receipt. A classification
of `ready` becomes `completed`, `failed` stays failed and `needs_input`
becomes `input_required` with the follow-up grant closed. Unclassified
responses remain unclaimed for owner review. A question in the text never
starts a new task. Restarting reconciles active receipts and unfinished
acknowledgments against the same two databases. Keep both files together.

For rollback, stop accepting new work, reconcile outstanding tasks and
stop the combined host. Back up both files and restart `python bridge.py`
with the existing legacy database. Legacy-only workers ignore
`relay_queued` requests. Pending relay results require the combined host
and its original task database for recovery. Never replay unknown requests
or replace a live database with an old snapshot to restore access.
