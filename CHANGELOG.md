# Changelog

This file starts at 0.3.1. For 0.3.0 and earlier, see the
[tags](https://github.com/PujaSridhar/agent-blackbox/tags).

## 0.3.1 — 2026-12-07

### Costs

* **OpenAI rates ship, so a Codex run is costed.** Twenty models, read from
  [OpenAI's published pricing](https://developers.openai.com/api/docs/pricing)
  on 2026-12-07: the Codex model, and the GPT-5 and GPT-6 families. Before
  this, Codex was a first-class adapter whose runs all reported `$0.00`,
  because the price table held Anthropic's models and nothing else.

  The two vendors bill caching differently and the entries say so. Anthropic
  charges to *write* to the cache, above the input rate, and charges more for
  a 1-hour entry than a 5-minute one. OpenAI publishes a cached-input rate
  and no write charge at all, so its entries carry a cache-write rate equal
  to their input rate rather than inheriting Anthropic's 1.25×/2.0×
  multipliers. Every shipped rate is pinned by a test against the published
  figure.

  `-pro` tiers are left out on purpose: they publish input and output but no
  cached-input rate, and filling that in from a convention that may not hold
  would be a guess. They report as unpriced, which is the honest answer.

* **One rate per model, so OpenAI long-context turns are priced low.** OpenAI
  bills a prompt over 272K input tokens at roughly twice its short-context
  rate; the table holds the short-context figure. A run that routinely
  exceeds that window costs more than this reports.

* **Runtime `--prices` overrides no longer leak into the next analysis.**
  `OVERRIDES` is module state and was installed only when non-empty, so one
  analysis with `--prices` silently repriced every analysis after it in the
  same process. This never showed up while no OpenAI model had a shipped
  rate, because the override replaced nothing.

* **The findings column distinguishes waste from context.** A dollar figure
  beside a finding read as money thrown away, including beside findings that
  are not waste — a stall is wall-clock, not spend, and a repeat the tool
  invites by design is bookkeeping. Those now carry a `*` and a footnote, and
  one predicate decides both the mark and the total, so the two cannot drift.

### Reports

* **Project labels are resolved against the disk instead of guessed.** The
  encoding a vendor writes for a working directory replaces every
  non-alphanumeric character with `-`, which is not invertible: `-Users-me-my
  project` could be `my project` or `my/project`. Labels are now resolved by
  walking the filesystem, preferring a whole component that matches over the
  same text split across two directories, and fall back to the old lossy
  guess only when the directory is gone. A recorded working directory is also
  found when it appears later than the sixth line of a trace, which it does.

### Install and CLI

* **`duckdb` is an optional extra.** The report, the findings and the JSON
  payload are pure standard library; duckdb is needed only to write or read
  the event store, which is `--db`, `--verify` and `--replay`. Install it with
  `pip install 'agent-blackbox-cli[store]'`. Asking for the store without it
  prints one `error:` line naming that command, not a traceback.

* **`--help` names every command.** `diff`, `bench` and `guard` existed but
  appeared nowhere in the help output.

## Upgrading from 0.3.0

**A Codex run stored under 0.3.0 will not `--verify` under 0.3.1.** The price
table ships in code, not in the event store, so pricing models that were
previously unpriced changes the payload digest for any Codex analysis. On the
Codex fixture in this repository:

| | 0.3.0 | 0.3.1 |
|---|---|---|
| Codex payload digest | `bef75f3473077bec…` | `09f043368223d13d…` |
| Codex reported cost | `$0.00` (floor, unpriced) | `$0.06` |

This is a change in the answer, not a replay failure: 0.3.0 could not price
`gpt-5.4` and said so, and 0.3.1 can. Re-run the analysis to get a store that
verifies against this version. A digest is a promise that a *given* build
re-derives its own findings byte-identically with no model call, which both
versions keep; it is not a promise across versions that changed what a number
means.

**Anthropic runs are unaffected.** Their digests are byte-identical across the
two versions — `55e61f06b1ffcef4…` on the Claude Code fixture in both.

Rates supplied with `--prices` are stored with the run and reapplied on
replay, so an analysis you priced yourself is not affected by either version's
table.
