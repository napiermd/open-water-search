# Run it and reproduce it

How to run the tool on your own flight, serve the pages, and rebuild every published number from its sealed run.

## Run it on your own flight

~~~
pip install -r requirements.txt
sh detector/setup.sh                    # once: the detector's own Python, in detector-venv/
python probe/ledger.py init --cap 10    # once: one spending cap for every paid run on this machine
export MODEL_API_KEY=your-meta-model-api-key
python probe/open_water_search.py flight.mp4 --out results --budget 0.10
open results/report.html
~~~

Point it at a flight: a video file, which the tool cuts into one frame per second with ffmpeg, or a folder of .jpg, .jpeg or .png photos whose file names put them in time order, one photo per second. A trained detector flags possible swimmers in every frame, and Ember checks each flag. The detector keeps swimmer boxes at 0.05 confidence or more, at most 12 per frame, and Ember gets one request per frame that has any. The tool prints Ember's verdict on each flag in its own words as the answers arrive. Kept flags become sightings. Sightings at most two seconds apart and within 10% of the frame width of each other become one possible person, and the tool prints a handoff message for each. Each handoff message quotes what Ember said and how many of that frame's flags it kept and dismissed. The report lists every dismissed flag with its crop, so a reviewer can reopen it, and `detector-boxes.json` holds every box the detector returned. On the 300 MOBDrone frames, the check cost about $0.0001 per frame.

`detector/setup.sh` makes `detector-venv/` with ultralytics, and the tool runs the detector with `detector-venv/bin/python` when it exists. The detector runs as its own program, so the MIT search tool imports nothing from the AGPL-3.0 `detector/` folder. Pass `--detector-python` to use another Python that has ultralytics. The detector downloads its pinned weights on first use and runs on an NVIDIA GPU, then an Apple GPU, then the CPU, whichever it finds first. `--detector-device cpu`, `mps` or a CUDA device number picks one, and the search record notes the device it used. The detector runs before any Ember call, so a missing ultralytics stops the run before it spends anything.

**Spending.** Before a paid run starts, it reserves its whole `--budget` in the spending ledger at `~/.config/open-water-search/ledger.json`, or wherever `OPEN_WATER_SEARCH_LEDGER` points. It refuses to start when that budget doesn't fit in what remains under the ledger's cap. When it ends, it records what it spent and releases the rest. `python probe/ledger.py show` prints what has been spent and what is left. Use `--spent` and `--note` with `init` to record spending from before the ledger existed. A run killed before it ends keeps its whole budget held until `python probe/ledger.py settle RESULTS_DIR` reads what it spent from its `calls.jsonl` and releases the rest. Without a ledger file, each run is limited only by its own `--budget`. The command is the only paid entry point ([ADR 0019](adr/0019-the-command-is-the-only-paid-entry-point.md)). The earlier experiment runners replay saved answers only.

Within a run, the worst-case cost of every request is reserved against `--budget` before it is sent. Use `--parallel` to change how many requests run at once (default 8), and `--key-file` instead of the environment variable if you prefer. The tool spaces requests out when Meta's rate-limit headers run low, and after a 429 it waits at least the Retry-After time, then backs off with jitter. If the spending cap is reached, the tool stops and says so in the search record and the report. A generation that times out, drops its connection or gets a 5xx reply may have been billed. The run keeps that amount reserved and dispatches a retry only if a separate worst-case reservation fits. Lost attempts count toward the run estimate at their reserved amount. Ten unreadable answers in a row, or any other failure, end the run. The tool writes the search record and the report for everything finished so far, then exits with status 1.

If the flight has the drone's GPS position for its photos, pass it with `--positions positions.json`: a JSON file whose `frames` object maps each photo's name (without extension, or `second-00000`, `second-00001` and so on for a video) to `{"latitude": ..., "longitude": ...}` in decimal degrees, or to `null` when that photo has none. Each handoff message then gives the drone position at sighting, and the report maps where the drone was. The tool doesn't compute the person's own coordinates, because the flight data has no camera field of view and measures altitude from the takeoff point. Photos without position data get no coordinates. Without the file, the search record says position data was unavailable and the report shows no map. `probe/write_positions.py` writes this file for SeaDronesSee frames from the dataset's CC0 `instances_val.json`, and `experiments/zoom-first/validation-30/inputs/positions.json` is its output for the 30 validation photos, 22 of which have a position.

`--mode fixed` and `--mode agent` run the project's earlier searches, in which Ember chooses where to zoom and no detector is needed. In `--mode fixed`, every frame gets one overview, in which Ember ranks the nine tiles of a 3 × 3 grid, then close looks at its top-ranked tiles. Use `--looks` to change the close looks per frame and `--format frozen` for the original prompts. With the default grounding format, an overview plus two close looks cost about $0.00062 per photo on the scale run, or about $2.23 per hour of footage at one photo a second.

