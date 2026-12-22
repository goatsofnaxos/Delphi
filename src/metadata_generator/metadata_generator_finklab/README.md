# Fink lab metadata generator

Generates AIND metadata (aind-data-schema v2) for acute Neuropixels 2.0 recordings made with
SpikeGLX and Harp olfactometers. Independent of the Delphi generator in `../metadata_generator`.

**Output:** `subject.json`, `procedures.json`, `instrument.json`, `acquisition.json`

**Input**

- the SpikeGLX run folder (read only): times, probe, NI-DAQ, odor valves
- `trials.csv` from the synchronization step: odor times and trial count
- a `.env` file per session: everything that is not in the recording

## Install

From `src/metadata_generator` (Python 3.10 or newer):

```
pip install -e ".[dev]"
```

## Use

From `acute_np2_rec_metadata_generator/`:

1. Copy `session_template.env` to `session.env` and fill it in.
2. Preview, with placeholders for missing values (not for upload):

   ```
   python generate_fink_lab_metadata.py RUN_FOLDER --env session.env --trials trials.csv --output PREVIEW_FOLDER --preview
   ```

3. Write the final files:

   ```
   python generate_fink_lab_metadata.py RUN_FOLDER --env session.env --trials trials.csv --output SESSION_FOLDER
   ```

A file with missing required values is not written, and the missing names are listed.
Do not commit filled-in `.env` files.

## Test

```
python -m pytest .
```
