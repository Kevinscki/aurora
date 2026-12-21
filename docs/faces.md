# Faces

- **Model**: buffalo_l from Immich: SCRFD detection (320 px, about 0.1 s) + ArcFace 512-d embedding (about 0.2 s per face).
- **Code**: `vision/faces.py`; plain onnxruntime, no insightface package.
- **Gallery**: `~/.local/share/aurora/faces.db` + `faces/` crops (0600); people, aliases, faces.
- **Match**: cosine distance to each person's faces; ≤ 0.45 same person, ≤ 0.60 ask, else unknown.
- **Forget**: delete rows; nothing is trained, so forgetting is exact.
- **Readings**: described frames gain `| faces: Ann, unknown person`.
- **Switch**: Settings → *Face recognition model* (Off / buffalo_l).
- **Evidence rule**: only a *match* names someone; never memories, earlier messages or looks (readings note + `identify` result; not in the system prompt).
- **Double evidence**: a *maybe* makes `identify` look again at fresh frames: match on both → name; maybe twice → ask; second look disagrees → unknown.
- **Enforced**: when the newest reading says *maybe* or *unknown person*, Aurora runs `identify` itself before the model answers (`POST /identify`, about 2–4 s) and attaches the result.
- **Expired frames**: old frame ids fall back to fresh camera frames (the person may have changed).
- **Failure**: any failed face check (error, 404, camera off) says "nobody is identified".
- **Memory gate**: see [memory.md](memory.md#camera-gate).
- **Memory scope**: each `identify` face says whose memories apply: match → that person's; maybe / unknown → none.
- **Far match**: reported as "not <owner>", never "closest: <owner>" (naming him invited the model to use the name).

## Verdicts (from `person_claim`)

- **verified**: face matches the claimed name; fresh looks are added to their gallery.
- **disputed (alias?)**: face matches someone else; ask if it is another name → `person_alias_add`.
- **claimed (unsure)**: close but not certain; ask a memory question without revealing the answer.
- **disputed (mismatch)**: clearly not that person; share nothing private; ask, or enroll as new.
- **new**: unknown face and name; ask before remembering → `person_confirm`.
- **unclear**: no face, or several people; ask them to face the camera alone.

## Tools

- `identify`, `person_claim`, `person_confirm`, `person_alias_add`, `person_rename`, `people_list`, `faces_forget_recent`, `person_forget`.

## Limits

- **Not proof**: a photo of someone can pass; no liveness check.
- **Licence**: buffalo_l is non-commercial.