`--mode agent` lets Ember run the search through tool calls. Each frame gets one conversation that opens with its overview and a one-line note about the previous frame's sightings. Ember chooses which tiles to look at closely, at most 4 per frame, reports each sighting as a point on Meta's 0–1,000 grid over the close look it received, and moves to the next frame when it decides to. Each frame earns an equal share of `--budget`, and any share it leaves unused carries forward. The tool prints a line for each tool call as it happens. It lost to the fixed method on the 30 validation photos.

| File in `results/` | What it holds |
|---|---|
| `search-record.json` | The search record: every possible sighting in source-image pixels, the possible people they merge into with a handoff message for each, the coverage timeline with every section's status for every second, every Ember call with its tokens and cost, and how the run ended |
| `report.html` | The handoffs for the crew, the reviewer queue, highest confidence first, and a coverage map of every frame, built from the search record |
| `handoffs/handoff-N.html` | One crew reply file per possible person, which opens offline (see below) |
| `queue.json` | Up to five sightings per frame, in source-image pixels, built from the search record |
| `coverage.json` | Every section's status for every frame, from the search record |
| `calls.jsonl` | Every Ember request, with its token usage, cost and answer |
| `detector-boxes.json` | Every box the detector returned for every frame (not written in `--mode fixed` or `--mode agent`) |

The search record also records photos per minute.

**Crew reply files.** Each file in `handoffs/` holds one handoff message, the full frame and the close-up Ember checked, with nothing to load from the network. Send it to a boat crew. The crew says “I see them” and pins that person on the unmarked frame, asks for another cue, or, after a cue, says “I still don’t see them.” Saving keeps every message in the file, so the crew sends the saved file back. The operator opens it and sees the crew’s pin next to the sighting, its distance in frame pixels, whether it falls inside the detector’s box, and whether it lies nearer another possible person in the same frame. The operator can answer with another cue and save the file for the crew again. `python probe/crew_reply.py RESULTS_DIR` writes the files again for an existing results folder. The eight handoffs of the recorded two-minute flight on the site are these same files, rebuilt by `runs/live-detector-check/build_handoffs.py`.

## Web pages

