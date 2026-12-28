import json
import math
import os
import socket
import sys
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import testing

try:
    import numpy as np
except ImportError:
    raise SystemExit("One package is missing. Run this once, then try again:\n"
                     "  python -m pip install numpy")

PORT = 8000
WIDTH_FT = 5.0       # Width of the room in feet (from D to A)
DEPTH_FT = 7.0       # Depth of the room in feet (from B to A)
COLS = 2             # Boxes along the width
ROWS = 3             # Boxes along the depth
MAX_PEOPLE = 2       # 3 also offers recording with three people
LAYOUT = "corner"    # Boards on the corners, or "middle" of each side
WINDOW = 2.5         # Seconds of signal used for each decision
START_RATIO = 1.5    # Least movement that counts; an empty room is 1.0
WAIT_TIME = 5.0      # Seconds to reach the square before recording
RECORD_TIME = 8.0    # Seconds of recording
ROUNDS_ONE = 3       # Times every square is recorded with one person
ROUNDS_TWO = 2       # Times every pair is recorded with two people
ROUNDS_THREE = 2     # Times every group is recorded with three people

FOLDER = os.path.dirname(os.path.abspath(__file__))
TRAIN_FILE = os.path.join(FOLDER, f"training_5boards_{COLS}x{ROWS}.json")
NAMES = "ABCDE"      # E is the board in the centre
BOARDS = len(NAMES)
LINKS = [(0, 1), (1, 2), (2, 3), (3, 0), (0, 2), (1, 3),
         (0, 4), (1, 4), (2, 4), (3, 4)]
# Each path is measured from both ends: (board that hears, board that sends)
WAYS = [way for a, b in LINKS for way in ((a, b), (b, a))]
# Places of A, B, C, D as a share of the side, from the bottom left
PLACES = {"middle": [(1, 0.5), (0.5, 0), (0, 0.5), (0.5, 1), (0.5, 0.5)],
          "corner": [(1, 1), (1, 0), (0, 0), (0, 1), (0.5, 0.5)]}
NODES = [(x * WIDTH_FT, y * DEPTH_FT) for x, y in PLACES[LAYOUT]]
CELLS = [((c + 0.5) * WIDTH_FT / COLS, (r + 0.5) * DEPTH_FT / ROWS)
         for r in range(ROWS) for c in range(COLS)]
ONE = [(a,) for a in range(len(CELLS))]
TWO = [(a, b) for a in range(len(CELLS)) for b in range(a + 1, len(CELLS))]
THREE = [(a, b, c) for a, b in TWO for c in range(b + 1, len(CELLS))
         if MAX_PEOPLE > 2]
