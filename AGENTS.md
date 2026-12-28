# Project rules — Arrow / LoOper

## Validation scope

Test only what you modified in the current session and what strictly
concerns those modifications. Do NOT run the whole app's test suite (or
broad `-k` sweeps) unless explicitly asked. Prefer the targeted test
files/commands that cover the changed code; widen only on a concrete
reason (e.g. a shared dependency of the change).

## Committing shipped work

Right after a set of modifications is ready to ship, commit it with a
comprehensive commit message and description so all modifications are
tracked through git. Stage only the files belonging to that set (plus
their dependency closure needed for the commit to be coherent); leave
unrelated in-progress work uncommitted. Follow the personal commit-message
style: short imperative subject (<= 50 chars), body only when it adds
useful information, wrapped at 72 chars.