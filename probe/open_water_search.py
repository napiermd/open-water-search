"""Search a drone flight for swimmers with Muse Ember.

    MODEL_API_KEY=... python open_water_search.py FLIGHT --out RESULTS_DIR --budget 0.05

FLIGHT is a video file or a folder of photos. A video is cut into one frame per second on this machine with
ffmpeg. A folder holds one photo per second, ordered in time by file name. By default a trained detector flags
possible swimmers in every frame and Ember checks each flag (see --mode detector-check below). Set the detector up
once with sh detector/setup.sh. --mode fixed and --mode agent run the earlier searches in which Ember chooses where
to zoom. The worst-case cost of every request is reserved against the spending cap before it is sent.

A paid run first reserves its whole --budget in the spending ledger shared by every paid run on this machine
(probe/ledger.py), and refuses to start when the budget does not fit under the ledger's cap. When it ends, it
records what it spent and releases the rest.

Up to eight requests run at once (--parallel). Requests are spaced out when Meta's rate-limit headers
run low, and after a 429 the tool waits at least the Retry-After time, then backs off with jitter.

RESULTS_DIR receives:
  search-record.json  the search record: every possible sighting, the possible people they merge into with
                      a handoff message for each, the coverage timeline of every tile of every second, every
                      Ember call with its tokens and cost, the decision log of every decision line the run printed
                      with its frame, tile and time, and how the run ended
  report.html         the reviewer queue and a coverage map of every frame, built from the search record
  handoffs/           one crew reply file per possible person, handoff-N.html, which opens offline: the crew pins
                      who they see or asks for another cue, and the file carries the exchange back and forth
                      (probe/crew_reply.py)
  queue.json          the reviewer queue: ranked sightings, up to five per frame, built from the search record
  coverage.json       the coverage timeline from the search record: per frame, the tiles Ember checked,
                      flagged, could not read, or never reached
  calls.jsonl         every Ember call, written as it happens

The flight holds one frame per second. Sightings in frames at most two seconds apart and within 10% of the
frame width of each other merge into one possible person. The run prints each possible person's handoff
message, which code writes from the search record without calling Ember.

The prompts, image preparation, output limit and answer readers are the ones used in the November 23
30-frame run and its validation repeat.

--format grounding asks for close-look marks in Meta's grounding format instead: points on a 0-1,000 grid over
the image Ember received, forced into a JSON schema by structured output. Overviews keep the frozen prompt.

--positions FILE gives the drone's latitude and longitude for the frames that have them, as JSON keyed by frame
name, which is second-00000 and so on for a video (write_positions.py writes one for SeaDronesSee frames). Handoff
messages then give the drone position at sighting, and the report maps where the drone was. Frames without
position data get no coordinates. Without the file, the search record says position data was unavailable and the
report shows no map.

--mode fixed gives every frame one overview, in which Ember ranks the nine tiles of a 3 x 3 grid, then close looks
at its top-ranked tiles, one round at a time, until the per-frame look count (--looks) or the spending cap runs out.

--mode agent lets Ember run the search through tool calls instead of the fixed two-look method. Each frame gets one
conversation that opens with its overview and a one-line note about the previous frame's sightings. Ember then
calls three tools: look closer at a tile, report a sighting on the 0-1,000 grid of a close look it received, and
move to the next frame. Each frame earns an equal share of the spending cap, and any unused share carries forward.
No frame takes more than 4 close looks. Requests go one at a time, since each turn follows from the last, and each
tool call prints a line as it happens.

--mode detector-check, the default, runs a trained detector over every frame first, then has Ember check what it
flagged. The detector is detector/run_detector.py, a YOLO26m checkpoint trained on SeaDronesSee. It runs as its own
program with --detector-python, a Python that has ultralytics installed (detector-venv/bin/python once
detector/setup.sh has made it), so this tool imports nothing from the AGPL-3.0 detector folder. It runs on an NVIDIA
GPU, then an Apple GPU, then the CPU, whichever is found first, unless --detector-device names one.
A frame's flags are its swimmer boxes at 0.05 confidence or more, at most 12, most confident first. Each
flag becomes a crop three times its size, and one request per frame asks Ember, through structured output, whether
each crop holds a person in the water, how sure it is and what is there (probe/flag_check.py, the check of the
sealed run in runs/verify-mobdrone). Flags Ember keeps become sightings, with its words. Flags it dismisses stay in
the search record and the report, so a reviewer can reopen them. RESULTS_DIR also receives detector-boxes.json.
"""
import argparse
import atexit
import base64
import hashlib
import html
import json
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from itertools import groupby
from pathlib import Path
from tempfile import mkdtemp

from PIL import Image

import crew_reply
import flag_check
import grounding_format
import ledger
from runner import INSPECT, LIMIT, MODEL, NANO, OVERVIEW, ROOT, Meta, interpret, prepare, price, rectangle
from score import grid_points

TILE_NAMES = ["top left", "top center", "top right", "middle left", "center",
              "middle right", "bottom left", "bottom center", "bottom right"]
REVIEW_LIMIT = 5
FAILURE_LIMIT = 10
# After a 429: wait out Retry-After, then back off from half a second, doubling on each further 429.
FIRST_BACKOFF = 0.5
RATE_LIMIT_HEADERS = dict(limit_requests="x-ratelimit-limit-requests", remaining_requests="x-ratelimit-remaining-requests",
                          limit_tokens="x-ratelimit-limit-tokens", remaining_tokens="x-ratelimit-remaining-tokens")
# Sightings merge into one possible person when they are at most this many seconds apart
# and within this fraction of the frame width of each other.
MERGE_SECONDS = 2
MERGE_DISTANCE = 0.1
# Metres per degree of latitude, and per degree of longitude at the equator.
METRES_PER_DEGREE_NORTH = 110_574
METRES_PER_DEGREE_EAST = 111_320
# In detector-check mode each frame gets one request, for all of its detector flags, in place of a tile.
FLAGS = "flags"
DETECTOR = ROOT / "detector" / "run_detector.py"
# The detector's own Python, made by detector/setup.sh. Without it, --detector-python defaults to this Python.
DETECTOR_PYTHON = ROOT / "detector-venv" / "bin" / "python"
# The detector settings of the sealed run in runs/verify-mobdrone: keep boxes at this confidence or more.
FLAG_CONFIDENCE = 0.05


class OutOfBudget(Exception):
    pass


class Stopped(Exception):
    """Another request ended the run before this one was sent."""


class Lost(Exception):
    """A request that timed out, lost its connection or met a 5xx on every try. Only that request is lost."""


def is_transient(error):
    """A timeout, a dropped connection or a 5xx from Meta: worth one more try, and never a reason to end the run."""
    if isinstance(error, urllib.error.HTTPError):
        return error.code >= 500
    return isinstance(error, (TimeoutError, ConnectionError, urllib.error.URLError))


class RateLimited(Exception):
    """Meta answered 429. retry_after is its Retry-After header in seconds, or None without one."""

    def __init__(self, retry_after):
        super().__init__(f"429, Retry-After {retry_after}")
        self.retry_after = retry_after


