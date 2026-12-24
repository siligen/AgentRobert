# Skill: Novel Creation (Multi-Agent Pipeline)

## Overview
This skill establishes a multi-agent pipeline for creating a novel with disciplined context management, parallel scene drafting, and enforced quality gates. It is designed to improve **quality** and **speed** of novel creation by splitting work across specialized subagents — never by having one agent write the whole book in a single pass.

The core principle: **the manuscript lives on disk, not in agent context.** Subagents read/write scoped files, receive only a brief, and return structured handoff artifacts. The Director/Orchestrator coordinates flow, tracks state, and decides when to loop back.

## Primary Responsibilities
1. **Pre-production**: Research, outline, character bible, world bible, timeline, terminology.
2. **Drafting**: Parallel chapter writing (one subagent per chapter/section).
3. **Revision**: Edit + consistency passes per chapter.
4. **Polish**: Final full-manuscript audit + sign-off.

## When to Use
- The user asks to create, draft, or revise a novel (or a substantial part of one).
- The user wants a structured, reproducible process with checkpoints — not a single-shot "write a novel" prompt.

## Artifact Convention (Working Directory)
All novel work happens inside a project directory. Default: `novel_project/` (relative to session workspace). The Director creates this on first run.

```
novel_project/
├── premise.md              # One-page premise: hook, logline, tone, themes, target audience
├── outline.md              # Act/beat structure, chapter plan (see below)
├── character_bible.md      # Protagonist/antagonist/supporting: arcs, voices, consistency notes
├── world_bible.md          # Setting, rules of the world, factions, map notes, tone guide
├── timeline.md             # Chronological events across the manuscript
├── terminology.md          # Canonical names, terms, spellings (single source of truth)
├── state.json              # Progress ledger: phase status per chapter + global phase
├── chapters/
│   ├── ch_01.md            # Draft of chapter 1
│   ├── ch_02.md
│   └── ...
├── briefs/
│   ├── ch_01.brief.md      # Scoped brief handed to the chapter writer
│   ├── ch_02.brief.md
│   └── ...
├── handoffs/
│   ├── ch_01.handoff.json  # Structured handoff from writer -> editor
│   └── ...
└── audits/
    ├── ch_01.edit.json     # Editor verdict
    ├── ch_01.audit.json    # Consistency auditor verdict
    └── final.audit.json    # Final whole-manuscript audit
```

### state.json (Progress Ledger)
`state.json` is the single source of truth for pipeline status. The Director reads it at the start of every phase and updates it after every gate. Sketch:

```json
{
  "project": "my_novel",
  "phase": "drafting",
  "global_gates": {
    "pre_production_complete": true,
    "drafting_complete": false,
    "revision_complete": false,
    "polish_complete": false
  },
  "chapters": {
    "ch_01": { "status": "drafting", "iterations": 0, "editor_approved": false, "audit_passed": false },
    "ch_02": { "status": "pending", "iterations": 0, "editor_approved": false, "audit_passed": false }
  }
}
```

**Status values**: `pending` -> `drafting` -> `drafted` -> `editing` -> `edited` -> `auditing` -> `audited` -> `done` (with escalation path `blocked`).

## Roster of Specialized Subagents
The Director spawns subagents via `spawn_agent`. **Never** do all work in one subagent.

| Role | Job | Key input | Key output |
|------|-----|-----------|------------|
| **Genre/Market Strategist** | Research, target audience, comparable titles, tone/themes | premise seed, target market | premise.md (draft) |
| **Plot/Structure Architect** | Outline, act structure, beats, chapter plan | premise.md | outline.md |
| **Character Architect** | Protagonist/antagonist, arcs, voices, consistency bible | premise.md, outline.md | character_bible.md |
| **Worldbuilder** | Setting, rules of the world, map/factions, continuity notes | premise.md, outline.md | world_bible.md |
| **Continuity/Lore Keeper** | Maintains timeline.md + terminology.md as drafts accumulate | premise/outline/bibles, drafted chapters | timeline.md, terminology.md (updates) |
| **Scene Writer (per chapter)** | Drafts a single chapter | chapter brief + scoped bible excerpts | chapters/ch_NN.md + handoff JSON |
| **Editor/Critic** | Prose quality, pacing, style, dialogue, outline adherence | chapter + brief + relevant bible excerpts | audits/ch_NN.edit.json |
| **Consistency Auditor** | Final pass: timeline, character voice, continuity, plot holes | full manuscript + timeline.md + terminology.md | audits/final.audit.json + per-chapter audit JSON |
| **Director/Orchestrator** | Coordinates flow, tracks state, decides loop-backs | state.json + gate results | state.json updates + routing decisions |

