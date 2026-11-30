"""The execution policy a turn runs under: interactive, autonomous, benchmark.

Before this module the same completion machinery ran for everyone, gated by one
user preference (`deliverGuarantee`). That conflated three different jobs:

* an **interactive** turn is a person at the keyboard. They can stop the turn,
  redirect it, or finish the sentence the model was about to write. Forcing
  delivery and verification rounds there spends tokens on work the person is
  already doing, and the switch that turns it off is exactly what a hand-steered
  session wants.
* an **autonomous** turn has no one watching. It has to finish or say why not:
  the deliverable on disk, the change made, or a stated blocker, with evidence
  rather than a self-declared DONE. The completion contract is not a preference
  in that mode; it is the definition of the mode.
* a **benchmark** turn is graded by a checker that reads the workspace after the
  process exits. A run that derived the answer and never wrote it scores zero,
  whatever the transcript says. The delivery and verification rounds are the
  difference between a measured cell and a wasted one, so they are never optional
  there.

The policy is resolved once per turn and carried explicitly: through the worker
(`--policy`), into `agent.run_turn`, into the standing prompt, and into the run
manifest so an artifact names the policy it was produced under.

Benchmark keeps its current prompt byte for byte. The grader pressure it relies
on is the existing salvage/verify machinery, and any *new* benchmark wording has
to earn its place through an ablation (PLAN P3.4) rather than ship as a hunch.
The autonomous policy is the one place with new wording, because an unattended
turn that behaves like someone is watching is a real behavioural gap, not a
benchmark fit.
"""

from __future__ import annotations

import os

from . import config

INTERACTIVE = "interactive"
AUTONOMOUS = "autonomous"
BENCHMARK = "benchmark"
NAMES = (INTERACTIVE, AUTONOMOUS, BENCHMARK)

# Appended to the standing prompt for an unattended turn. It states the facts
# that change the stopping rule: nobody is watching, finishing means an artifact
# or a stated blocker, and the evidence standard for "done" is external.
AUTONOMOUS_NOTE = (
    "You are running autonomously; no person is watching this turn. Finish the task rather than "
    "handing it back: the deliverable on disk, the change made, or a stated reason it cannot be "
    "done. A claim of done needs evidence you can point at - a file, a command's output, a passing "
    "run. If progress stalls, say what blocked it instead of repeating the same step.")


def active(explicit: str | None = None, *, autonomy: bool = False) -> str:
    """Which policy this turn runs under.

    Precedence: the caller's explicit choice, then ``TACIT_POLICY`` (the
    operator knob a comparison run pins), then an autonomy chain, then
    interactive. An unrecognised value does not fail a turn: a typo in an
    environment variable must not stop the work, and the conservative reading of
    an unknown policy is the interactive one, which only *relaxes* forced work.
    """
    name = str(explicit or os.environ.get("TACIT_POLICY") or "").strip().lower()
    if name in NAMES:
        return name
    if autonomy:
        return AUTONOMOUS
    return INTERACTIVE


def known(name: str | None) -> bool:
    return str(name or "").strip().lower() in NAMES


def directive(name: str | None) -> str:
    """Prompt text this policy adds; empty for the byte-identical default."""
    return AUTONOMOUS_NOTE if ensure(name) == AUTONOMOUS else ""


def deliver(name: str | None) -> bool:
    """Whether the delivery guarantee is in force for this policy.

    Interactive follows the person's switch; autonomous and benchmark force it
    on. The mechanic itself is unchanged: mid-turn demand, salvage, the verify
    round and the clock window all key off this one answer, so a completed
    policy can not pick up half of the contract.
    """
    if ensure(name) in (AUTONOMOUS, BENCHMARK):
        return True
    return config.deliver_guarantee()


def ensure(name: str | None) -> str:
    candidate = str(name or "").strip().lower()
    return candidate if candidate in NAMES else INTERACTIVE