CASES = ONE + TWO + THREE
BANDS = 8            # Frequency bands in a report
STEP = 2 + 2 * BANDS # Numbers a board sends about one other board
PER_CASE = max(60, min(300, 4000 // len(CASES)))

lock = threading.Lock()
work = threading.Event()             # Set when there is something to learn
tester = testing.Test(RECORD_TIME, os.path.join(
    FOLDER, f"test_results_5boards_{COLS}x{ROWS}.json"))
history = [deque() for _ in WAYS]    # Per way: last seconds of reports
heard = {}           # Board -> time of its last report
old_boards = {}      # Board -> time it last used an older report format
recordings = []      # {"number", "at", "cells", "rows"}; no cells = empty room
record = None        # Recording in progress
queue = []           # Recordings still to do in a guided run
guided = False       # True during a run of many recordings
failures = 0         # Failed recordings in a row
model = None         # What has been learned, see learn()
accuracy = {}        # Case -> share of the test that was right
busy = False         # Learning in the background
message = ""         # Shown on the page
chosen = []          # Squares with a person in them now
recent = deque(maxlen=6)   # Last answers, averaged to stop flicker
sure = 0.0           # How well the signal fits that choice, 0 to 1
last = []            # Squares of the latest motion
last_time = 0.0
last_run = 0.0
quiet = None         # Lowest movement seen, used until training is done


# ---------------------------------------------------------------- signal

def to_rows(rows):
    """Rows of time, way, packets, 8 levels (dB) and 8 motion energies."""
    rows = np.array(rows, dtype=float).reshape(-1, 3 + 2 * BANDS)
    rows[:, 3 + BANDS:] **= 2
    return rows


def averages(rows, ends, length):
    """Mean of every way over the last seconds before each end time."""
    out = np.full((len(ends), len(WAYS), 2 * BANDS), np.nan)
    for i, end in enumerate(ends):
        part = rows[(rows[:, 0] > end - length) & (rows[:, 0] <= end)]
        for way in range(len(WAYS)):
            mine = part[part[:, 1] == way]
            if len(mine):
                packets = mine[:, 2:3]
                out[i, way] = (packets * mine[:, 3:]).sum(0) / packets.sum()
    return out


def change(mean, empty):
    """Difference from an empty room: extra motion energy, then dB lost.

    Each way is compared with its own empty room, because no two boards are
    alike. Then both ways of a path are averaged, using what was heard.
    """
    energy = mean[..., BANDS:] / np.maximum(empty[:, BANDS:], 1.0) - 1
    loss = empty[:, :BANDS] - mean[..., :BANDS]
    x = np.concatenate([energy, loss], -1)
    x = x.reshape(*x.shape[:-2], len(LINKS), 2, 2 * BANDS)
    known = ~np.isnan(x)
    x = np.where(known, x, 0).sum(-2) / np.maximum(known.sum(-2), 1)
    x[..., :BANDS] = np.maximum(x[..., :BANDS], 0)
    return x


def strength(x):
    """Movement of every link; 1.0 is an empty room."""
    return np.sqrt(1 + x[..., :BANDS].mean(-1))


def features(x):
    energy, loss = x[..., :BANDS], x[..., BANDS:]
    parts = [np.log1p(energy), np.log1p(energy.mean(-1, keepdims=True)),
             np.clip(loss, -10, 15) / 3,
             np.clip(loss.mean(-1, keepdims=True), -8, 15) / 3]
    joined = np.concatenate(parts, -1)
    return joined.reshape(*joined.shape[:-2], -1)


# -------------------------------------------------------------- learning

def examples(data):
    """Equal numbers of examples for every case.

    data is a list of (cells, x). A group is predicted by adding the effects
    of single people. Half of its examples come from real recordings of that
    group once there are some. Groups of three are only offered as an answer
    after they have been recorded.
    """
    rng = np.random.default_rng(1)
    found = {}
    for cells, x in data:
        found.setdefault(cells, []).append(x)

    def pick(case, count, spread):
        x = np.concatenate(found[case])
        x = x[rng.integers(len(x), size=count)].copy()
        lively = np.exp(rng.normal(0, spread, count))   # Moves more or less
        x[..., :BANDS] *= lively[:, None, None]
        return x

    xs, labels = [], []
    for label, case in enumerate(CASES):
        if len(case) > 2 and case not in found:
            continue
        parts = []
        if len(case) == 1:
            parts.append(pick(case, PER_CASE, 0.5))
        else:
            real = PER_CASE // 2 if case in found else 0
            parts.append(sum(pick((cell,), PER_CASE - real, 0.5)
                             for cell in case))
            if real:
                parts.append(pick(case, real, 0.3))
        xs += parts
        labels += [label] * PER_CASE
    x = np.concatenate(xs)
    # Small random changes, so that slow drift of the room matters less
    x[..., BANDS:] += (rng.normal(0, 1, x[..., BANDS:].shape)
                       + rng.normal(0, 1, x.shape[:-1])[..., None])
    x[..., :BANDS] *= np.exp(rng.normal(0, 0.2, x[..., :BANDS].shape))
    return x, np.array(labels)


def fit(data):
    """Linear discriminant analysis: one centre for every case."""
    x, labels = examples(data)
    f = features(x)
    middle, scale = f.mean(0), f.std(0) + 0.05
    f = (f - middle) / scale
    known = np.isin(np.arange(len(CASES)), labels)
    centres = np.array([f[labels == i].mean(0) if known[i]
                        else np.zeros(f.shape[1]) for i in range(len(CASES))])
    rest = f - centres[labels]
    spread = rest.T @ rest / len(rest)
    size = np.trace(spread) / len(spread)
    spread = 0.8 * spread + 0.2 * size * np.eye(len(spread))
    weights = np.linalg.solve(spread, centres.T)
    offset = -0.5 * (centres.T * weights).sum(0)
    offset[~known] = -np.inf              # Never the answer
    return {"middle": middle, "scale": scale, "weights": weights,
            "offset": offset}


def chances(fitted, x):
    """Chance of every case for each x."""
    f = (features(x) - fitted["middle"]) / fitted["scale"]
    score = f @ fitted["weights"] + fitted["offset"]
    score = np.exp(score - score.max(-1, keepdims=True))
    return score / score.sum(-1, keepdims=True)


def decide(chance):
    """First the number of people, then the squares they are in."""
    ends = np.cumsum([0, len(ONE), len(TWO), len(THREE)])
    groups = [chance[a:b] for a, b in zip(ends, ends[1:])]
    people = int(np.argmax([group.sum() for group in groups]))
    return int(ends[people] + groups[people].argmax())


def room(item):
    """Average of one whole recording."""
    return averages(to_rows(item["rows"]), [RECORD_TIME], RECORD_TIME)[0]


def empty_room(items):
    """Average of the latest recording without people, or None."""
    for item in reversed(items):
        if not item["cells"]:
            return room(item)
    return None


def prepare(items, empty=None):
    """(cells, change) for every recording that has people in it.

    Each one is compared with the empty room recorded closest to it in time,
    so a room that slowly changes does less harm.
    """
    ends = np.arange(WINDOW, RECORD_TIME + 0.01, 0.25)
    rooms = [(item["at"], room(item)) for item in items if not item["cells"]]
    data = []
    for item in items:
        if item["cells"]:
            near = empty if empty is not None else min(
                rooms, key=lambda r: abs(r[0] - item["at"]))[1]
            x = change(averages(to_rows(item["rows"]), ends, WINDOW), near)
            data.append((tuple(item["cells"]), x))
    return data


def learn(items):
    """Returns the model, or None while a square is still missing."""
    empty = empty_room(items)
    if empty is None or np.isnan(empty).any(-1).reshape(-1, 2).all(1).any():
        return None, []
    data = prepare(items)
    if not all(case in [cells for cells, _ in data] for case in ONE):
        return None, data
    learned = fit(data)
    moving = np.concatenate([strength(x).max(-1) for _, x in data])
    usual = np.percentile(moving, 5)
    learned["start"] = max(START_RATIO, 1 + 0.3 * (usual - 1))
    learned["empty"] = empty
    return learned, data


def test(data):
    """Leaves out one recording at a time and tests on that one."""
    right = {}
    cases = [cells for cells, _ in data]
    for i, (cells, x) in enumerate(data):
        if len(cells) != 2 and cases.count(cells) < 2:
            continue
        fitted = fit(data[:i] + data[i + 1:])
        guesses = [CASES[decide(c)] for c in chances(fitted, x)]
        right.setdefault(cells, []).append(
            sum(g == cells for g in guesses) / len(guesses))
    return {cells: sum(v) / len(v) for cells, v in right.items()}


def learn_forever():
    global model, accuracy, busy
    while True:
        work.wait()
        work.clear()
        with lock:
            items = list(recordings)
            busy = True
        save(items)
        learned, data = learn(items)
        with lock:
            model = learned
            accuracy = {}
            waiting = bool(queue or record)
        if learned and not waiting:
            result = test(data)
            with lock:
                if not work.is_set():
                    accuracy = result
        with lock:
            busy = False


# ------------------------------------------------------------- recordings

def save(items):
    text = json.dumps({"grid": [COLS, ROWS], "layout": LAYOUT,
                       "recordings": items})
    with open(TRAIN_FILE + ".tmp", "w") as f:
        f.write(text)
    os.replace(TRAIN_FILE + ".tmp", TRAIN_FILE)


def load():
    global recordings, message
    try:
        with open(TRAIN_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if data.get("grid") != [COLS, ROWS]:
        message = "The saved training is for another grid, so it was not used."
        return
    recordings = data["recordings"]
    work.set()


def label(cells):
    return " + ".join(str(c + 1) for c in cells)


def begin(cells):
    global record
    record = {"cells": list(cells), "rows": [], "at": round(time.time()),
              "number": max((r["number"] for r in recordings), default=0) + 1,
              "start": time.time() + WAIT_TIME}


def finish():
    """Checks and keeps a recording that has ended, then starts the next."""
    global record, message, failures
    if not record or time.time() <= record["start"] + RECORD_TIME:
        return
    done, record = record, None
    rows = to_rows(done["rows"])
    name = "Square " + label(done["cells"]) if done["cells"] else "Empty room"
    lost = [NAMES[n] for n in range(BOARDS)
            if not any(WAYS[int(way)][0] == n for way in rows[:, 1])]
    silent = [NAMES[a] + " and " + NAMES[b]
              for i, (a, b) in enumerate(LINKS)
              if (rows[:, 1] // 2 == i).sum() < 5]
    problem = ""
    if lost:
        problem = ("No reports are coming from board " + ", ".join(lost)
                   + ". Check its power and Wi-Fi.")
    elif silent:
        problem = ("These boards are not hearing each other: "
                   + ", ".join(silent) + ".")
    elif done["cells"] and empty_room(recordings) is not None:
        x = prepare([done], empty_room(recordings))[0][1]
        if np.median(strength(x).max(-1)) < START_RATIO:
            problem = "The movement was too small. Move more."
    if problem:
        failures += 1
        message = f"{name} was NOT saved. {problem}"
        if queue and failures < 3 and not (lost or silent):
            message += " Trying it again."
            begin(done["cells"])
        else:
            queue.clear()
        return
    failures = 0
    done.pop("start")
    recordings.append(done)
    message = f"{name} saved."
    if not done["cells"]:
        parts = averages(rows, np.arange(1.5, RECORD_TIME + 0.01, 1.5), 1.5)
        motion = np.sqrt(parts[..., BANDS:].mean(-1))
        if any(np.nanmax(way) > 1.6 * np.nanmin(way) for way in motion.T
               if np.isfinite(way).any()):
            message = ("Empty room saved, but something was moving. If the "
                       "results are poor, do it again and keep still.")
    if queue:
        begin(queue.pop(0))
    elif guided:
        message += " Training finished."
    work.set()


def keep(cells, rows):
    """Adds a corrected test to the training."""
    cells = tuple(cells)
    if cells not in CASES:
        return
    recordings.append({
        "cells": list(cells), "rows": rows, "at": round(time.time()),
        "number": max((r["number"] for r in recordings), default=0) + 1})
    work.set()


def command(path):
    global record, recordings, message, failures, chosen, last, guided
    if path == "/stop":
        queue.clear()
        record = None
        message = "Stopped."
        work.set()
        return
    if path.startswith("/test/"):
        if record or queue:
            return
        lesson = tester.command(path[6:], model is not None)
        if lesson:
            keep(*lesson)
        return
    if record or queue or tester.active():
        return
    steps = []
    if path == "/auto/one":
        steps = [()] + ONE * ROUNDS_ONE + [()]
    elif path == "/auto/two":
        steps = [()] + TWO * ROUNDS_TWO + [()]
    elif path == "/auto/three":
        steps = [()] + THREE * ROUNDS_TWO + [()]
    elif path == "/train/empty":
        steps = [()]
    elif path.startswith("/train/"):
        case = tuple(sorted({int(c) for c in path[7:].split("-")}))
        steps = [case] if case in CASES else []
    elif path == "/clear":
        recordings, message, chosen, last = [], "Training cleared.", [], []
        work.set()
    if steps:
        if steps[0] and not any(not r["cells"] for r in recordings):
            steps.insert(0, ())      # The empty room has to come first
        failures, message = 0, ""
        guided = path.startswith("/auto/")
        begin(steps[0])
        queue.extend(steps[1:])


# ------------------------------------------------------------------ live

arrivals = {}        # Per board: times of the reports in the last 5 seconds


def add_report(body):
    """One report from a board: its number, then STEP numbers per link."""
    global last_run
    parts = body.split()
    now = time.time()
    rx = int(parts[0])
    if rx not in range(BOARDS):
        raise ValueError
    heard[rx] = now
    times = arrivals.setdefault(rx, deque())
    times.append(now)
    while times[0] < now - 5:
        times.popleft()
    if len(parts) != 1 + (BOARDS - 1) * STEP:
        old_boards[rx] = now
        return
    for i in range(1, len(parts), STEP):
        tx, packets = int(parts[i]), int(parts[i + 1])
        values = [float(v) for v in parts[i + 2:i + STEP]]
        if packets < 1 or not all(math.isfinite(v) for v in values):
            continue
        way = WAYS.index((rx, tx))       # ValueError for nonsense
        history[way].append([now, way, packets] + values)
        while history[way][0][0] < now - WINDOW:
            history[way].popleft()
        if record and 0 <= now - record["start"] <= RECORD_TIME:
            record["rows"].append([round(now - record["start"], 2), way,
                                   packets] + values)
        tester.add_row(now, way, packets, values)
    finish()
    if now - last_run >= 0.15:
        last_run = now
        locate(now)
        tester.add_answer(now, chosen)


def distance_to_link(p, a, b):
    ax, ay = NODES[a]
    dx, dy = NODES[b][0] - ax, NODES[b][1] - ay
    t = ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)
    t = min(1.0, max(0.0, t))
    return math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy)


def by_geometry(moving):
    """Before training: the square nearest to the disturbed links."""
    width = min(WIDTH_FT / COLS, DEPTH_FT / ROWS) * 0.7
    scores = []
    for cell in CELLS:
        near = np.array([math.exp(-(distance_to_link(cell, a, b) / width)
                                  ** 2) for a, b in LINKS])
        scores.append((near * (moving - 1)).sum() / np.sqrt((near**2).sum()))
    return int(np.argmax(scores))


def live(now):
    """The change of every path from an empty room, over the last seconds."""
    global quiet
    rows = [row for way in history for row in way if row[0] > now - WINDOW]
    mean = averages(to_rows(rows), [now], WINDOW)[0]
    if model:
        return change(mean, model["empty"])
    # Not trained yet: compare with the calmest moment so far
    if quiet is None:
        quiet = mean.copy()
    calmer = ~(mean[:, BANDS:].mean(-1) >= quiet[:, BANDS:].mean(-1))
    known = ~np.isnan(mean).any(-1)
    quiet[calmer & known] = mean[calmer & known]
    return change(mean, quiet)


def locate(now):
    global chosen, sure, last, last_time
    x = live(now)
    moving = strength(x)
    if moving.max() < (model["start"] if model else 2 * START_RATIO):
        chosen = []
        recent.clear()
        return
    if model:
        recent.append(chances(model, x))
        chance = sum(recent) / len(recent)
        best = decide(chance)
        chosen, sure = list(CASES[best]), float(chance[best])
    else:
        chosen, sure = [by_geometry(moving)], 0.0
    last, last_time = chosen, now


def state():
    now = time.time()
    finish()
    fresh = [any(way and now - way[-1][0] < 1.5 for way in history[i:i + 2])
             for i in range(0, len(WAYS), 2)]
    moving = strength(live(now))
    count = [tuple(r["cells"]) for r in recordings]
    share = {n: [accuracy[c] for c in cases if c in accuracy]
             for n, cases in (("one", ONE), ("two", TWO), ("three", THREE))}
    info = None
    if record:
        info = {"cells": record["cells"], "number": record["number"],
                "wait": max(0.0, record["start"] - now),
                "left": RECORD_TIME + min(0.0, record["start"] - now),
                "more": len(queue)}
    return {
        "cols": COLS, "rows": ROWS, "width": WIDTH_FT, "depth": DEPTH_FT,
        "nodes": NODES,
        "start": model["start"] if model else 2 * START_RATIO,
        "links": [[a, b, float(m) if ok else None]
                  for (a, b), m, ok in zip(LINKS, moving, fresh)],
        "online": [NAMES[i] for i in range(BOARDS)
                   if now - heard.get(i, 0) < 2],
        "rates": [round(sum(t > now - 5 for t in arrivals.get(i, ())) / 5, 1)
                  for i in range(BOARDS)],
        "old_boards": [NAMES[i] for i in sorted(old_boards)
                       if now - old_boards[i] < 3],
        "chosen": chosen if now - last_run < 2 else [], "sure": sure,
        "last": last, "age": now - last_time if last else None,
        "trained": model is not None, "busy": busy, "message": message,
        "record": info, "empty": () in count,
        "test": tester.state(now),
        "cases": [{"cells": c, "count": count.count(c),
                   "right": accuracy.get(c)} for c in CASES],
        "one": sum(share["one"]) / len(ONE)
               if len(share["one"]) == len(ONE) else None,
        "two": sum(share["two"]) / len(share["two"]) if share["two"]
               else None,
        "three": sum(share["three"]) / len(share["three"]) if share["three"]
                 else None,
        "minutes": [round((WAIT_TIME + RECORD_TIME) * n / 60) for n in
                    (2 + len(ONE) * ROUNDS_ONE, 2 + len(TWO) * ROUNDS_TWO,
                     2 + len(THREE) * ROUNDS_TWO)],
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True   # Send replies without waiting

    def reply(self, body, kind):
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            with open(os.path.join(FOLDER, "index.html"),
                      encoding="utf-8") as f:
                self.reply(f.read(), "text/html")
        elif self.path == "/state":
            with lock:
                body = json.dumps(state())
            self.reply(body, "application/json")
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode()
        try:
            with lock:
                if self.path == "/report":
                    add_report(body)
                else:
                    command(self.path)
        except (ValueError, IndexError, StopIteration):
            self.send_error(400)
            return
        self.reply("ok", "text/plain")

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A board that restarts is not an error, anything else is shown
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            traceback.print_exc()


def listen_udp():
    """The boards send their reports as UDP, on the same port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("0.0.0.0", PORT))
        while True:
            try:
                body = sock.recvfrom(2048)[0].decode()
                with lock:
                    add_report(body)
            except (ValueError, IndexError, StopIteration, OSError):
                pass                      # One bad packet is not a problem


def laptop_address():
    """The address the boards have to send their reports to."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("8.8.8.8", 80))    # Nothing is actually sent
            return probe.getsockname()[0]
        except OSError:
            return "YOUR-LAPTOP-IP"


if __name__ == "__main__":
    load()
    threading.Thread(target=learn_forever, daemon=True).start()
    threading.Thread(target=listen_udp, daemon=True).start()
    print(f"Open http://localhost:{PORT} in your browser")
    print("SERVER_URL in app_conf.h must be "
          f"\"http://{laptop_address()}:{PORT}/report\"")
    Server(("0.0.0.0", PORT), Handler).serve_forever()
