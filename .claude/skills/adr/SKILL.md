---
name: adr
description: Write an Architecture Decision Record in docs/adr/ for a TicketLab decision the spec does not cover, or one of the planned ADRs 0001-0008 listed in docs/adr/0000-template.md.
argument-hint: "[decision title or planned ADR number]"
---

# ADR

Decision: $ARGUMENTS

1. Read `docs/adr/0000-template.md` and the existing ADRs; the planned list is in the template's comment. Use the next free number, or the planned number if this is one of them.
2. File name `docs/adr/NNNN-short-kebab-title.md`. Sections: Status (proposed or accepted), Context, Decision, Alternatives considered (each with why it was rejected), Consequences.
3. Ground every claim in the spec (`docs/spec/`) or in a cited source. Cost or Free plan claims need an official AWS link and the check date; do not quote prices from memory.
4. Keep it to one page. Link the spec section it affects and update that section if the decision changes it.
5. For a new decision (not a planned ADR that records one the spec already made, nor one already reviewed as part of a plan), run the draft through `plan-review-agent` as in section 2 ("Plan review") of `.claude/skills/roadmap-day/SKILL.md`. Until the user decides, the status stays `proposed` and the spec is not changed.
6. The Definition of done requires at least six ADRs; mention how many exist after this one.