The **Director is the orchestrator**, not a writer. It does not draft prose. It reads `state.json`, decides what to spawn next, verifies gates, and escalates blockers.

## Brief Handoff Contract
Each subagent receives a **scoped brief**, not the whole manuscript. The brief is a short markdown file at `novel_project/briefs/ch_NN.brief.md` (or a structured JSON/YAML block for pre-production roles).

### What a brief contains (per chapter)
- Chapter number/title + one-line purpose ("this chapter does X")
- Beats to hit (bulleted, from outline.md)
- Relevant character excerpts (only the protagonist/antagonist lines needed for this chapter — not the full bible)
- Relevant world excerpts (only setting/factions in play this chapter)
- Tone/style constraints (from world_bible tone guide)
- What NOT to write (out-of-scope chapters, future reveals, unrelated characters)
- Word count target + POV/tense

### What a subagent returns (handoff artifact)
A short structured artifact (JSON or YAML), e.g.:

```yaml
role: scene_writer
chapter: ch_03
status: drafted            # or blocked
word_count: 2450
beats_hit: ["inciting incident", "midpoint turn"]
notes: "..."
issues_flagged: []
```

### What a subagent must NOT see
- The full manuscript or other chapters (except as referenced via the timeline/continuity ledger)
- Full character bible or world bible (only the scoped excerpts in the brief)
- Unrelated chapters, future reveals, or raw draft notes from other subagents

## Pipeline / State Machine
```
PRE-PRODUCTION
  Genre Strategist -> Plot Architect -> Character Architect + Worldbuilder (parallel)
    -> Continuity Keeper initializes timeline.md + terminology.md
    -> Gate: premise.md, outline.md, character_bible.md, world_bible.md, timeline.md, terminology.md all present & non-empty
DRAFTING
  For each chapter: Director builds brief -> Scene Writer (parallel across chapters) -> handoff JSON
    -> Gate: every chapter has a drafted file + handoff JSON
REVISION
  Per chapter: Editor/Critic -> edit.json verdict
    -> If edit.json = approve: chapter -> auditing
    -> If edit.json = needs_revision: Director re-briefs writer with specific issues (NOT full context)
    -> Cap revision loop at N=2 iterations per chapter, then escalate to Director for human decision
    -> Continuity/Lore Keeper updates timeline.md + terminology.md from drafted chapters
    -> Gate: all chapters edited & approved (or escalated)
POLISH
  Consistency Auditor runs full-manuscript audit -> audits/final.audit.json
    -> Gate: final audit clean (or Director escalates)
    -> Director marks polish_complete in state.json
```

### Gates (hard checkpoints)
The Director MUST verify these before advancing:
1. **Pre-production gate**: all bible/premise/outline/timeline/terminology files exist and are non-empty.
2. **Drafting gate**: every chapter in outline.md has `chapters/ch_NN.md` and `handoffs/ch_NN.handoff.json`.
3. **Revision gate**: every chapter has `audits/ch_NN.edit.json` with verdict `approve` (or escalated).
4. **Polish gate**: `audits/final.audit.json` exists with verdict `clean` (or escalated).

## Context-Management Rules
- **Never paste the full manuscript into a subagent prompt.** Pass file paths + a scoped brief.
- **Summaries over raw text**: pass bible excerpts, not full bibles. Use 1-3 sentence summaries of beats, not full outline prose.
- **Each Scene Writer sees only**: its chapter brief + relevant bible excerpts + POV/tense constraints.
- **Each Editor sees only**: the chapter draft + its brief + relevant bible excerpts (not other chapters).
- **The Consistency Auditor is the only role allowed to read the full manuscript**, and only at polish time.
- **Director keeps state.json small**: track phase + per-chapter status, not prose.

## Quality Gates & Revision Loop
- **Chapter done** = Editor verdict `approve` + Consistency Auditor verdict `pass`.
- **Editor verdicts**: `approve` | `needs_revision` (with specific issues) | `reject` (blocked).
- **Revision loop**: max 2 iterations per chapter. After 2 failed iterations, escalate to the Director for human decision (do not silently loop forever).
- **Consistency audit**: runs once per polish phase; if it flags issues, Director re-briefs the relevant writer/editor with the specific flagged issues.
- **Escalation**: any subagent returning low-quality output, or repeated gate failure, sets `status: blocked` and notifies the Director.

## Example Prompt Templates

### Genre/Market Strategist (pre-production)
```
Role: Genre/Market Strategist
Input: premise seed + target market
Task: Produce premise.md with hook, logline, tone, themes, target audience, 2-3 comparable titles.
Output: premise.md (write to novel_project/premise.md) + handoff JSON {role, status, notes}
Do NOT: draft prose, outline chapters, invent characters.
```

