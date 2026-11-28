"""Write the crew reply file for each handoff: one HTML file that opens offline, with no network, and carries the
exchange between the drone operator and a boat crew.

    python probe/crew_reply.py RESULTS_DIR [--attribution TEXT]

open_water_search.py writes one file per possible person into RESULTS_DIR/handoffs as the run ends, and this command
writes them again for an existing results folder. Each file embeds the handoff message, the full frame and the
close-up Ember checked. The crew opens it, says "I see them" and pins that person on the unmarked frame, or asks for
another cue, then saves the file and sends it back. The operator opens the saved file and sees the crew's pin next to
the sighting, how far apart they are in frame pixels, and whether the pin lies nearer another possible person in the
same frame. The operator can answer with another cue and save the file for the crew again. The saved file keeps every
message in order.
"""
import argparse
import base64
import html
import json
from pathlib import Path


def data_uri(folder, relative):
    """A JPEG inside the results folder as a data URI. Raises ValueError for a path outside the folder."""
    path = (folder / relative).resolve()
    if not path.is_relative_to(folder.resolve()):
        raise ValueError("The image must be inside the recorded flight folder")
    return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def clock(second):
    return f"{second // 60}:{second % 60:02}"


def handoff_data(record, number):
    """What the crew reply page needs to know about one handoff: its last sighting in frame pixels, the detector's
    box around it when there is one, and the other possible people last seen in the same frame."""
    person = next((p for p in record["possible_people"] if p["number"] == number), None)
    if person is None:
        raise ValueError(f"No handoff numbered {number} in this flight")
    pin = person["sightings"][-1]
    frame = next(row for row in record["coverage_timeline"] if row["frame"] == pin["frame"])
    flag = next((f for f in frame.get("flags", []) if f["crop"] == pin["crop"]), None)
    others = [dict(number=p["number"], pin=[p["position"]["x"], p["position"]["y"]])
              for p in record["possible_people"] if p["number"] != number and p["position"]["frame"] == pin["frame"]]
    return dict(number=number, frame=pin["frame"], second=frame["second"], width=frame["width"],
                height=frame["height"], pin=[pin["x"], pin["y"]], box=flag["box"] if flag else None, others=others,
                message=person["handoff_message"])


def render(folder, record, number, attribution=""):
    """The crew reply file for handoff number, with its images read from the results folder."""
    handoff = handoff_data(record, number)
    person = next(p for p in record["possible_people"] if p["number"] == number)
    title = f"Possible person {number}"
    # Ember's words reach the page inside the JSON block, so a closing tag in them must not end the script.
    data = json.dumps(handoff).replace("</", "<\\/")
    replacements = {
        "__TITLE__": html.escape(title),
        "__WHEN__": html.escape(f"{clock(handoff['second'])} · {handoff['frame']}"),
        "__FRAME__": html.escape(handoff["frame"]),
        "__MESSAGE__": html.escape(handoff["message"]),
        "__PHOTO__": data_uri(folder, f"frames/{handoff['frame']}.jpg"),
        "__CROP__": data_uri(folder, person["sightings"][-1]["crop"]),
        "__ATTRIBUTION__": html.escape(attribution),
        "__DATA__": data,
    }
    page = TEMPLATE
    for token, value in replacements.items():
        page = page.replace(token, value)
    return page


def write_all(folder, record, attribution=""):
    """Write handoffs/handoff-N.html in the results folder for every possible person. Returns the files written."""
    out = folder / "handoffs"
    out.mkdir(exist_ok=True)
    written = []
    for person in record["possible_people"]:
        path = out / f"handoff-{person['number']}.html"
        path.write_text(render(folder, record, person["number"], attribution), encoding="utf-8")
        written.append(path)
    return written


