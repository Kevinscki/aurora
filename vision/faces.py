"""Face identity: SCRFD detection + ArcFace embeddings (buffalo_l, ONNX) and a local gallery.

Matching = cosine distance between a face's 512-number embedding and each person's confirmed faces.
Nothing is trained, so forgetting is exact: delete the rows. Crops are kept (0600) for review and for
re-embedding if the model ever changes. Everything stays on this machine.
"""
import math, os, sqlite3, threading, time, uuid
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

MATCH = float(os.getenv("FACE_MATCH_DISTANCE", "0.45"))    # <= : same person
UNSURE = float(os.getenv("FACE_UNSURE_DISTANCE", "0.60"))  # between MATCH and this: ask
MARGIN = 0.05                                              # best vs second-best person closer than this: ask
DET_SIZE = int(os.getenv("FACE_DET_SIZE", "320"))           # 320: 4x faster than 640, enough for webcam faces
MIN_FACE = int(os.getenv("FACE_MIN_PIXELS", "40"))         # smaller faces are too blurry to trust
MAX_PER_PERSON = 30                                        # newest kept
ARCFACE_DST = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366],
                        [41.5493, 92.3655], [70.7299, 92.2041]], np.float32)


# ---------------- model ----------------
class FaceModel:
    def __init__(self, folder: str):
        o = ort.SessionOptions()
        o.intra_op_num_threads = int(os.getenv("FACE_THREADS", "4"))
        o.log_severity_level = 3  # the detector warns about its own fixed shapes when input size differs
        p = ["CPUExecutionProvider"]
        self.det = ort.InferenceSession(str(Path(folder) / "detection/model.onnx"), o, providers=p)
        self.rec = ort.InferenceSession(str(Path(folder) / "recognition/model.onnx"), o, providers=p)
        self.det_in, self.rec_in = self.det.get_inputs()[0].name, self.rec.get_inputs()[0].name
        self.folder, self._centers = folder, {}

    def _anchor_centers(self, n: int, stride: int):
        if (n, stride) not in self._centers:
            c = np.stack(np.mgrid[:n, :n][::-1], axis=-1).reshape(-1, 2).astype(np.float32) * stride
            self._centers[(n, stride)] = np.repeat(c, 2, axis=0)  # 2 anchors per location
        return self._centers[(n, stride)]

    def detect(self, img, thresh: float = 0.5) -> list[dict]:
        """Faces as {"box": [x1,y1,x2,y2], "score", "kps": 5x2 landmarks} in image pixels."""
        h, w = img.shape[:2]
        scale = DET_SIZE / max(h, w)
        nh, nw = round(h * scale), round(w * scale)
        canvas = np.zeros((DET_SIZE, DET_SIZE, 3), np.uint8)
        canvas[:nh, :nw] = cv2.resize(img, (nw, nh))
        blob = cv2.dnn.blobFromImage(canvas, 1 / 128, (DET_SIZE, DET_SIZE), (127.5, 127.5, 127.5), swapRB=True)
        outs = self.det.run(None, {self.det_in: blob})
        boxes, kps, scores = [], [], []
        for i, stride in enumerate((8, 16, 32)):
            sc = outs[i].reshape(-1)
            keep = np.where(sc >= thresh)[0]
            if not len(keep):
                continue
            c = self._anchor_centers(DET_SIZE // stride, stride)[keep]
            d, k = outs[i + 3][keep] * stride, outs[i + 6][keep] * stride
            boxes.append(np.stack([c[:, 0] - d[:, 0], c[:, 1] - d[:, 1], c[:, 0] + d[:, 2], c[:, 1] + d[:, 3]], 1))
            kps.append(np.stack([c[:, j % 2] + k[:, j] for j in range(10)], 1))
            scores.append(sc[keep])
        if not boxes:
            return []
        boxes, kps, scores = np.concatenate(boxes) / scale, np.concatenate(kps) / scale, np.concatenate(scores)
        rects = [[float(a), float(b), float(c - a), float(d - b)] for a, b, c, d in boxes]
        idx = np.array(cv2.dnn.NMSBoxes(rects, scores.tolist(), thresh, 0.4)).reshape(-1)
        return [{"box": boxes[i].round().astype(int).tolist(), "score": float(scores[i]), "kps": kps[i].reshape(5, 2)}
                for i in idx]

    def embed(self, img, kps):
        """Align to ArcFace's 112x112 template, return (unit 512-d embedding, aligned crop)."""
        m, _ = cv2.estimateAffinePartial2D(np.asarray(kps, np.float32), ARCFACE_DST, method=cv2.LMEDS)
        crop = cv2.warpAffine(img, m, (112, 112), borderValue=0)
        blob = cv2.dnn.blobFromImage(crop, 1 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        v = self.rec.run(None, {self.rec_in: blob})[0][0]
        return v / (np.linalg.norm(v) + 1e-9), crop

    def faces(self, img) -> list[dict]:
        """Usable faces only (big and sharp enough), each with its embedding."""
        out = []
        for f in self.detect(img):
            x1, y1, x2, y2 = f["box"]
            if min(x2 - x1, y2 - y1) < MIN_FACE or f["score"] < 0.6:
                continue
            emb, crop = self.embed(img, f["kps"])
            sharp = cv2.Laplacian(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), cv2.CV_64F).var()
            out.append({**f, "emb": emb, "crop": crop, "sharp": float(sharp)})
        return out


# ---------------- gallery ----------------
class Gallery:
    def __init__(self, data_dir: Path):
        self.dir = data_dir / "faces"
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(data_dir / "faces.db", check_same_thread=False)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS people(id INTEGER PRIMARY KEY, name TEXT NOT NULL, created REAL);
            CREATE TABLE IF NOT EXISTS aliases(person_id INTEGER, alias TEXT);
            CREATE TABLE IF NOT EXISTS faces(id TEXT PRIMARY KEY, person_id INTEGER, emb BLOB, ts REAL);""")
        self.lock = threading.Lock()
        self._cache = None  # (person_ids array, embeddings matrix)

    # people
    def find(self, name: str):
        key = (name or "").strip().casefold()
        with self.lock:
            for pid, pname in self.db.execute("SELECT id, name FROM people"):
                if pname.casefold() == key:
                    return pid, pname
            row = self.db.execute("SELECT p.id, p.name FROM aliases a JOIN people p ON p.id=a.person_id "
                                  "WHERE lower(a.alias)=?", (key,)).fetchone()
        return tuple(row) if row else None

    def name(self, pid: int) -> str:
        row = self.db.execute("SELECT name FROM people WHERE id=?", (pid,)).fetchone()
        return row[0] if row else f"person {pid}"

    def create(self, name: str) -> int:
        with self.lock:
            cur = self.db.execute("INSERT INTO people(name, created) VALUES(?,?)", (name.strip(), time.time()))
            self.db.commit()
            return cur.lastrowid

    def rename(self, pid: int, new: str):
        with self.lock:
            self.db.execute("UPDATE people SET name=? WHERE id=?", (new.strip(), pid)); self.db.commit()

    def add_alias(self, pid: int, alias: str):
        with self.lock:
            self.db.execute("INSERT INTO aliases VALUES(?,?)", (pid, alias.strip())); self.db.commit()

    def people(self) -> list[dict]:
        rows = self.db.execute("SELECT p.id, p.name, (SELECT count(*) FROM faces f WHERE f.person_id=p.id), "
                               "(SELECT group_concat(alias, ', ') FROM aliases a WHERE a.person_id=p.id) "
                               "FROM people p ORDER BY p.name").fetchall()
        return [{"id": r[0], "name": r[1], "faces": r[2], "aliases": r[3] or ""} for r in rows]

    # faces
    def add_faces(self, pid: int, faces: list[dict]) -> int:
        with self.lock:
            for f in faces:
                fid = uuid.uuid4().hex[:12]
                self.db.execute("INSERT INTO faces VALUES(?,?,?,?)", (fid, pid, f["emb"].astype(np.float32).tobytes(), time.time()))
                path = self.dir / f"{fid}.jpg"
                cv2.imwrite(str(path), f["crop"])
                path.chmod(0o600)
            old = self.db.execute("SELECT id FROM faces WHERE person_id=? ORDER BY ts DESC LIMIT -1 OFFSET ?",
                                  (pid, MAX_PER_PERSON)).fetchall()
            self._delete([r[0] for r in old])
            self.db.commit()
            self._cache = None
        return len(faces)

    def _delete(self, ids: list[str]):
        for fid in ids:
            self.db.execute("DELETE FROM faces WHERE id=?", (fid,))
            (self.dir / f"{fid}.jpg").unlink(missing_ok=True)

    def forget_recent(self, pid: int, minutes: float) -> int:
        with self.lock:
            ids = [r[0] for r in self.db.execute("SELECT id FROM faces WHERE person_id=? AND ts>=?",
                                                  (pid, time.time() - minutes * 60))]
            self._delete(ids); self.db.commit(); self._cache = None
        return len(ids)

    def forget_person(self, pid: int) -> int:
        with self.lock:
            ids = [r[0] for r in self.db.execute("SELECT id FROM faces WHERE person_id=?", (pid,))]
            self._delete(ids)
            self.db.execute("DELETE FROM aliases WHERE person_id=?", (pid,))
            self.db.execute("DELETE FROM people WHERE id=?", (pid,))
            self.db.commit(); self._cache = None
        return len(ids)

    def match(self, emb) -> list[tuple[int, str, float]]:
        """[(person_id, name, cosine distance)] per person, closest first (best face of each person)."""
        with self.lock:
            if self._cache is None:
                rows = self.db.execute("SELECT person_id, emb FROM faces").fetchall()
                self._cache = (np.array([r[0] for r in rows]),
                               np.stack([np.frombuffer(r[1], np.float32) for r in rows]) if rows else np.zeros((0, 512), np.float32))
            pids, mat = self._cache
        if not len(pids):
            return []
        dist = 1 - mat @ emb.astype(np.float32)
        best: dict[int, float] = {}
        for pid, d in zip(pids.tolist(), dist.tolist()):
            best[pid] = min(d, best.get(pid, 9))
        return sorted(((pid, self.name(pid), round(max(0.0, d), 3)) for pid, d in best.items()), key=lambda x: x[2])


# ---------------- reading several frames ----------------
def group_faces(model: FaceModel, imgs: list) -> tuple[list[dict], int]:
    """Faces from all frames, grouped by identity (same person = embeddings close). Biggest group first.
    Returns (groups, frames_with_a_face)."""
    groups, seen = [], 0
    for fi, img in enumerate(imgs):
        found = model.faces(img)
        seen += bool(found)
        for f in found:
            g = min(groups, key=lambda g: 1 - float(g["centroid"] @ f["emb"]), default=None)
            if g is not None and 1 - float(g["centroid"] @ f["emb"]) <= 0.5:
                f["frame"] = fi
                g["faces"].append(f); g["frames"].add(fi)
                c = np.mean([x["emb"] for x in g["faces"]], axis=0)
                g["centroid"] = c / np.linalg.norm(c)
            else:
                f["frame"] = fi
                groups.append({"faces": [f], "frames": {fi}, "centroid": f["emb"]})
    groups.sort(key=lambda g: len(g["frames"]), reverse=True)
    return groups, seen


def dominant(groups: list[dict], n_frames: int):
    """The one consistent person across the frames, or None if it is not clear (two people, no one)."""
    if not groups:
        return None
    g0 = groups[0]
    if len(g0["frames"]) < max(1, math.ceil(0.6 * n_frames)):
        return None
    if len(groups) > 1 and len(groups[1]["frames"]) > 0.5 * len(g0["frames"]):
        return None
    return g0


def best_faces(g: dict, k: int = 5) -> list[dict]:
    """The k sharpest faces of a group, one per frame where possible (varied frames add more than repeats)."""
    ranked = sorted(g["faces"], key=lambda f: f["sharp"], reverse=True)
    firsts, used = [], set()
    for f in ranked:
        if f["frame"] not in used:
            used.add(f["frame"]); firsts.append(f)
    picked = {id(f) for f in firsts}
    return (firsts + [f for f in ranked if id(f) not in picked])[:k]