class Ember(Meta):
    """The Meta client for this command. A 429 raises RateLimited for the search to wait out, in place of
    runner.Meta's single fixed retry, and limits holds the rate-limit headers of the latest reply."""

    limits = None

    def post(self, route, payload):
        request = urllib.request.Request("https://api.meta.ai/v1/responses" + route, data=json.dumps(payload).encode(),
                                         headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        try:
            with self.client.open(request, timeout=90) as response:
                values = {key: response.headers.get(name, "") for key, name in RATE_LIMIT_HEADERS.items()}
                if all(value.isdigit() for value in values.values()):
                    self.limits = {key: int(value) for key, value in values.items()}
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code != 429:
                raise
            wait = error.headers.get("Retry-After", "")
            raise RateLimited(int(wait) if wait.isdigit() else None) from error


def spacing(limits):
    """Seconds between requests once a rate-limit header shows less than a tenth left: enough for what is
    left to last a minute. Each request may use up to LIMIT output tokens."""
    if limits is None:
        return 0
    if (limits["remaining_requests"] >= limits["limit_requests"] / 10
            and limits["remaining_tokens"] >= limits["limit_tokens"] / 10):
        return 0
    requests_left = min(limits["remaining_requests"], limits["remaining_tokens"] // LIMIT)
    return min(60 / max(requests_left, 1), 60)


def decision_line(name, tile, answer):
    """One line for the live view: what this request was and what Ember answered."""
    if "failure" in answer:
        what = answer["failure"] if answer.get("lost") else "unreadable"
        return f"{name}: {'overview' if tile < 0 else 'close look at the ' + TILE_NAMES[tile]}: {what}"
    if tile < 0:
        ranking = answer.get("tiles", [])
        return f"{name}: overview ranks the {TILE_NAMES[ranking[0]]} first" + (f", then the {TILE_NAMES[ranking[1]]}" if len(ranking) > 1 else "")
    points = answer.get("points") or []
    if not points:
        return f"{name}: close look at the {TILE_NAMES[tile]}: no one marked"
    marks = ", ".join(f"{point[2]:.2f}" for point in points)
    return f"{name}: close look at the {TILE_NAMES[tile]}: {len(points)} possible {'person' if len(points) == 1 else 'people'}, confidence {marks}"


def flag_line(name, flags):
    """One line for the live view: Ember's verdict on each detector flag in the frame, in its own words."""
    verdicts = []
    for flag in flags:
        if flag["status"] == "unreadable":
            verdicts.append("unreadable")
        else:
            verdict = "keep" if flag["status"] == "kept" else "dismiss"
            verdicts.append(f'{verdict} {flag["ember_confidence"]:.2f} "{flag["what"]}"')
    return f"{name}: {len(flags)} detector {'flag' if len(flags) == 1 else 'flags'}: " + " · ".join(verdicts)


def dollars(nanodollars):
    return "$" + format(nanodollars / NANO, ".4f")


class Search:
    def __init__(self, api, budget_nano, out, parallel, grounding=False, retries=1):
        self.tries = retries + 1
        self.api = api
        self.budget = budget_nano
        self.grounding = grounding
        self.spent = 0
        self.reserved = 0
        self.out = out
        self.parallel = parallel
        self.calls = []
        self.decisions = []
        self.log = (out / "calls.jsonl").open("a")
        self.failures_in_a_row = 0
        # Guards the money, the request order, the pacing and the shared records across request threads.
        self.lock = threading.Condition()
        self.next_turn = 0
        self.stopped = False
        self.next_send = 0
        self.started = time.monotonic()

    def ask_all(self, requests):
        """Send each (frame, tile) request, up to parallel at once, and wait for all of them.

        Calls enter the search record in request order, whatever order they finish in. If any request
        failed or met the spending cap, raise what the first of them in request order raised.
        """
        first_call = len(self.calls)
        self.next_turn = 0
        with ThreadPoolExecutor(self.parallel) as pool:
            futures = [pool.submit(self.ask, frame, tile, turn) for turn, (frame, tile) in enumerate(requests)]
        turn_of = {(frame["name"], tile): turn for turn, (frame, tile) in enumerate(requests)}
        self.calls[first_call:] = sorted(self.calls[first_call:], key=lambda call: turn_of[call["frame"], call["tile"]])
        errors = [future.exception() for future in futures if future.exception() is not None]
        errors = [error for error in errors if not isinstance(error, Stopped)]
        if errors:
            raise errors[0]

    def ask(self, frame, tile, turn):
        """Send one overview (tile -1) or close look and store its answer in the frame. Any error stops the run."""
        try:
            if tile == FLAGS:
                self.check_flags(frame, turn)
            else:
                self.send_and_read(frame, tile, turn)
        except Stopped:
            raise
        except Exception:
            with self.lock:
                self.stopped = True
                self.lock.notify_all()
            raise

    def send_and_read(self, frame, tile, turn):
        rect = rectangle(frame["width"], frame["height"], tile)
        image = prepare(frame["path"], rect)
        grounding = self.grounding and tile >= 0
        prompt = OVERVIEW if tile == -1 else grounding_format.INSPECT if grounding else INSPECT
        body = {"model": MODEL, "reasoning": {"effort": "minimal"}, "max_output_tokens": LIMIT,
                "input": [{"role": "user", "content": [
                    {"type": "input_text", "text": prompt},
                    {"type": "input_image", "image_url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}]}]}
        if grounding:
            body["text"] = {"format": grounding_format.MARKS}
        try:
            input_tokens = self.within_rate_limits(self.api.count, body)
        except Lost as lost:
            self.reserve(turn, 0)
            self.record_lost(frame, tile, 0, lost)
            return
        if grounding:
            # Meta's input-token count leaves out the schema, so count each of its characters as a token. That can
            # only overestimate, which keeps the spending cap a guarantee.
            input_tokens += len(json.dumps(body["text"]))
        worst = price(input_tokens, 0, LIMIT)
        self.reserve(turn, worst)
        try:
            reply, started, finished, paid, worst = self.generate(frame, tile, body, worst)
        except Lost:
            return
        usage = reply["usage"]
        answered = dict(rect=rect, response=reply, started=started, finished=finished)
        if grounding:
            event = grounding_format.read_marks(answered)
        else:
            event = interpret(answered, tile)
            converted = grid_points(dict(tile=tile, evidence=event))
            if converted is not None:
                event.pop("failure")
                event["points"] = converted
        call = dict(frame=frame["name"], tile=tile, paid_nanodollars=paid, usage=usage,
                    seconds=round(finished - started, 3), answer=event)
        if tile >= 0:
            (self.out / "crops" / f"{frame['name']}-t{tile}.jpg").write_bytes(image)
            frame["tiles"][tile] = event.get("points")
        else:
            frame["ranking"] = event.get("tiles", [])
            frame["overview"] = "done" if frame["ranking"] else "unreadable"
        self.decide(frame["name"], None if tile < 0 else tile, decision_line(frame["name"], tile, event))
        self.finish(call, worst, failed="failure" in event)

    def check_flags(self, frame, turn):
        """Send all of one frame's detector flags to Ember as numbered crops, and store its verdict on each flag."""
        boxes = [flag["box"] for flag in frame["flags"]]
        with Image.open(frame["path"]) as opened:
            image = opened.convert("RGB")
        body = flag_check.request_body(image, boxes)
        try:
            input_tokens = self.within_rate_limits(self.api.count, body)
        except Lost as lost:
            self.reserve(turn, 0)
            self.record_lost(frame, FLAGS, 0, lost)
            return
        # Meta's input-token count leaves out the schema, so count each of its characters as a token.
        worst = price(input_tokens + len(json.dumps(body["text"])), 0, LIMIT)
        self.reserve(turn, worst)
        try:
            reply, started, finished, paid, worst = self.generate(frame, FLAGS, body, worst)
        except Lost:
            return
        usage = reply["usage"]
        verdicts = flag_check.read_checks(reply, len(boxes))
        crop_images = (part["image_url"] for part in body["input"][0]["content"] if part["type"] == "input_image")
        for number, (flag, verdict, image_url) in enumerate(
                zip(frame["flags"], verdicts or [None] * len(boxes), crop_images, strict=True), 1):
            flag["crop"] = f"crops/{frame['name']}-flag{number}.jpg"
            (self.out / flag["crop"]).write_bytes(base64.b64decode(image_url.split(",", 1)[1]))
            if verdict is None:
                flag["status"] = "unreadable"
            else:
                flag.update(status="kept" if verdict[0] else "dismissed", ember_confidence=verdict[1], what=verdict[2])
        answer = dict(verdicts=verdicts, response=reply, started=started, finished=finished)
        if verdicts is None:
            answer["failure"] = "unusable response"
        call = dict(frame=frame["name"], tile=FLAGS, paid_nanodollars=paid, usage=usage,
                    seconds=round(finished - started, 3), answer=answer)
        self.decide(frame["name"], None, flag_line(frame["name"], frame["flags"]))
        self.finish(call, worst, failed=verdicts is None)

    def generate(self, frame, tile, body, worst, ceiling=None):
        """Keep an independent reservation for each generation that may have been billed."""
        reserved = worst
        ceiling = self.budget if ceiling is None else min(ceiling, self.budget)

        def reserve_retry():
            nonlocal reserved
            with self.lock:
                # Other workers can be waiting for this reservation to settle, so never wait here.
                if self.stopped or self.spent + self.reserved + worst > ceiling:
                    return False
                self.reserved += worst
                reserved += worst
                return True

        started = time.time()
        try:
            reply = self.within_rate_limits(self.api.generate, body, reserve_retry)
        except Lost as lost:
            self.record_lost(frame, tile, reserved, lost)
            raise
        except json.JSONDecodeError as error:
            lost = Lost("generation returned an unreadable response body")
            self.record_lost(frame, tile, reserved, lost)
            raise lost from error
        except Exception as error:
            # A rejected retry still leaves any earlier uncertain attempts chargeable.
            if reserved > worst:
                self.record_lost(frame, tile, reserved - worst, error, reservation=reserved)
            else:
                with self.lock:
                    self.reserved -= reserved
            raise
        finished = time.time()
        try:
            usage = reply["usage"]
            paid = price(usage["input_tokens"], usage["input_tokens_details"]["cached_tokens"], usage["output_tokens"])
        except (KeyError, TypeError, ValueError) as error:
            lost = Lost("generation returned no usable billing information")
            self.record_lost(frame, tile, reserved, lost)
            raise lost from error
        return reply, started, finished, paid + reserved - worst, reserved

    def record_lost(self, frame, tile, worst, lost, reservation=None):
        """Store a lost request as an unreadable overview or tile and carry on. Meta may still bill a request whose
        reply never arrived, so its worst-case cost counts as spent: the spending cap stays a guarantee."""
        call = dict(frame=frame["name"], tile=tile, paid_nanodollars=worst, usage=None, seconds=None,
                    answer=dict(failure=str(lost), lost=True))
        if tile == FLAGS:
            for flag in frame["flags"]:
                flag["status"] = "unreadable"
            self.decide(frame["name"], None, f"{frame['name']}: check of {len(frame['flags'])} detector flags: {lost}")
        elif tile is not None:
            if tile >= 0:
                frame["tiles"][tile] = None
            else:
                frame["ranking"] = []
                frame["overview"] = "unreadable"
            self.decide(frame["name"], None if tile < 0 else tile, decision_line(frame["name"], tile, call["answer"]))
        self.finish(call, worst if reservation is None else reservation, failed=True)

    def decide(self, frame_name, tile, text):
        """Print one decision line as it happens and add it to the decision log, with the tile it concerns, or None
        for a line about the whole frame, and the seconds since the run started."""
        with self.lock:
            print(text, flush=True)
            self.decisions.append(dict(frame=frame_name, tile=tile, text=text,
                                       seconds=round(time.monotonic() - self.started, 3)))

    def finish(self, call, worst, failed):
        """Settle a request: release its worst-case reservation, count what it cost as spent, and add the call to the
        search record and calls.jsonl. The run ends after FAILURE_LIMIT unreadable answers in a row."""
        with self.lock:
            self.reserved -= worst
            self.spent += call["paid_nanodollars"]
            self.lock.notify_all()
            self.calls.append(call)
            self.log.write(json.dumps(call) + "\n")
            self.log.flush()
            if call["paid_nanodollars"] > worst:
                self.stopped = True
                raise RuntimeError("reported usage exceeded the generation reservation")
            self.failures_in_a_row = self.failures_in_a_row + 1 if failed else 0
            if self.failures_in_a_row >= FAILURE_LIMIT:
                self.stopped = True
                raise RuntimeError(f"{FAILURE_LIMIT} unreadable answers in a row")

    def reserve(self, turn, worst):
        """Reserve a request's worst-case cost against the spending cap, in request order.

        When the worst case does not fit beside the requests in flight, wait for them to finish. Stop once it
        does not fit with nothing in flight, which is where a run sending one request at a time would stop.
        """
        with self.lock:
            self.lock.wait_for(lambda: self.stopped or (self.next_turn == turn and (
                self.reserved == 0 or self.spent + self.reserved + worst <= self.budget)))
            if self.stopped:
                raise Stopped()
            if self.spent + worst > self.budget:
                raise OutOfBudget()
            self.reserved += worst
            self.next_turn += 1
            self.lock.notify_all()

    def within_rate_limits(self, method, body, reserve_retry=None):
        """Call Ember, spacing requests out when the rate-limit headers run low. After a 429, every request
        waits at least Retry-After, then a back-off that doubles with each 429 this request meets. A timeout, dropped
        connection or 5xx gets the same back-off; if every try meets one, the request is Lost."""
        transient = None
        for attempt in range(self.tries):
            with self.lock:
                while not self.stopped and self.next_send > (now := time.monotonic()):
                    self.lock.wait(self.next_send - now)
                if self.stopped:
                    if transient is not None and reserve_retry is not None:
                        raise Lost("generation interrupted after an uncertain attempt") from transient
                    raise Stopped()
                if transient is not None and reserve_retry is not None and not reserve_retry():
                    raise Lost("generation retry skipped because another reservation could not be made") from transient
                self.next_send = now + spacing(self.api.limits)
            try:
                return method(body)
            except RateLimited as limited:
                transient = None
                self.back_off(attempt, limited.retry_after or 0)
            except Exception as error:
                if not is_transient(error):
                    raise
                transient = error
                self.back_off(attempt)
        if transient is not None:
            raise Lost(f"request lost after {self.tries} tries: {type(transient).__name__}: {transient}") from transient
        raise RuntimeError(f"Meta answered 429 to {self.tries} tries in a row")

    def back_off(self, attempt, retry_after=0):
        """Hold every request back for retry_after seconds, then a back-off from FIRST_BACKOFF that doubles with
        each try, with up to 50% jitter either way."""
        backoff = FIRST_BACKOFF * 2 ** attempt * random.uniform(0.5, 1.5)
        with self.lock:
            self.next_send = max(self.next_send, time.monotonic() + retry_after + backoff)


def cut_into_seconds(video):
    """Extract one frame per second of the video, numbered by its second: second-00000.jpg, ...

    The frames go in a temporary folder that is removed when the command exits.
    """
    folder = Path(mkdtemp(prefix="open-water-search-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    try:
        subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(video), "-vf", "fps=1", "-qscale:v", "2",
                        "-start_number", "0", str(folder / "second-%05d.jpg")], check=True, capture_output=True, text=True)
    except FileNotFoundError:
        raise SystemExit("Install ffmpeg to search a video flight.")
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"ffmpeg could not cut {video} into frames: {error.stderr.strip()}")
    return folder


def load_frames(folder):
    """The flight's frames in time order. A flight holds one frame per second, so each frame's place is its second."""
    frames = []
    names = set()
    for path in sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")):
        if path.stem.casefold() in names:
            raise SystemExit(f"Duplicate frame name {path.stem} in {folder}. Give each frame a unique filename stem.")
        names.add(path.stem.casefold())
        with Image.open(path) as image:
            width, height = image.size
        frames.append(dict(path=path, name=path.stem, second=len(frames), width=width, height=height,
                           overview="awaiting overview", ranking=[], tiles={}))
    if not frames:
        raise SystemExit(f"No .jpg, .jpeg or .png frames in {folder}")
    return frames


def read_positions(path, frames):
    """Give each frame the drone's position from the operator's position file, where the file has one.

    The file maps frame names to the drone's latitude and longitude in decimal degrees, and may keep the source
    metadata alongside them. A frame that is missing from the file or null in it has no position data.
    """
    try:
        given = json.loads(path.read_text())["frames"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SystemExit(f"{path}: expected a JSON object with a frames map.") from error
    if not isinstance(given, dict):
        raise SystemExit(f"{path}: expected a JSON object with a frames map.")
    for frame in frames:
        position = given.get(frame["name"])
        if position is None:
            continue
        if not isinstance(position, dict):
            raise SystemExit(f"{path}: {frame['name']} needs a latitude and longitude object or null.")
        latitude, longitude = position.get("latitude"), position.get("longitude")
        if not (type(latitude) in (int, float) and type(longitude) in (int, float)
                and -90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise SystemExit(f"{path}: {frame['name']} needs a latitude from -90 to 90 and a longitude from -180 to 180.")
        frame["drone_position"] = position


def run(search, frames, looks):
    """Overview every frame, then give each frame its next ranked close look, one round at a time."""
    search.ask_all([(frame, -1) for frame in frames])
    for round_number in range(looks):
        search.ask_all([(frame, frame["ranking"][round_number]) for frame in frames
                        if round_number < len(frame["ranking"])])


def run_detector(frames, python, device):
    """Run the trained detector over every frame. Returns its boxes.json (per frame, its boxes in frame pixels) and
    the device it ran on.

    The detector is AGPL-3.0 and this tool is MIT, so it runs detector/run_detector.py as its own program with
    python, which needs ultralytics, and imports nothing from it (ADR 0012). It downloads its pinned weights on
    first use.
    """
    folder = Path(mkdtemp(prefix="open-water-search-detector-"))
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    listed = [dict(frame=frame["name"], image=str(frame["path"].resolve()), width=frame["width"], height=frame["height"],
                   sha256=hashlib.sha256(frame["path"].read_bytes()).hexdigest()) for frame in frames]
    (folder / "manifest.json").write_text(json.dumps(dict(frames=listed)))
    advice = ("Set the detector up once with sh detector/setup.sh, or pass --detector-python with a Python that has "
              "ultralytics installed. Nothing was sent to Ember.")
    try:
        subprocess.run([str(python), str(DETECTOR), str(folder / "manifest.json"), str(folder / "out"),
                        "--min-confidence", str(FLAG_CONFIDENCE), "--device", device],
                       check=True, capture_output=True, text=True)
    except FileNotFoundError:
        raise SystemExit(f"{python} was not found. {advice}")
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"The detector failed: {error.stderr.strip()[-1500:]}\n{advice}")
    seal = json.loads((folder / "out" / "seal.json").read_text())
    return json.loads((folder / "out" / "boxes.json").read_text()), seal["model"]["device"]


def run_detector_check(search, frames, photos):
    """Give each frame its detector flags, then send each flagged frame's flags to Ember, up to parallel at once."""
    boxes = {photo["frame"]: photo for photo in photos}
    for frame in frames:
        frame["overview"] = "detector scan"
        frame["flags"] = [dict(box=box[:4], detector_confidence=box[4], status="awaiting check")
                          for box in flag_check.candidates(boxes[frame["name"]])]
    flagged = [frame for frame in frames if frame["flags"]]
    search.decide(None, None, f"detector: {sum(len(frame['flags']) for frame in frames)} flags in "
                              f"{len(flagged)} of {len(frames)} frames")
    search.ask_all([(frame, FLAGS) for frame in flagged])


def tile_containing(width, height, x, y):
    """The 3 x 3 section of the frame holding the point, for naming where a sighting is."""
    for tile in range(9):
        left, top, right, bottom = rectangle(width, height, tile)
        if left <= x <= right and top <= y <= bottom:
            return tile
    raise ValueError(f"({x}, {y}) is outside the {width} x {height} frame")


def flag_entry(frame):
    """A frame's place in the coverage timeline in detector-check mode, and the sightings Ember kept.

    The detector scanned the whole frame, so there are no tiles: the entry lists every flag with Ember's verdict.
    """
    flags, sightings = [], []
    for number, flag in enumerate(frame["flags"], 1):
        flags.append(dict(number=number, **flag))
        if flag["status"] != "kept":
            continue
        x, y = (flag["box"][0] + flag["box"][2]) / 2, (flag["box"][1] + flag["box"][3]) / 2
        sightings.append(dict(frame=frame["name"], second=frame["second"],
                              tile=tile_containing(frame["width"], frame["height"], x, y), x=x, y=y,
                              confidence=flag["ember_confidence"], what=flag["what"], crop=flag["crop"],
                              crop_rect=list(flag_check.crop_square(frame["width"], frame["height"], flag["box"]))))
    entry = dict(second=frame["second"], frame=frame["name"], width=frame["width"], height=frame["height"],
                 overview=frame["overview"], flags=flags)
    return entry, sightings


def search_record(flight, settings, frames, search, ending, seconds):
    """Everything the run found and spent for the flight. The other results are views of this record.

    Sightings are in pixels of the original frame, in flight order and then tile order. Photos per minute
    counts the frames that got their overview, over the seconds the search ran.
    """
    sightings, coverage_timeline = [], []
    for frame in frames:
        if "flags" in frame:
            entry, kept = flag_entry(frame)
            sightings += kept
            if "drone_position" in frame:
                entry["drone_position"] = frame["drone_position"]
            coverage_timeline.append(entry)
            continue
        tiles = []
        for tile in range(9):
            if tile not in frame["tiles"]:
                status = "not checked"
            elif frame["tiles"][tile] is None:
                status = "unreadable"
            else:
                points = frame["tiles"][tile]
                status = "flagged" if points else "checked, no sighting"
                sightings += [dict(frame=frame["name"], second=frame["second"], tile=tile, x=x, y=y, confidence=c,
                                   crop=f"crops/{frame['name']}-t{tile}.jpg")
                              for x, y, c in points]
            tiles.append(dict(tile=tile, name=TILE_NAMES[tile], status=status))
        entry = dict(second=frame["second"], frame=frame["name"], width=frame["width"], height=frame["height"],
                     overview=frame["overview"], ranking=frame["ranking"], tiles=tiles)
        if "drone_position" in frame:
            entry["drone_position"] = frame["drone_position"]
        coverage_timeline.append(entry)
    photos = sum(frame["overview"] != "awaiting overview" for frame in frames)
    placed = sum("drone_position" in frame for frame in coverage_timeline)
    position_data = f"drone position for {placed} of {len(frames)} frames" if placed else "unavailable"
    return dict(flight=dict(source=str(flight), position_data=position_data), settings=settings,
                coverage_timeline=coverage_timeline,
                sightings=sightings, possible_people=possible_people(sightings, coverage_timeline),
                calls=search.calls, decision_log=search.decisions, spent_nanodollars=search.spent, ending=ending,
                seconds=round(seconds, 3), photos_per_minute=round(photos * 60 / seconds, 1))


def possible_people(sightings, coverage_timeline):
    """Merge the flight's sightings into possible people, numbered in the order they were first seen.

    A sighting joins the nearest possible person last seen one or two seconds earlier within 10% of the frame
    width of that last sighting. Otherwise it starts a new possible person, so a gap of more than two seconds
    splits one. A possible person takes at most one sighting per second, so two sightings in one frame stay two
    possible people. Within a second, the most confident sightings join first.
    """
    widths = {frame["frame"]: frame["width"] for frame in coverage_timeline}
    people = []
    for second, in_this_second in groupby(sightings, key=lambda s: s["second"]):
        can_join = [person for person in people if second - person[-1]["second"] <= MERGE_SECONDS]
        for sighting in sorted(in_this_second, key=lambda s: -s["confidence"]):
            reach = MERGE_DISTANCE * widths[sighting["frame"]]
            near = [person for person in can_join if separation(person[-1], sighting) <= reach]
            if near:
                person = min(near, key=lambda person: separation(person[-1], sighting))
                can_join.remove(person)
            else:
                person = []
                people.append(person)
            person.append(sighting)
    merged = []
    timeline = {frame["frame"]: frame for frame in coverage_timeline}
    for number, person in enumerate(people, 1):
        last = person[-1]
        # Where the possible person was last seen, in pixels of that frame.
        position = dict(frame=last["frame"], x=last["x"], y=last["y"], section=TILE_NAMES[last["tile"]])
        drone = timeline[last["frame"]].get("drone_position")
        if drone:
            position["drone_position_at_sighting"] = dict(latitude=drone["latitude"], longitude=drone["longitude"])
        possible_person = dict(number=number, first_seen_second=person[0]["second"], last_seen_second=last["second"],
                               first_frame=person[0]["frame"], last_frame=last["frame"], position=position,
                               confidence=max(s["confidence"] for s in person), sightings=person)
        possible_person["handoff_message"] = handoff_message(possible_person, coverage_timeline)
        merged.append(possible_person)
    return merged


def separation(first, second):
    return math.dist((first["x"], first["y"]), (second["x"], second["y"]))


def handoff_message(person, coverage_timeline):
    """The fixed-format message a dispatcher reads to a boat crew, written from the search record without Ember.

    A section that never got a close look, or whose close look could not be read, is uninspected water.

    The flight data gives the drone's position but no camera field of view, and its altitude is measured from the
    takeoff point, so the person's own coordinates would be a guess. The message gives where the drone was.
    """
    position = person["position"]
    frame = next(frame for frame in coverage_timeline if frame["frame"] == position["frame"])
    if "flags" in frame:
        counts = Counter(flag["status"] for flag in frame["flags"])
        spots = f'{len(frame["flags"])} {"spot" if len(frame["flags"]) == 1 else "spots"}'
        coverage = (f'Ember described it as "{person["sightings"][-1]["what"]}". The detector flagged {spots} in '
                    f'that frame, and Ember kept {counts["kept"]} and dismissed {counts["dismissed"]}.')
        if counts["unreadable"]:
            coverage += f' {counts["unreadable"]} could not be read.'
    else:
        uninspected = sum(tile["status"] in ("not checked", "unreadable") for tile in frame["tiles"])
        coverage = f"{uninspected} of the 9 sections of that frame are uninspected water."
    where = ""
    if "drone_position_at_sighting" in position:
        drone = position["drone_position_at_sighting"]
        where = (f" Drone position at sighting latitude {drone['latitude']:.5f}, longitude {drone['longitude']:.5f}."
                 " The person's own position could not be worked out from the flight data.")
    elif any("drone_position" in frame for frame in coverage_timeline):
        where = " No position data for that frame."
    return (f"Possible person {person['number']}. First seen {flight_time(person['first_seen_second'])}, "
            f"last seen {flight_time(person['last_seen_second'])} into the flight, "
            f"in the {position['section']} section of {position['frame']}.{where} "
            f"Confidence {person['confidence']:.2f}. {coverage}")


def flight_time(second):
    return f"{second // 60}:{second % 60:02}"


AGENT_LOOKS = 4
AGENT_PROMPT = ("Search this drone frame for people swimming or floating in the water. The image is the overview of "
                "the whole frame, divided into a 3 x 3 grid of tiles numbered 0 to 8 in row-major order from the top "
                "left. Look closer at the tiles most likely to hold a person, at most 4. Report each person you see "
                "in a close look, then move to the next frame.")
AGENT_TOOLS = [
    {"type": "function", "name": "look_closer", "strict": True,
     "description": "Open a close look at one tile of this frame. The close look arrives as the next image. "
                    "At most 4 close looks per frame.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["tile"],
                    "properties": {"tile": {"type": "integer", "description": "tile number, 0 to 8"}}}},
    {"type": "function", "name": "report_sighting", "strict": True,
     "description": "Report a person swimming or floating in the water in a close look you have received. Give the "
                    "point on a 0 to 1,000 grid over that close look's image, with (0,0) at the top left, x across "
                    "and y down, and a confidence from 0 to 1.",
     "parameters": {"type": "object", "additionalProperties": False, "required": ["tile", "x", "y", "confidence"],
                    "properties": {"tile": {"type": "integer"}, "x": {"type": "number"}, "y": {"type": "number"},
                                   "confidence": {"type": "number"}}}},
    {"type": "function", "name": "move_to_next_frame", "strict": True,
     "description": "Finish this frame and move to the next one.",
     "parameters": {"type": "object", "additionalProperties": False, "required": [], "properties": {}}},
]


def run_agent(search, frames):
    """Give each frame one conversation in which Ember searches it through tool calls.

    Frame n of the flight may spend up to n equal shares of the spending cap, less what earlier frames spent, so
    any unused share carries forward.
    """
    note = "This is the first frame of the flight."
    for index, frame in enumerate(frames):
        search_frame(search, frame, note, earned=search.budget * (index + 1) // len(frames))
        note = previous_frame_note(frame)


def search_frame(search, frame, note, earned):
    """Run one frame's conversation until Ember moves on, or the frame's earned share cannot cover the next request.

    A tile counts as checked only once a request carrying its close look has been answered. A lost request leaves
    the close looks it carried unreadable, or the overview when it was the frame's first, and the search moves on.
    """
    name = frame["name"]
    overview = prepare(frame["path"], rectangle(frame["width"], frame["height"], -1))
    conversation = [user_message(AGENT_PROMPT + " " + note, overview)]
    opened = []  # (tile, image) of every close look this frame has opened, in order
    answered = 0  # how many of them went out in requests that Ember answered
    while True:
        body = {"model": MODEL, "reasoning": {"effort": "minimal"}, "max_output_tokens": LIMIT,
                "tools": AGENT_TOOLS, "input": conversation}
        try:
            reply = agent_request(search, frame, body, earned)
        except Lost as lost:
            if frame["overview"] == "awaiting overview":
                frame["overview"] = "unreadable"
            for tile, _ in opened[answered:]:
                frame["tiles"][tile] = None
            search.decide(name, None, f"{name}: {lost}, so the search moves to the next frame")
            return
        if reply is None:
            search.decide(name, None,
                          f"{name}: its share of the spending cap is spent, so the search moves to the next frame")
            return
        frame["overview"] = "done"
        for tile, _ in opened[answered:]:
            frame["tiles"].setdefault(tile, [])
        answered = len(opened)
        calls = tool_calls_in(reply)
        if not calls:
            search.decide(name, None, f"{name}: Ember answered without a tool call, so the search moves to the next frame")
            return
        conversation += reply["output"]
        for call in calls:
            output = tool_step(search, frame, call, opened)
            if output is None:
                return
            conversation.append({"type": "function_call_output", "call_id": call["call_id"], "output": output})
        conversation += [user_message(f"Close look at tile {tile} of this frame.", image)
                         for tile, image in opened[answered:]]


# What Ember's arguments can get wrong. A tool call that meets one is refused, and Ember is told why.
REFUSALS = (ValueError, TypeError, KeyError, AttributeError)


def tool_step(search, frame, call, opened):
    """Carry out one of Ember's tool calls on the frame and print what it did, or why it was refused.

    Returns the output for Ember, or None once Ember moves to the next frame.
    """
    name = frame["name"]
    try:
        arguments = json.loads(call["arguments"])
        tile = arguments.get("tile")
        if call["name"] == "move_to_next_frame":
            search.decide(name, None, f"{name}: move to the next frame")
            return None
        if type(tile) is not int or tile not in range(9):
            raise ValueError("tile must be a whole number from 0 to 8")
        if call["name"] not in TOOL_STEPS:
            raise ValueError("there is no such tool")
    except REFUSALS as refusal:
        search.decide(name, None, f"{name}: {call['name']} refused: {refusal}")
        return f"Refused: {refusal}."
    verb, step = TOOL_STEPS[call["name"]]
    action = f"{verb} the {TILE_NAMES[tile]} tile ({tile})"
    try:
        detail, output = step(search, frame, tile, arguments, opened)
    except REFUSALS as refusal:
        search.decide(name, tile, f"{name}: {action} refused: {refusal}")
        return f"Refused: {refusal}."
    search.decide(name, tile, f"{name}: {action}{detail}")
    return output


def look_closer(search, frame, tile, arguments, opened):
    """Open a close look at the tile. Its image goes to Ember with the next request."""
    if len(opened) == AGENT_LOOKS:
        raise ValueError(f"this frame has had its {AGENT_LOOKS} close looks")
    image = prepare(frame["path"], rectangle(frame["width"], frame["height"], tile))
    (search.out / "crops" / f"{frame['name']}-t{tile}.jpg").write_bytes(image)
    opened.append((tile, image))
    return "", f"The close look at tile {tile} follows."


def report_sighting(search, frame, tile, arguments, opened):
    """Record a sighting at a point on the 0-1,000 grid of a close look Ember has received."""
    x, y, confidence = arguments["x"], arguments["y"], arguments["confidence"]
    if tile not in frame["tiles"]:
        raise ValueError("you have not received a close look at that tile")
    if not all(type(n) in (int, float) for n in (x, y, confidence)) or not 0 <= confidence <= 1:
        raise ValueError("x and y must be numbers and confidence a number from 0 to 1")
    left, top, right, bottom = rectangle(frame["width"], frame["height"], tile)
    point = [grounding_format.to_frame(x, left, right), grounding_format.to_frame(y, top, bottom), confidence]
    frame["tiles"][tile].append(point)
    return f" at x {point[0]:.0f}, y {point[1]:.0f}, confidence {confidence:.2f}", "Sighting recorded."


# Each tool that works on one tile: how a printed line names what it asked for, and the step that carries it out.
TOOL_STEPS = {"look_closer": ("look closer at", look_closer), "report_sighting": ("report a sighting in", report_sighting)}


def user_message(text, image):
    return {"role": "user", "content": [
        {"type": "input_text", "text": text},
        {"type": "input_image", "image_url": "data:image/jpeg;base64," + base64.b64encode(image).decode()}]}


def agent_request(search, frame, body, earned):
    """Send one turn of a frame's conversation and return Ember's reply, or None when the turn's worst-case cost
    does not fit in what the frame has earned. Raise OutOfBudget when it does not fit in the spending cap.

    The request goes through the same rate-limit pacing and spending-cap reservation as the fixed method's. Agent
    mode sends one request at a time, so each request takes the next turn. A request lost on every try is recorded
    as the fixed method records one, then raises Lost.
    """
    try:
        # The token counter does not include tool definitions.
        input_tokens = search.within_rate_limits(search.api.count, body) + len(json.dumps(body["tools"]))
    except Lost as lost:
        search.record_lost(frame, None, 0, lost)
        raise
    worst = price(input_tokens, 0, LIMIT)
    committed = search.spent + worst
    if committed <= search.budget and committed > earned:
        return None
    search.reserve(search.next_turn, worst)
    reply, started, finished, paid, worst = search.generate(frame, None, body, worst, ceiling=earned)
    usage = reply["usage"]
    call = dict(frame=frame["name"], paid_nanodollars=paid, usage=usage, seconds=round(finished - started, 3),
                response=reply)
    search.finish(call, worst, failed=not tool_calls_in(reply))
    return reply


def tool_calls_in(reply):
    """Ember's tool calls in a completed reply. An unfinished reply counts as unreadable, with none."""
    if reply.get("status") != "completed":
        return []
    return [item for item in reply.get("output", []) if item.get("type") == "function_call"]


def previous_frame_note(frame):
    """One line about the frame's sightings, for the next frame's conversation."""
    opened = len(frame["tiles"])
    sightings = [(tile, confidence) for tile, points in sorted(frame["tiles"].items())
                 for _, _, confidence in points or []]
    if not sightings:
        return f"Previous frame: no sightings, with close looks at {opened} of 9 tiles."
    listed = " and ".join(f"the {TILE_NAMES[tile]} tile at confidence {confidence:.2f}" for tile, confidence in sightings)
    return (f"Previous frame: {'a sighting' if len(sightings) == 1 else 'sightings'} in {listed}, "
            f"with close looks at {opened} of 9 tiles.")


def reviewer_queue(record):
    """Up to five sightings per frame, ranked across the flight by confidence."""
    sizes = {frame["frame"]: (frame["width"], frame["height"]) for frame in record["coverage_timeline"]}
    queue = []
    for name, sightings in groupby(record["sightings"], key=lambda s: s["frame"]):
        for s in sorted(sightings, key=lambda s: -s["confidence"])[:REVIEW_LIMIT]:
            # A close look's crop is its tile. A detector flag's crop is the square Ember checked around it.
            left, top, right, bottom = s.get("crop_rect") or rectangle(*sizes[name], s["tile"])
            item = dict(frame=name, tile=s["tile"], tile_name=TILE_NAMES[s["tile"]],
                        x=round(s["x"], 1), y=round(s["y"], 1), confidence=s["confidence"], crop=s["crop"],
                        crop_x=(s["x"] - left) / (right - left), crop_y=(s["y"] - top) / (bottom - top))
            if "what" in s:
                item["what"] = s["what"]
            queue.append(item)
    queue.sort(key=lambda s: -s["confidence"])
    for rank, sighting in enumerate(queue, 1):
        sighting["rank"] = rank
    return queue


def save_frames(out, frames):
    """Save a reduced copy of each frame for the report page."""
    for frame in frames:
        with Image.open(frame["path"]) as image:
            thumbnail = image.convert("RGB")
            thumbnail.thumbnail((1400, 1400))
            thumbnail.save(out / "frames" / f"{frame['name']}.jpg", quality=85)


def drone_positions(record):
    """The report's section on where the drone was, with a map only of the frames that have position data.

    The map is north up with no background. Distances come from a flat-earth approximation around the first
    position, which holds over the few kilometres of one flight.
    """
    placed = [frame for frame in record["coverage_timeline"] if "drone_position" in frame]
    if not placed:
        return "<h2>Drone positions</h2><p>No position data came with this flight, so this report shows no coordinates or map.</p>"
    origin = placed[0]["drone_position"]
    metres_per_degree_east = METRES_PER_DEGREE_EAST * math.cos(math.radians(origin["latitude"]))
    east = [(frame["drone_position"]["longitude"] - origin["longitude"]) * metres_per_degree_east for frame in placed]
    north = [(frame["drone_position"]["latitude"] - origin["latitude"]) * METRES_PER_DEGREE_NORTH for frame in placed]
    # Fit the positions into a 600 x 400 drawing with a 40-unit margin, showing at least 50 metres each way.
    scale = min(520 / max(max(east) - min(east), 50), 320 / max(max(north) - min(north), 50))
    middle_east, middle_north = (max(east) + min(east)) / 2, (max(north) + min(north)) / 2
    last_seen = {}
    for person in record["possible_people"]:
        last_seen.setdefault(person["position"]["frame"], []).append(str(person["number"]))
    plain, yellow = [], []
    for frame, metres_east, metres_north in zip(placed, east, north):
        x = 300 + (metres_east - middle_east) * scale
        y = 200 - (metres_north - middle_north) * scale
        if frame["frame"] in last_seen:
            yellow.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="#ffdd75" stroke="#172f2e"><title>'
                          f'{html.escape(frame["frame"])}, possible person {", ".join(last_seen[frame["frame"]])}</title></circle>')
        else:
            plain.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="#1b594c">'
                         f'<title>{html.escape(frame["frame"])}</title></circle>')
    missing = len(record["coverage_timeline"]) - len(placed)
    return (f'<h2>Drone positions</h2><p>Where the drone was for each frame with position data, north up. Yellow dots '
            f'mark the frames where a possible person was last seen. The positions span '
            f'{max(east) - min(east):,.0f} m east to west and {max(north) - min(north):,.0f} m north to south. '
            f'{missing} of {len(record["coverage_timeline"])} frames have no position data and are not on the map.</p>'
            f'<svg viewBox="0 0 600 400" role="img" aria-label="Drone positions, north up" '
            f'style="display: block; width: 100%; max-width: 50rem; background: #e6ebe3;">'
            f'{"".join(plain + yellow)}</svg>')


DETECTOR_REPORT_CSS = """.what { font-style: italic; }
.flag { position: absolute; box-sizing: border-box; border: 2px solid #f5f3eb; }
.flag em { position: absolute; left: 100%; top: 0; font: 700 .7rem/1 system-ui; font-style: normal; color: #172f2e; background: #f5f3eb; padding: .1rem .2rem; }
.verdicts { margin: .4rem 0 0; padding-left: 1.6rem; font-size: .9rem; }
.flag.kept { border: 3px solid #ffdd75; }
.flag.unreadable { border: 2px dashed #ff8a3d; }
.dismissed { list-style: none; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(12rem, 1fr)); gap: 1rem; }
.dismissed img { display: block; width: 100%; height: auto; }
.dismissed p { font-size: .85rem; overflow-wrap: anywhere; }
"""


def tile_map(frame):
    """The frame's nine tiles, each shaded by what happened to it, and a note on how many never got a close look."""
    esc = html.escape
    cells = "".join(
        f'<span class="tile {t["status"].split(",")[0].replace(" ", "-")}" style="left:{100 * (t["tile"] % 3) / 3:.4f}%;top:{100 * (t["tile"] // 3) / 3:.4f}%">'
        f'<em>{esc(t["status"])}</em></span>' for t in frame["tiles"])
    unchecked = sum(t["status"] == "not checked" for t in frame["tiles"])
    if frame["overview"] == "done":
        note = f"{unchecked} of 9 tiles never got a close look."
    else:
        note = "Awaiting an overview." if frame["overview"] == "awaiting overview" else "Ember's overview could not be read, so no tile got a close look."
    return cells, note, ""


def flag_map(frame):
    """The detector's flags drawn on the frame and numbered, a note on how many Ember kept, and Ember's verdict on
    each numbered flag in its own words."""
    esc = html.escape
    boxes, verdicts = [], []
    for number, flag in enumerate(frame["flags"], 1):
        x1, y1, x2, y2 = flag["box"]
        boxes.append(f'<span class="flag {flag["status"]}" style="left:{100 * x1 / frame["width"]:.2f}%;'
                     f'top:{100 * y1 / frame["height"]:.2f}%;width:{100 * (x2 - x1) / frame["width"]:.2f}%;'
                     f'height:{100 * (y2 - y1) / frame["height"]:.2f}%"><em>{number}</em></span>')
        if flag["status"] == "unreadable":
            verdict = "check could not be read"
        else:
            verdict = f'{"keep" if flag["status"] == "kept" else "dismiss"} {flag["ember_confidence"]:.2f}, <i>“{esc(flag["what"])}”</i>'
        verdicts.append(f'<li>{verdict} · detector {flag["detector_confidence"]:.2f}</li>')
    counts = Counter(flag["status"] for flag in frame["flags"])
    spots = f"{len(frame['flags'])} {'spot' if len(frame['flags']) == 1 else 'spots'}"
    note = (f"The detector scanned the whole frame and flagged {spots}. "
            f"Ember kept {counts['kept']} and dismissed {counts['dismissed']}.")
    if counts["unreadable"]:
        note += f" {counts['unreadable']} could not be read."
    return "".join(boxes), note, f'<ol class="verdicts">{"".join(verdicts)}</ol>' if verdicts else ""


def dismissed_flags(coverage):
    """Every flag Ember dismissed, with its crop and words, so a reviewer can reopen it."""
    esc = html.escape
    items = "".join(
        f'<li><a href="#{esc(frame["frame"])}"><img src="{esc(flag["crop"])}" alt="Crop Ember dismissed in {esc(frame["frame"])}"></a>'
        f'<p class="muted">{esc(frame["frame"])} · detector {flag["detector_confidence"]:.2f}</p><p class="what">Ember: “{esc(flag["what"])}”, {flag["ember_confidence"]:.2f}</p></li>'
        for frame in coverage for flag in frame["flags"] if flag["status"] == "dismissed")
    return ("<h2>Flags Ember dismissed</h2><p>Ember can be wrong. Each of these was a detector flag that Ember said "
            "holds no person. Open one to check it yourself.</p>"
            f'<ol class="dismissed">{items or "<li><p>None.</p></li>"}</ol>')


def write_report(out, record):
    queue = reviewer_queue(record)
    coverage = record["coverage_timeline"]
    detector_check = any("flags" in frame for frame in coverage)
    has_positions = any("drone_position" in frame for frame in coverage)
    stopped = record["ending"]["reason"]
    esc = html.escape
    cards = "".join(
        f'<li><a href="#{esc(s["frame"])}"><span class="photo"><img src="{esc(s["crop"])}" alt="{"Crop Ember checked in" if "what" in s else "Close look at"} the {esc(s["tile_name"])} tile of {esc(s["frame"])}">'
        f'<span class="pin" style="left:{100 * s["crop_x"]:.2f}%;top:{100 * s["crop_y"]:.2f}%"></span></span></a>'
        f'<p><b>#{s["rank"]}</b> {esc(s["frame"])} · {esc(s["tile_name"])} · confidence {s["confidence"]:.2f}</p>'
        + (f'<p class="what">Ember: “{esc(s["what"])}”</p>' if "what" in s else "") + '</li>'
        for s in queue) or "<li><p>No sightings to review.</p></li>"
    handoffs = "".join(
        f'<li><p><a href="handoffs/handoff-{p["number"]}.html"><b>Possible person {p["number"]}</b> · open the crew '
        f'reply file</a></p><p>{esc(p["handoff_message"])}</p></li>'
        for p in record["possible_people"]) or "<li><p>No possible people to hand off.</p></li>"
    maps = []
    for frame in coverage:
        if "flags" in frame:
            cells, note, verdicts = flag_map(frame)
        else:
            cells, note, verdicts = tile_map(frame)
        pins = "".join(
            f'<span class="pin" style="left:{100 * s["x"] / frame["width"]:.2f}%;top:{100 * s["y"] / frame["height"]:.2f}%"></span>'
            for s in queue if s["frame"] == frame["frame"])
        if "drone_position" in frame:
            drone = frame["drone_position"]
            note += f" Drone position latitude {drone['latitude']:.5f}, longitude {drone['longitude']:.5f}."
        elif has_positions:
            note += " No position data for this frame."
        maps.append(f'<section id="{esc(frame["frame"])}"><h3>{esc(frame["frame"])}</h3><p>{note}</p>'
                    f'<div class="photo"><img src="frames/{esc(frame["frame"])}.jpg" alt="{esc(frame["frame"])} with its coverage map">{cells}{pins}</div>{verdicts}</section>')
    status = f"Stopped early: {esc(stopped)}." if stopped else "Finished."
    if detector_check:
        extra_css, dismissed = DETECTOR_REPORT_CSS, dismissed_flags(coverage)
        intro = ("Each card shows the crop Ember checked around a detector flag, with its mark and its words. Open a card "
                 "to see the flag on the full frame. The detector can miss people, and Ember can dismiss one, so the "
                 "flags it dismissed are listed after the map.")
        legend = ("The detector scanned every frame whole. Yellow boxes are flags Ember kept, white boxes flags it "
                  "dismissed, and dashed boxes flags whose check could not be read. Each box carries Ember's words.")
    else:
        extra_css, dismissed = "", ""
        intro = ("Each card shows the close look Ember received, with its mark. Open a card to see that mark on the full "
                 "frame. Water Ember checked without reporting anyone can still hold a swimmer, and shaded tiles never "
                 "got a close look.")
        legend = ("Yellow tiles hold a sighting. Blue tiles were checked with nothing reported. Shaded tiles are water "
                  "nobody has looked at closely yet.")
    (out / "report.html").write_text(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Reviewer queue · Open Water Search</title>
<style>
:root {{ color: #172f2e; background: #f5f3eb; font: 16px/1.5 system-ui, sans-serif; }}
body {{ margin: 0 auto; padding: 1.5rem; max-width: 80rem; }}
h1 {{ font: 400 2.4rem/1.1 Georgia, serif; margin: 0 0 .4rem; }}
h2 {{ margin: 2rem 0 .3rem; }} h3 {{ margin: 1.4rem 0 .2rem; }}
p {{ margin: .2rem 0 .6rem; max-width: 70ch; }}
a {{ color: #1b594c; }}
.muted {{ color: #48605b; }}
.queue {{ list-style: none; padding: 0; display: grid; grid-template-columns: repeat(auto-fill, minmax(18rem, 1fr)); gap: 1rem; }}
.queue a {{ display: block; }}
.photo {{ position: relative; display: block; background: #203e38; }}
.photo img {{ display: block; width: 100%; height: auto; }}
.pin {{ position: absolute; width: 18px; height: 18px; transform: translate(-50%, -50%); border: 3px solid #fff; border-radius: 50%; box-shadow: 0 0 0 1px #172f2e; }}
.tile {{ position: absolute; width: 33.3333%; height: 33.3333%; box-sizing: border-box; border: 1px solid #f5f3eb80; }}
.tile em {{ position: absolute; left: 4px; bottom: 4px; font: 600 .72rem/1.2 system-ui; font-style: normal; color: #172f2e; background: #f5f3ebd9; padding: .1rem .3rem; }}
.maps {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 32rem), 1fr)); gap: 0 1.5rem; }}
.tile.not-checked {{ background: #0f1f1d59; }}
.tile.not-checked em {{ background: #0f1f1d; color: #f5f3eb; }}
.tile.flagged {{ border: 3px solid #ffdd75; }}
.tile.checked {{ border: 2px solid #8ce8ec; }}
.tile.unreadable {{ border: 2px dashed #ff8a3d; }}
.handoffs {{ padding-left: 1.6rem; }} .handoffs li {{ margin-bottom: .8rem; }} .handoffs p {{ margin: .1rem 0; }}
{extra_css}</style></head><body>
<h1>Reviewer queue</h1>
<p class="muted">{len(coverage)} frames · {len(queue)} sightings to review · {dollars(record["spent_nanodollars"])} spent on Muse Ember. {status}</p>
<p>{intro}</p>
<h2>Handoffs for the crew</h2>
<p>Send each file to a boat crew. It opens offline. The crew pins who they see on the unmarked frame or asks for
another cue, then saves the file and sends it back. Open their saved file to see their pin next to your sighting.</p>
<ol class="handoffs">{handoffs}</ol>
<h2>Sightings, highest confidence first</h2>
<ol class="queue">{cards}</ol>
<h2>Coverage map</h2>
<p>{legend}</p>
<div class="maps">{"".join(maps)}</div>
{dismissed}{drone_positions(record)}
</body></html>
""")


def main(arguments=None, api=None, detect=None):
    """Run the command. Offline tests pass a simulated Ember as api, and for detector-check mode a stand-in detector
    as detect, which takes the frames and returns boxes.json. Otherwise it calls Meta with MODEL_API_KEY and runs
    detector/run_detector.py."""
    parser = argparse.ArgumentParser(description="Search a drone flight for swimmers with Muse Ember.")
    parser.add_argument("frames", type=Path, metavar="flight",
                        help="video file of the flight, or folder of its .jpg, .jpeg or .png photos, one per second")
    parser.add_argument("--out", type=Path, required=True, help="new folder for the results")
    parser.add_argument("--budget", type=float, default=0.05, help="most to spend on Ember, in dollars (default 0.05)")
    parser.add_argument("--looks", type=int, default=2, choices=range(0, 10), metavar="0-9",
                        help="close looks per frame after its overview (default 2)")
    parser.add_argument("--parallel", type=int, default=8, choices=range(1, 9), metavar="1-8",
                        help="most requests to Ember at once (default 8)")
    parser.add_argument("--format", choices=("grounding", "frozen"), default="grounding",
                        help="how close looks ask for marks: Meta's 0-1,000 grounding format with a JSON schema "
                             "(default), or the frozen prompts of the published one-zoom runs")
    parser.add_argument("--mode", choices=("detector-check", "fixed", "agent"), default="detector-check",
                        help="detector-check (default), where a trained detector flags every frame and Ember checks "
                             "each flag; or one of the earlier searches in which Ember picks where to zoom: fixed, "
                             "with an overview and ranked close looks, or agent, through tool calls with up to 4 "
                             "close looks per frame. --looks and --format apply to fixed only, and --parallel to "
                             "detector-check and fixed")
    parser.add_argument("--detector-python", type=Path,
                        default=DETECTOR_PYTHON if DETECTOR_PYTHON.exists() else Path(sys.executable),
                        help="for detector-check: a Python with ultralytics installed, which runs "
                             "detector/run_detector.py (default: detector-venv/bin/python from detector/setup.sh "
                             "when it exists, otherwise this Python)")
    parser.add_argument("--detector-device", default="auto",
                        help="for detector-check: where the detector runs, auto (default: an NVIDIA GPU, then an "
                             "Apple GPU, then the CPU), cuda device number, mps or cpu")
    parser.add_argument("--retries", type=int, default=1, choices=range(0, 8), metavar="0-7",
                        help="times to retry a request after a 429 rate-limit reply, a timeout, a dropped connection "
                             "or a 5xx reply (default 1)")
    parser.add_argument("--key-file", type=Path, help="file holding the Meta Model API key, instead of MODEL_API_KEY")
    parser.add_argument("--positions", type=Path,
                        help="JSON file of the drone's latitude and longitude for each frame, keyed by frame name")
    args = parser.parse_args(arguments)
    # Only a run that calls Meta spends money, so only it reserves against the spending ledger.
    paid = api is None
    if api is None:
        if args.key_file:
            os.environ["MODEL_API_KEY"] = args.key_file.read_text().strip()
        if not os.environ.get("MODEL_API_KEY"):
            raise SystemExit("Set MODEL_API_KEY or pass --key-file.")
        api = Ember()
    if not 0 < args.budget <= 9:
        raise SystemExit("--budget must be more than $0 and at most $9.")
    if not args.frames.exists():
        raise SystemExit(f"Flight input does not exist: {args.frames}")
    if args.out.exists():
        raise SystemExit(f"{args.out} already exists. Give --out a new folder.")
    frames = load_frames(cut_into_seconds(args.frames) if args.frames.is_file() else args.frames)
    if args.positions:
        read_positions(args.positions, frames)
    budget = round(args.budget * NANO)
    ledger_run = ledger.reserve(budget, args.out) if paid else None
    if paid and ledger_run is None:
        print(f"No spending ledger at {ledger.path()}, so this run is limited only by its --budget. "
              f"To cap every paid run together: python3 probe/ledger.py init --cap DOLLARS")
    search = None
    try:
        search = search_flight(args, api, detect, frames, budget)
    finally:
        if ledger_run is not None and search is not None:
            # Calls still in flight may yet be billed, so their worst case counts as spent.
            print(ledger.settle(ledger_run, search.spent + search.reserved))
        elif ledger_run is not None and not args.out.exists():
            # The run stopped before its first Ember request, for example when the detector failed.
            print(ledger.settle(ledger_run, 0))
        elif ledger_run is not None:
            print(f"The run stopped unexpectedly, so its whole budget stays reserved in the spending ledger. "
                  f"Release what it did not spend with python3 probe/ledger.py settle {args.out}")
    # A budget stop is a normal ending. A failed request is not, so scripts and agents can tell from the exit status.
    if search.ending["outcome"] == "failed":
        raise SystemExit(1)


def search_flight(args, api, detect, frames, budget):
    """Run the chosen search over the flight and write its results. Returns the finished search."""
    detector_seconds = 0
    detector_device = args.detector_device
    if args.mode == "detector-check":
        # The detector runs before any Ember call, so a missing ultralytics stops the run before it spends anything.
        if detect is None:
            def detect(frames):
                nonlocal detector_device
                photos, detector_device = run_detector(frames, args.detector_python, args.detector_device)
                return photos
        detector_started = time.monotonic()
        photos = detect(frames)
        detector_seconds = time.monotonic() - detector_started
    args.out.mkdir(parents=True, exist_ok=False)
    (args.out / "crops").mkdir()
    (args.out / "frames").mkdir()
    search = Search(api, budget, args.out, args.parallel, grounding=args.format == "grounding", retries=args.retries)
    ending = dict(outcome="finished", reason=None)
    try:
        if args.mode == "agent":
            run_agent(search, frames)
        elif args.mode == "detector-check":
            (args.out / "detector-boxes.json").write_text(json.dumps(photos))
            run_detector_check(search, frames, photos)
        else:
            run(search, frames, args.looks)
    except OutOfBudget:
        ending = dict(outcome="spending cap", reason="the next request could have exceeded the budget")
    except Exception as error:
        ending = dict(outcome="failed", reason=f"{type(error).__name__}: {error}")
    seconds = time.monotonic() - search.started + detector_seconds
    search.log.close()
    settings = dict(model=MODEL, mode=args.mode, looks=args.looks, format=args.format, parallel=args.parallel,
                    retries=args.retries, spending_cap_nanodollars=budget)
    if args.mode == "detector-check":
        settings["detector"] = dict(program="detector/run_detector.py", min_confidence=FLAG_CONFIDENCE,
                                    most_flags_per_frame=flag_check.MAX_CANDIDATES, device=detector_device,
                                    seconds=round(detector_seconds, 3))
    record = search_record(args.frames, settings, frames, search, ending, seconds)
    (args.out / "search-record.json").write_text(json.dumps(record, indent=2))
    queue = reviewer_queue(record)
    (args.out / "queue.json").write_text(json.dumps(queue, indent=2))
    (args.out / "coverage.json").write_text(json.dumps(record["coverage_timeline"], indent=2))
    save_frames(args.out, frames)
    crew_reply.write_all(args.out, record)
    write_report(args.out, record)
    for person in record["possible_people"]:
        print(person["handoff_message"])
    if record["possible_people"]:
        print(f"Crew reply files, one per possible person: {args.out / 'handoffs'}")
    how_it_ended = "Stopped early: " + ending["reason"] if ending["reason"] else "Finished."
    print(f"{len(frames)} frames, {len(queue)} sightings, {dollars(search.spent)} spent. {how_it_ended} "
          f"Search record: {args.out / 'search-record.json'}. Open {args.out / 'report.html'}")
    search.ending = ending
    return search


if __name__ == "__main__":
    main()
