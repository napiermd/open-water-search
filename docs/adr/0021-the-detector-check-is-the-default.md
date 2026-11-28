# The detector check is the default

November 28, 2026. `open_water_search.py` runs the detector check unless `--mode` names another search. A trained detector flags possible swimmers in every frame and Ember checks each flag. That is the workflow every headline result measures and the one the pitch describes, so a judge who runs the command with no options gets it. The fixed and agent searches, in which Ember chooses where to zoom, stay available with `--mode fixed` and `--mode agent`. They lost to the detector check (ADR 0014 and `docs/results.md`).

The detector needs its own Python with ultralytics, so `detector/setup.sh` makes `detector-venv/` and the command uses it when it exists. `--detector-device auto` picks an NVIDIA GPU, then an Apple GPU, then the CPU, so the default runs on any machine. The search record notes the device used.
