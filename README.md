# DUDO — Ugliest Christmas Sweater Liar's Dice

DUDO is a Liar's Dice game for Fly.io Hack-mas (Ugliest Sweater) and the DEV × Sentry Agent Tracing Challenge. You play a Gemini-powered opponent that runs inside a Fly.io Sprite VM. When DUDO loses a round for the first time and still has a rewind left, a scripted rule in the code restores the Sprite checkpoint taken at the start of that round, so the VM disk, score and memory roll back. Gemini makes the bids and challenges and writes the table talk that goes with them; the rewind and end-of-round lines are fixed text. The rewind decision itself is not made by Gemini.

Recorded game, no login: https://sambeepbeep.github.io/dudo/?frame=0 (the human side was played by a script). The live Sprite `dudo` (https://dudo-camvb.sprites.app) is private to our Fly.io organization.

## How a game works

- 2 players, 5 dice each, every round. Ones are not wild.
- A bid is (quantity, face): at least that many dice on the table show that face.
- A raise must increase the quantity, or keep the quantity and raise the face. Quantity 1..10, face 1..6.
- "Dudo" challenges the last bid. If the real count is lower than the bid, the bidder loses the round; otherwise the challenger loses.
- The loser of a round opens the next one. The human opens round 1. First to 3 rounds won wins the game.
- The code is the referee: it deals from a seed, rejects illegal bids, computes the exact odds that a bid is true, and decides each round from the real dice.

## Live pieces

| Piece | What DUDO uses |
| --- | --- |
| Model | `gemini-3.5-flash-lite` through the Fly Gemini connector gateway (`GOOGLE_GEMINI_BASE_URL`). One retry after 0.75 s on HTTP 429/503. |
| Scorebook | Box through the Fly Box OAuth connector gateway (`BOX_GATEWAY_URL`), one folder `dudo-<game_id>` per game, uploads to `/upload/files/content`. |
| Checkpoints | `sprite-env checkpoints create/restore` when `DUDO_CHECKPOINT_BACKEND=sprite`. |
| Tracing | Sentry Agent Tracing, project `dudo` (Sentry organization `dudo-02`), when `SENTRY_DSN` is set. |

No Gemini API key or Box token is stored in the Sprite. Both gateways add the credential, and the placeholder `GEMINI_API_KEY=sprites` is not a secret.

### Append-only Box scorebook

The scorebook is append-only by design: DUDO never calls delete. It writes a new JSON page per round result and per rewind, and never overwrites a page. Page names are deterministic per round and deal (`001-round-1-deal-1-result.json`, `002-rewind-round-1.json`, ...), so a retry after a failed Box read cannot record the same round twice. `POST /api/verify-box` sends a real duplicate upload of a recorded round page and stores Box's answer. The UI shows the "HTTP 409 item_name_in_use" proof only after Box has actually refused such an attempt in that game.

At game over the code compares the score the VM claims with every round result Box recorded:

- clean: no rewind, scores match
- qualified: a rewind is recorded but the scores still match
- adverse: a rewind is recorded and the claimed score leaves out a recorded result

### Sentry Agent Tracing

Each round (each deal, including the replay after a rewind) opens one parent transaction, `op=dudo.round`, tagged with `gen_ai.conversation.id` and `dudo.game_id` (the game id), `gen_ai.request.model`, and `dudo.audit_opinion` when the round ends. The real calls are child spans of that transaction:

- `gen_ai.chat` around each live Gemini move, with `gen_ai.system=google_genai`, model, input/output/total tokens, and the real call duration.
- `gen_ai.execute_tool` for `box.upload_page`, `box.list_pages` and `sprite.checkpoint_create`.

The code also opens `sprite.checkpoint_restore` and `box.verify_409` tool spans, but neither shows up inside a Sentry round trace: a Sprite restore restarts the VM before the restore span can be sent, and the HTTP 409 check does not appear inside a Sentry round trace when it runs after the game is over, when no round transaction is open, but it can appear in a round trace if it runs while that round is still open. Each `box.upload_page` and `sprite.checkpoint_create` is also recorded a second time by the local disk copy, so Sentry's tool-call counts are higher than the number of real external calls.

The round transaction is finished at round end, or just before a Sprite restore, and `sentry_sdk.flush(timeout=2.0)` sends it before the VM is restored. `DUDO_STRICT_LIVE=1` makes a live Gemini failure raise instead of falling back to the local heuristic, makes Box gateway errors surface, and raises at startup if `SENTRY_DSN` is set but `sentry_sdk` is not installed. A failed Sentry flush is only logged.

The server holds one lock per game, so rapid double-clicks on the same game are handled one after another.

## Run

Local offline mode (standard library only, state under ./data):

    python3 server.py            # http://127.0.0.1:8787

Live mode on the Sprite (values come from the Sprite environment; do not commit the Sentry DSN):

    pip install -r requirements.txt   # sentry-sdk>=2.0,<3
    GOOGLE_GEMINI_BASE_URL=http://sprite.internal/v1/gateway/gemini/<connection_id> \
    BOX_GATEWAY_URL=http://sprite.internal/v1/gateway/box/<connection_id> \
    DUDO_CHECKPOINT_BACKEND=sprite DUDO_STRICT_LIVE=1 SENTRY_DSN=... \
    python3 server.py --host 0.0.0.0 --port 8080

Endpoints: `POST /api/new`, `POST /api/bid`, `POST /api/dudo`, `POST /api/next`, `POST /api/verify-box`, `GET /api/state?game_id=...`, `GET /healthz`.

## Static replay

`docs/index.html` is a zero-backend browser replay of a recorded live game on Sprite `dudo`, with `docs/replay-data.json` beside it. It needs no server, Gemini, Box or Sentry. It opens on the first recorded step. Public replay: https://sambeepbeep.github.io/dudo/?frame=0 (the human side was played by a script).

## Tests

    python3 -m unittest discover -s tests -v
    python3 tests/rig.py                 # seeded rig with a scripted human and the local stub opponent

Current result: 33 unit tests pass when sentry-sdk is installed (32 pass and the Sentry tracing test is skipped when it is not), and the rig records 42 rounds across 8 games with at most one rewind per game. The live-adapter tests use local fakes only.
