# Project rules — Arrow / LoOper

## Validation scope

Test only what you modified in the current session and what strictly
concerns those modifications. Do NOT run the whole app's test suite (or
broad `-k` sweeps) unless explicitly asked. Prefer the targeted test
files/commands that cover the changed code; widen only on a concrete
reason (e.g. a shared dependency of the change).

## groundcontrol sync — sleep the agent model first

`groundcontrol sync` / indexing takes a huge portion of the resources and
has to coexist with the basalt Qwen4 model — the agent's OWN model — which
is started from a separate terminal. Before running `groundcontrol sync`
(or any heavy groundcontrol indexing), unload the agent model by sending
the string " -sleep " to the agent's AI endpoint:

    curl -s http://127.0.0.1:8080/v1/chat/completions \
      -H "Content-Type: application/json" \
      -d "{\"model\": \"Qwen4-35B-A3B\", \"messages\": [{\"role\": \"user\", \"content\": \" -sleep \"}]}"

This endpoint (http://127.0.0.1:8080/v1, Qwen4-35B-A3B, owned_by basalt)
is the agent's own model server — NOT the LoOper app's endpoint. The
server unloads the model and stays asleep until the user wakes it, which
frees RAM/GPU for the index. Because the model disappears mid-turn, finish
all reasoning, file writes and commits BEFORE sending " -sleep ", then run
the sync from the terminal; the conversation resumes when the user wakes
the model.

Observed (2026-12-28 test): the server answers " -sleep " with HTTP 200 and
"the model is asleep: its engine is unloaded and its VRAM and RAM are free.
send any message to load it again" — /v1/models then shows status
"unloaded", and ANY subsequent request (including the agent's own next
reasoning step) auto-reloads the engine, so the turn continues without a
manual wake.  Chain sleep + sync in ONE terminal command so the sync runs
while the engine is down even if the turn cannot reason in between.

## Committing shipped work

Right after a set of modifications is ready to ship, commit it with a
comprehensive commit message and description so all modifications are
tracked through git. Stage only the files belonging to that set (plus
their dependency closure needed for the commit to be coherent); leave
unrelated in-progress work uncommitted. Follow the personal commit-message
style: short imperative subject (<= 50 chars), body only when it adds
useful information, wrapped at 72 chars.