TEMPLATE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__ · Crew handoff · Open Water Search</title>
<style>
*{box-sizing:border-box}
body{margin:0 auto;padding:0 5vw 2rem;max-width:78rem;background:#eaddbe;color:#153642;font:1rem/1.5 "Helvetica Neue",Helvetica,Arial,sans-serif}
header,footer{display:flex;flex-wrap:wrap;justify-content:space-between;gap:.5rem;padding:1rem 0;font:.8rem/1.4 Menlo,Consolas,monospace;text-transform:uppercase}
header{border-bottom:2px solid #68948e}footer{border-top:1px solid #68948e;color:#3d5a5f;margin-top:2rem}
h1,h2{font-family:Anton,"Arial Narrow",Impact,sans-serif;font-weight:400;line-height:1.05;margin:1.2rem 0 .5rem}
h1{font-size:clamp(2rem,4.2vw,3.3rem)}h2{font-size:1.5rem}p{max-width:68ch;margin:.5rem 0}
.message{font-size:1.05rem}
.images{display:grid;grid-template-columns:minmax(0,3fr) minmax(10rem,1fr);gap:9px;align-items:start;margin:1rem 0;padding:9px;background:#f5e9cd;box-shadow:0 2px 0 #b29c7e,8px 10px 14px #52696566}
figure{margin:0}img{display:block;width:100%;height:auto}.crop img{max-width:224px;margin:0 auto}
figcaption{font:.8rem/1.4 Menlo,Consolas,monospace;text-transform:uppercase;margin-top:.45rem}
.frame{position:relative;overflow:hidden}.frame[role=group]{cursor:crosshair}
.ring,.pin{position:absolute;transform:translate(-50%,-50%);pointer-events:none}
.ring{width:22px;height:22px;border:3px solid #fff;border-radius:50%;box-shadow:0 0 0 2px #153642}
.pin{min-width:20px;height:20px;border:3px solid #ff9962;box-shadow:0 0 0 1px #153642,inset 0 0 0 1px #153642;color:#fff;font:700 11px/14px Menlo,monospace;text-align:center;text-shadow:0 0 2px #153642}
.pin.draft{border-color:#fff;background:#ff996266}
.actions{display:flex;flex-wrap:wrap;gap:.6rem;margin:1rem 0}
button{font:1.05rem/1 Anton,"Arial Narrow",Impact,sans-serif;letter-spacing:.01em;border:2px solid #153642;color:#153642;background:#f5e9cd;padding:.65rem 1rem;min-height:48px;cursor:pointer}
.actions button:first-child{background:#ff9962;border-color:#ff9962}button:disabled{opacity:.5;cursor:default}
button:focus-visible,.frame:focus-visible,textarea:focus-visible{outline:3px solid #ff9962;outline-offset:3px}
label{display:block;font-weight:650}textarea{display:block;width:100%;max-width:44rem;font:inherit;color:inherit;background:#f5e9cd;border:2px solid #153642;padding:.6rem;margin:.4rem 0 .8rem}
#history{padding-left:1.6rem;max-width:68ch}#history li{padding:.5rem .2rem;border-bottom:1px solid #68948e}
#history p{margin:.15rem 0;white-space:pre-wrap;overflow-wrap:anywhere}time{font-size:.85rem;color:#3d5a5f}
.note{font-weight:650}[hidden]{display:none!important}
@media(max-width:650px){.images{grid-template-columns:1fr}.actions button{flex-grow:1}}
</style></head><body>
<header><strong>Open Water Search · Crew handoff</strong><span>__TITLE__ · __WHEN__</span></header>
<main>
<h1 id="heading" tabindex="-1">__TITLE__</h1>
<p class="message">__MESSAGE__</p>
<p id="intro" class="note" hidden></p>
<p id="file-note" class="note" role="alert" hidden></p>
<div class="images">
<figure><div class="frame" id="frame"><img src="__PHOTO__" alt="Full drone frame __FRAME__"><span class="ring" id="ring" hidden></span><span id="pins"></span><span class="pin draft" id="draft" hidden></span></div>
<figcaption id="legend">__FRAME__ · Full frame</figcaption></figure>
<figure class="crop"><img src="__CROP__" alt="Close-up Ember checked for this sighting"><figcaption>Close-up Ember checked</figcaption></figure>
</div>
<noscript><p class="note">Replying needs JavaScript. The message, the full frame and the close-up above are the whole handoff.</p></noscript>
<div id="crew" class="actions" hidden><button type="button" id="seen">I see them</button><button type="button" id="cue">I need another cue</button><button type="button" id="unseen" hidden>I still don’t see them</button></div>
<div id="pick" hidden><p id="pin-note" role="status"></p><div class="actions"><button type="button" id="lock" disabled>Send reply and pin</button><button type="button" id="back">Back</button></div></div>
<section id="operator" hidden aria-labelledby="result-title"><h2 id="result-title">Crew reply</h2><p id="result" role="status"></p>
<form id="compose"><label for="cue-text">Another cue for the crew</label><textarea id="cue-text" rows="2" maxlength="400" required></textarea><button type="submit">Send cue to the crew</button></form></section>
<section id="exchange" hidden aria-labelledby="exchange-title"><h2 id="exchange-title">Messages in order</h2><ol id="history"></ol>
<div class="actions"><button type="button" id="save">Save</button></div><p id="save-note"></p></section>
</main>
<footer><span>Pins mark image locations in the recorded frame, not map coordinates.</span><span>__ATTRIBUTION__</span></footer>
<script type="application/json" id="handoff-data">__DATA__</script>
<script>
const byId = id => document.getElementById(id);
const handoff = JSON.parse(byId('handoff-data').textContent);
const CREW_WORDS = {seen: 'I see them', cue: 'I need another cue', unseen: 'I still don’t see them'};
// Every phase of the exchange and the phases it can move to. All changes of phase go through go() or enter().
const PHASES = {
  crew: ['pick', 'operator'],  // The boat crew chooses its reply.
  pick: ['operator', 'crew'],  // The crew pins the person it sees on the unmarked frame.
  operator: ['crew'],          // The drone operator reads the reply and may send another cue.
};
let phase;
function enter(next) {
  if (!(next in PHASES)) throw Error('Unknown crew exchange phase: ' + next);
  phase = next;
  document.documentElement.dataset.phase = next;
}
function go(next) {
  if (!PHASES[phase].includes(next)) throw Error('The crew exchange cannot move from ' + phase + ' to ' + next);
  enter(next);
}
const validPin = pin => Boolean(pin) && [pin.x, pin.y].every(n => Number.isFinite(n) && n >= 0 && n <= 1);
// A saved file carries the exchange so far. The crew and the operator take turns, and the crew goes first.
function readTranscript(saved) {
  if (saved === undefined) return [];
  try {
    const turns = JSON.parse(saved).map(turn => ({kind: turn.kind, words: turn.words, pin: turn.pin ?? null, at: new Date(turn.at)}));
    const valid = turns.every((turn, index) => {
      const crewTurn = index % 2 === 0;
      const kind = crewTurn ? Object.hasOwn(CREW_WORDS, turn.kind) : turn.kind === 'operator';
      const words = crewTurn ? turn.words === CREW_WORDS[turn.kind]
        : typeof turn.words === 'string' && turn.words.trim() !== '' && turn.words.length <= 400;
      const pin = turn.kind === 'seen' ? validPin(turn.pin) : turn.pin === null;
      return kind && words && pin && Number.isFinite(turn.at.getTime());
    });
    if (valid) return turns.map(turn => ({...turn, pin: turn.pin && {x: turn.pin.x, y: turn.pin.y}}));
  } catch {}
  byId('file-note').hidden = false;
  byId('file-note').textContent = 'The saved exchange in this file could not be read, so it starts over.';
  return [];
}
const turns = readTranscript(document.documentElement.dataset.transcript);
enter(turns.length % 2 === 1 ? 'operator' : 'crew');
let draftPin = null;
let rendered = false;
// How a crew pin compares with the sighting, in the frame's own pixels.
function describe(pin) {
  const x = pin.x * handoff.width, y = pin.y * handoff.height;
  const distance = Math.round(Math.hypot(x - handoff.pin[0], y - handoff.pin[1]));
  let text = 'The crew’s pin is ' + distance + ' pixels from your sighting';
  if (handoff.box) {
    const [left, top, right, bottom] = handoff.box;
    const inside = x >= left && x <= right && y >= top && y <= bottom;
    text += inside ? ', inside the detector’s box around it.' : ', outside the detector’s box around it.';
  } else {
    text += '.';
  }
  let nearest = null;
  for (const other of handoff.others) {
    const away = Math.hypot(x - other.pin[0], y - other.pin[1]);
    if (away < distance && (!nearest || away < nearest.away)) nearest = {number: other.number, away};
  }
  if (nearest) text += ' It is nearer possible person ' + nearest.number + ' in the same frame, so the crew may mean someone else.';
  return text;
}
function marker(className, pin, label) {
  const mark = document.createElement('span');
  mark.className = className;
  mark.style.left = 100 * pin.x + '%';
  mark.style.top = 100 * pin.y + '%';
  mark.textContent = label;
  return mark;
}
function render() {
  const crewTurn = phase === 'crew', picking = phase === 'pick', operatorTurn = phase === 'operator';
  const last = turns.at(-1);
  const pinned = turns.filter(turn => turn.pin);
  const heading = byId('heading');
  heading.textContent = picking ? 'Pin the person you see' : operatorTurn ? 'What the drone operator gets back'
    : last ? 'The operator sent another cue' : 'You’re on the boat crew';
  byId('intro').hidden = operatorTurn;
  byId('intro').textContent = picking ? 'Tap where you see them in the full frame, or focus the frame and use the arrow keys (hold Shift for small steps).'
    : last ? 'Operator: “' + last.words + '”'
    : 'Compare the close-up with the full frame. Can you see this person from the boat?';
  byId('crew').hidden = !crewTurn;
  byId('unseen').hidden = turns.length === 0;
  byId('pick').hidden = !picking;
  byId('operator').hidden = !operatorTurn;
  byId('result').textContent = !operatorTurn ? ''
    : last.kind === 'seen' ? describe(last.pin)
    : last.kind === 'cue' ? 'The crew needs another cue. Tell them where to look.'
    : 'The crew still can’t see anyone. The sighting is unresolved.';
  byId('ring').hidden = !operatorTurn;
  byId('ring').style.left = 100 * handoff.pin[0] / handoff.width + '%';
  byId('ring').style.top = 100 * handoff.pin[1] / handoff.height + '%';
  byId('pins').replaceChildren(...pinned.map((turn, index) => marker('pin', turn.pin, String(index + 1))));
  showDraft();
  const frame = byId('frame');
  if (picking) {
    frame.tabIndex = 0;
    frame.setAttribute('role', 'group');
    frame.setAttribute('aria-label', 'Place your pin on the full frame');
  } else {
    for (const attribute of ['tabindex', 'role', 'aria-label']) frame.removeAttribute(attribute);
  }
  byId('legend').textContent = handoff.frame + (operatorTurn ? ' · White ring: operator’s sighting' : ' · Full frame')
    + (pinned.length ? ' · Numbered squares: crew pins in order' : '');
  byId('exchange').hidden = turns.length === 0;
  byId('history').replaceChildren(...turns.map(turn => {
    const entry = document.createElement('li');
    const role = document.createElement('strong');
    role.textContent = turn.kind === 'operator' ? 'Drone operator → boat crew' : 'Boat crew → drone operator';
    const words = document.createElement('p');
    words.textContent = turn.words;
    const time = document.createElement('time');
    time.dateTime = turn.at.toISOString();
    time.textContent = turn.at.toLocaleString([], {dateStyle: 'medium', timeStyle: 'short'});
    entry.append(role, words, time);
    return entry;
  }));
  byId('save').textContent = operatorTurn ? 'Save for the operator' : 'Save for the crew';
  byId('save-note').textContent = operatorTurn ? 'The saved file keeps every message. Send it back to the drone operator.'
    : 'The saved file keeps every message. Send it to the boat crew.';
  if (rendered) heading.focus();
  rendered = true;
}
// The pin the crew is placing, before it is sent.
function showDraft() {
  const shown = phase === 'pick' && draftPin;
  byId('draft').hidden = !shown;
  if (shown) {
    byId('draft').style.left = 100 * draftPin.x + '%';
    byId('draft').style.top = 100 * draftPin.y + '%';
  }
  byId('lock').disabled = !shown;
  byId('pin-note').textContent = shown ? 'Pin placed. Move it if you need to, then send your reply.' : '';
}
function addTurn(next, kind, words, pin = null) {
  turns.push({kind, words, pin, at: new Date()});
  draftPin = null;
  go(next);
  render();
}
function placePin(x, y) {
  draftPin = {x: Math.max(0, Math.min(1, x)), y: Math.max(0, Math.min(1, y))};
  showDraft();
}
byId('seen').addEventListener('click', () => { go('pick'); render(); });
byId('cue').addEventListener('click', () => addTurn('operator', 'cue', CREW_WORDS.cue));
byId('unseen').addEventListener('click', () => addTurn('operator', 'unseen', CREW_WORDS.unseen));
byId('back').addEventListener('click', () => { draftPin = null; go('crew'); render(); });
byId('lock').addEventListener('click', () => { if (draftPin) addTurn('operator', 'seen', CREW_WORDS.seen, draftPin); });
byId('frame').addEventListener('click', event => {
  if (phase !== 'pick') return;
  const bounds = event.currentTarget.getBoundingClientRect();
  placePin((event.clientX - bounds.left) / bounds.width, (event.clientY - bounds.top) / bounds.height);
});
byId('frame').addEventListener('keydown', event => {
  const moves = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]};
  if (phase !== 'pick' || !moves[event.key]) return;
  event.preventDefault();
  const [dx, dy] = moves[event.key];
  const start = draftPin || {x: 0.5, y: 0.5};
  const step = event.shiftKey ? 6 : 48;
  placePin(start.x + dx * step / handoff.width, start.y + dy * step / handoff.height);
});
byId('compose').addEventListener('submit', event => {
  event.preventDefault();
  const words = byId('cue-text').value.trim();
  if (phase !== 'operator' || !words) return;
  byId('cue-text').value = '';
  addTurn('crew', 'operator', words);
});
byId('save').addEventListener('click', () => {
  const copy = document.documentElement.cloneNode(true);
  copy.dataset.transcript = JSON.stringify(turns);
  delete copy.dataset.phase;
  copy.querySelector('#file-note').hidden = true;
  const url = URL.createObjectURL(new Blob(['<!doctype html>\n', copy.outerHTML], {type: 'text/html'}));
  const link = document.createElement('a');
  link.href = url;
  link.download = 'handoff-' + handoff.number + '-' + (phase === 'operator' ? 'reply' : 'cue') + '-' + turns.length + '.html';
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
});
render();
</script></body></html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, help="a results folder written by open_water_search.py")
    parser.add_argument("--attribution", default="", help="credit line for the imagery, shown in each file's footer")
    args = parser.parse_args()
    record = json.loads((args.folder / "search-record.json").read_bytes())
    for path in write_all(args.folder, record, args.attribution):
        print(path)


if __name__ == "__main__":
    main()

