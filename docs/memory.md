# Memory and skills

- **Memory**: the model writes a fenced `remember` block, one `category: fact` per line; saved silently in `history.db`.
- **Categories**: identity, preference, goal, idea, general (default; also every memory from before categories).
- **Prompt**: grouped by category: Identity → Preferences → Goals → Ideas → General.
- **Edit**: Memory tab: filter by category, change a category, reword in place, Forget.
- **Skills**: the model writes a fenced `skill` block with JSON `{"title", "description"}`; one per reply, deduplicated by title.
- **Store**: `~/.config/aurora/skills.json`, at most 100; listed in the system prompt.
- **Switch**: *Let Aurora save new reusable skills* in Settings.

## Camera gate

- **Why**: a rule can't stop a model from using memories it already has (Gemini recited them 4 of 4 times), so they are left out.
- **Rule**: camera on → memories go into the prompt only when the face check confirms the **owner alone**; otherwise `[hidden: N memories about <owner> ...]`.
- **Owner**: `VISION_OWNER`, else the first person remembered.
- **Evidence**: vision `/presence`, set by watch readings, `identify`, `person_claim` (verified) and `person_confirm`; cleared when a watch starts or the room goes dark.
- **Locked**: no new memories are saved either, so a visitor's facts don't become the owner's.
- **Open**: camera off, no face model, or no one enrolled. Vision service unreachable → locked.

## Planned

- **Person layers**: global memory always; a person's layer added by `person_set`, removed by `person_unset`.
- **`[swap]`**: private entries shown only when their owner is identified and alone; otherwise counted as `[hidden: N]`.
- **Labels**: the model may mark entries private; only the user can make them public.