| Page | What you do there |
|---|---|
| [Evidence and earlier runs](https://open-water-search.vercel.app/pages/index.html) | Watch the live two-minute run print Ember's decisions and fill in its coverage timeline, read the handoff message for each possible person, then see the scale run, the detector comparison and the steps on one real validation photo |
| [Recorded flight handoff](https://open-water-search.vercel.app/) (`pages/flight.html`) | Compare the 0:36 crops, place a crew pin, download a handoff, or inspect the miss at 0:12. |
| [First-five archive](https://open-water-search.vercel.app/pages/first-five.html) | Inspect both queues and download the offline audit for all 129 windows. |
| [Earlier zoom experiment](https://open-water-search.vercel.app/pages/judge.html?run=validation) (`pages/judge.html`) | Ember has taken one overview, opened its top tile and flagged a possible swimmer. You mark it, dismiss it or say you can't tell. Then you pick the next tile, see Ember's recorded close look there, and reveal the labels. |
| [Replay](https://open-water-search.vercel.app/replay) (`pages/replay.html`) | Put Ember and the fixed grid side by side on every frame of either run, at 1 to 9 close looks per frame, with spend and totals across all 30 frames |

The take-over page works like this:

~~~mermaid
stateDiagram-v2
    state "Ember flagged a tile" as flag
    state "Look at Ember's close look" as crop
    state "Pin the swimmer on the full photo" as pin
    state "Pick the next tile" as pick
    state "See Ember's look at your tile" as next
    state "What was there" as reveal
    [*] --> flag
    flag --> crop: Open Ember's close look
    crop --> pin: Mark a swimmer
    crop --> pick: Dismiss the flag / Can't tell
    pin --> crop: Back (keeps your pin)
    pin --> pick: Lock my pin
    pick --> next: Open this tile
    next --> reveal: Reveal the labels
    reveal --> flag: Try another search / Start this one over
~~~

The reveal shows whether the flag was real, where your pin landed, what your pick held, what Ember would have opened next, and how many swimmers remain in water nobody has checked. Cases follow manifest order and include every validation frame whose first close look flagged something and which has a swimmer outside that tile. The replay page's totals at nine looks match `score.json`, and at one to three looks they match the order table.

The 0:36 crew exchange (`pages/flight/crew-reply.html`) moves through these phases. The table `PHASES` in that file is the only place they are defined, and the page mirrors the current one as `data-phase` on its root element. A visit saved in the browser reopens only in a phase its own messages could have reached.

~~~mermaid
stateDiagram-v2
    state "Crew chooses a reply" as crew
    state "Crew pins the swimmer" as pick
    state "Operator writes a cue" as cue
    state "Operator corrects a miss" as correction
    state "Crew pins again" as retry
    state "Operator reads the reply" as done
    state "Next crew opens the handoff" as next_crew
    state "Next crew pins" as next_pick
    [*] --> crew
    [*] --> pick: Opened from the landing page
    crew --> pick: I see them
    crew --> cue: I need another cue
    crew --> done: I see them without a pin, or a second cue request
    cue --> crew: Send cue
    pick --> crew: Back
    pick --> done: Pin on the swimmer
    pick --> correction: Pin missed, after a cue
    correction --> retry: Send correction
    correction --> done: Finish and reveal
    retry --> done: Second pin, or I still don't see them
    done --> next_crew: Hand off to next crew
    next_crew --> next_pick: Place our pin
    next_crew --> done: I still don't see anyone, or return to operator
    next_pick --> done: Pin, or I still don't see anyone
    next_pick --> next_crew: Back
~~~

To run the recorded handoff and first-five archive locally, run `python3 -m http.server 8000` from the repository root, then open `http://localhost:8000/pages/flight.html`. The earlier photo replays also need the pinned images and labels:

~~~
pip install -r requirements.txt
python probe/fetch_frames.py
python -m http.server 8000
~~~

Then open `http://localhost:8000/pages/index.html`. `probe/build_pages.py` rebuilds `pages/runs/` from the sealed traces and from `runs/live-clip`, and reads no labels. The pages load labels in the browser from the files `fetch_frames.py` downloads.

Vercel builds from `vercel.json` on GitHub. It runs the pinned downloader, then `python probe/build_site.py` copies the pages, run data, and frames resized to 2,400 pixels with their labels into `site/`. To deploy a verified local build, run `vercel deploy site --prod`. Both paths use the same public routes. SeaDronesSee is CC0, so the site can carry frames and labels that this repository leaves out.

## Reproduce the numbers

~~~
pip install -r requirements.txt
python probe/fetch_frames.py      # downloads the 60 frames and labels from the pinned mirror and checks every hash
python probe/check.py             # offline checks with simulated answers, no API calls
python -m unittest discover -s probe  # the command end to end against a simulated Ember, no API calls
python probe/score.py             # rebuilds the first-run scorecards and compares them with experiments/zoom-first/training-30/live/
python probe/score.py validation  # the same for experiments/zoom-first/validation-30/live/
~~~

The order tables are under `order_table` in each `score.json`. `score.py` refuses to score unless the trace matches its seal.

`python probe/score.py record SEARCH_RECORD SCORING_DIR` prints the scorecard for a search record under the same rule, and `python probe/score.py detector BOXES_JSON SCORING_DIR` does the same for the detector's boxes. Each folder under `runs/` keeps its published scorecard and the seal of its search record and calls log. `detector/README.md` has the detector's commands.

The sealed one-zoom runs in `experiments/zoom-first/` were made with `probe/runner.py` under a `sandbox-exec` launcher that kept the label folders unreadable to the inference process. The runner capped a run at $0.49, reserved each request's worst-case cost before sending it, and stopped after ten unreadable answers in a row. Since [ADR 0019](adr/0019-the-command-is-the-only-paid-entry-point.md) the runner makes no live calls, and the launcher, `probe/isolate.sh`, remains in the git history at commit 9de9bba. `probe/check.py` replays the runner against simulated answers. A new paid run of the same prompts goes through `python probe/open_water_search.py FRAMES --mode fixed --format frozen`.

## Published data and traces

The public traces preserve Ember's answers and token usage. The redaction removes Meta response and message IDs. Public search records also reduce the flight source to its file or folder name. The seal records the SHA-256 of the original files and the published copies. Download the full datasets from their sources. The repository includes selected replay frames, crops, and annotated examples, listed in [imagery credits](imagery-credits.md).

`probe/fetch_frames.py` downloads the selected SeaDronesSee inputs from the mirror at revision `deb1f872` and checks them against the SHA-256 in the manifests. `mobdrone/frames.json` lists the 300 frames of unseen footage, by video, frame number and time, with the SHA-256 of each of the 66 source videos. `select_mobdrone.py` chose them from video names and frame counts alone, with a fixed seed, and the list was committed before any frame or label was viewed. `python probe/fetch_mobdrone.py DATA_DIR` downloads the videos and the people-only labels from Zenodo, checks them against Zenodo's MD5 and the recorded SHA-256, unpacks the videos into `DATA_DIR/videos`, and checks that the label file has an entry for every frame of every video, the 300 chosen ones included.

`python probe/extract_mobdrone.py DATA_DIR SAMPLE_DIR` then takes each of the 300 frames by its frame number and saves it in `SAMPLE_DIR/images` under a name that keeps the list's order, so the folder searches as a flight. It converts the frame's person boxes into a YOLO label file with class 0, the class scored as a swimmer, and writes `mobdrone/inputs/manifest.json` and `mobdrone/scoring-only/manifest.json` with the SHA-256 of every photo and label. `probe/cut_mobdrone_clip.py` cuts the two-minute clip for the live run and labels each second the search tool will cut from it, with MOBDrone's track IDs. `probe/check_merge_rule.py SEARCH_RECORD SCORING_DIR` counts how often the possible-person merge rule joined two different labeled people and how often it split one.