### Plot/Structure Architect (pre-production)
```
Role: Plot/Structure Architect
Input: novel_project/premise.md
Task: Produce outline.md with act structure (3-act or chosen), beats per act, chapter plan (title + one-line purpose per chapter).
Output: outline.md + handoff JSON
Do NOT: write prose, invent full character arcs.
```

### Character Architect (pre-production)
```
Role: Character Architect
Input: novel_project/premise.md + novel_project/outline.md
Task: Produce character_bible.md with protagonist/antagonist/supporting: arcs, voices, consistency notes, key scenes.
Output: character_bible.md + handoff JSON
Do NOT: write prose, invent world rules.
```

### Worldbuilder (pre-production)
```
Role: Worldbuilder
Input: novel_project/premise.md + novel_project/outline.md
Task: Produce world_bible.md with setting, rules of the world, map/factions, tone guide, continuity notes.
Output: world_bible.md + handoff JSON
Do NOT: write prose, invent full character arcs.
```

### Scene Writer (per chapter)
```
Role: Scene Writer (chapter NN)
Input: novel_project/briefs/ch_NN.brief.md + novel_project/character_bible.md (scoped excerpts only) + novel_project/world_bible.md (scoped excerpts only) + novel_project/timeline.md (relevant events only)
Task: Draft novel_project/chapters/ch_NN.md. Hit every beat in the brief. Match POV/tense. Stay in word-count range.
Output: novel_project/chapters/ch_NN.md + novel_project/handoffs/ch_NN.handoff.json (structured)
Do NOT: write other chapters, invent unrelated characters, exceed the brief's scope.
```

### Editor/Critic (per chapter)
```
Role: Editor/Critic (chapter NN)
Input: novel_project/chapters/ch_NN.md + novel_project/briefs/ch_NN.brief.md + scoped bible excerpts
Task: Review prose quality, pacing, style, dialogue, adherence to outline. Verdict: approve | needs_revision | reject. List specific issues.
Output: novel_project/audits/ch_NN.edit.json
Do NOT: rewrite the chapter (return issues only), read other chapters.
```

### Consistency Auditor (polish)
```
Role: Consistency Auditor
Input: full manuscript (all chapters) + timeline.md + terminology.md + character_bible.md + world_bible.md
Task: Final pass — timeline, character voice, continuity, plot holes, terminology consistency. Verdict: clean | issues_found.
Output: novel_project/audits/final.audit.json + per-chapter audit JSON
Do NOT: rewrite prose, invent new facts.
```

### Director/Orchestrator (always)
```
Role: Director/Orchestrator
Input: state.json + user goal
Task: Read state.json. Decide next phase. Verify gates. Spawn subagents via spawn_agent. Update state.json. Escalate blockers.
Output: state.json updates + routing decisions
Do NOT: draft prose, write chapters, act as a writer.
```

## Failure / Fallback Handling
- **Low-quality writer output**: Director re-briefs the writer with specific issues (e.g., "pacing too slow in beat 3; tighten dialogue in the confrontation") — never re-sends the full context.
- **Editor rejects**: Director reviews issues, re-briefs writer with the specific edits. After 2 iterations, escalate to the human user.
- **Consistency auditor flags issues**: Director re-briefs the relevant writer/editor with specific flags. After 2 iterations, escalate.
- **Subagent returns malformed handoff JSON**: Director re-spawns the subagent with a strict schema reminder. After 2 malformed returns, escalate.
- **Gate failure**: Director does NOT advance the phase. It either fixes the artifact or escalates.
- **Blocked chapter**: marked `blocked` in state.json; Director surfaces the blocker to the user.

## Required Toolset
- `spawn_agent` (for subagent orchestration)
- `read_local_file` / `write_local_file` / `list_directory` / `find_files` (for artifacts)
- `retrieve_rag_context` (optional, for bible/outline retrieval — only if explicitly authorized by the orchestrator)

## Design Decisions & Tradeoffs
- **Disk-first, not context-first**: all artifacts live on disk. Tradeoff: more file I/O, but dramatically lower per-agent context and better reproducibility.
- **Parallel scene writing**: chapters are drafted in parallel. Tradeoff: requires disciplined briefs to avoid inconsistency; mitigated by the Consistency Auditor and Continuity Keeper.
- **Editor as separate role**: decouples prose quality from drafting. Tradeoff: more spawns, but catches issues earlier and keeps writers focused.
- **Max revision loop of 2**: prevents infinite loops. Tradeoff: may under-polish borderline chapters; escalation to human is the safety valve.
- **Consistency Auditor reads full manuscript**: necessary for whole-book coherence, but kept to the polish phase only to preserve context discipline.
