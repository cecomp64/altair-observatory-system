# Siril engine

Altair can run calibration masters, project references and night stacks through
[Siril](https://siril.org) (`siril-cli`) instead of PixInsight. Merges stay on
PixInsight. Each job kind is assigned in `altair.yaml`:

```yaml
engines:                     # pixinsight (default) | siril, per job kind
  calib_master: siril
  project_reference: siril
  night_stack: siril
  merge: pixinsight          # PixInsight only (see "What stays on PixInsight")

siril:
  executable: "C:/Program Files/Siril/bin/siril-cli.exe"
  timeout_minutes: 360
  priority: below_normal
  tested_versions: ["1.4.1"]
  sigma_low: 3.0             # winsorized sigma clipping from 8 frames up; percentile clipping (0.2/0.1) below
  sigma_high: 3.0
  normalization: addscale    # night stacks: addscale | add | mulscale | mul
  weighting: wfwhm           # night stacks: wfwhm | nbstars | noise | none
  cosmetic_correction: true  # -cc=dark: hot pixels found in the master dark
```

Siril 1.4 or later is required (every script starts with `requires 1.4.0`).
`altair doctor` checks that the executable exists, and once a job has run, checks
Siril's version against `tested_versions`.

## How it runs

`src/altair/executor/siril.py` follows the same `job.json` / `result.json` contract as
the PJSR runner (`docs/pixinsight-cli.md`), so the planner, the staging, the publisher
and crash recovery work exactly as they do with PixInsight. A Siril script can't write
JSON or choose between frames, so Altair drives Siril **one step at a time**:

```
siril-cli -d <work>\siril\seq -s <work>\siril\NN_<step>.ssf
```

Between steps, Python places the files, reads Siril's `.seq` files and decides what
runs next. Every step runs under the job's single timeout, at `siril.priority`, inside
the same Windows Job Object as PixInsight, and logs to `state\logs\jobs\<job-id>.log`.
If a step fails, the job's error quotes Siril's own message. The scripts stay in the
work directory of a failed job for debugging.

```
<work>\siril\NN_<step>.ssf   the scripts
<work>\siril\in\<name>\      inputs that need `convert` (XISF, compressed FITS)
<work>\siril\seq\            sequences, masters as FITS, calibrated frames
<work>\siril\reg\            the registration sequence all_
<work>\out\                  what result.json lists (FITS)
```

| Job | Siril steps |
|---|---|
| `CALIB_MASTER` | `stack sub_ rej … -nonorm` for bias, dark and dark flat. A flat is first calibrated with its dark flat (or bias), then stacked with `-norm=mul`. Python stamps the same keywords as the PJSR runner (`IMAGETYP`, `EXPTIME`, `GAIN`, `OFFSET`, `CCD-TEMP`, `FILTER`, `FOCALLEN`, `ROTATOR`, `ALTNSUBS`). |
| `PROJECT_REFERENCE` | Calibrates the lights of the preferred filter, then measures them with `register cand_ -2pass` (transforms only, no images written). The frame with the lowest weighted FWHM becomes the reference, stamped `ALTREFV`. If no frame is measurable, it tries the next filter. Metrics: `fwhm`, `wfwhm`, `eccentricity`, `stars`, `pixel_scale_arcsec` (from `XPIXSZ`/`FOCALLEN`). There's no plate solve (`solved: null`) and no PSF signal weight. |
| `NIGHT_STACK` | Calibrates each group with its own dark and flat (`-cc=dark`; for OSC also `-cfa -equalize_cfa -debayer`). Builds `reg\all_` with the **project reference as frame 1** and the calibrated lights after it, then runs `setref all_ 1` and `register all_` (with `-drizzle -scale=N` when drizzling). Registered images are in reference geometry, with uncovered pixels 0. Frames that fail registration are dropped (`reason: "registration failed"`). Then `unselect r_all_ 1 1` and `stack r_all_ rej … -weight=wfwhm -rejmaps -filter-included -output_norm -32b`, so the reference itself is not stacked. |

Per-frame results carry `fwhm` and `stars` (from the `.seq` file), `wfwhm`, and
`eccentricity` computed from Siril's roundness. `weight` is set to `1/wfwhm²`, and
`psf_signal_weight` is `null`.

Masters may come from either engine. Siril calibrates only with FITS masters, so a
PixInsight XISF master (or reference) is loaded and saved as FITS first. Siril's
outputs are FITS, which PixInsight reads.

## Behaviour verified on Siril 1.4.1

Checked against a real night (ASI1600MM, Ha, 180 s, meridian flip) and in
`tests/test_siril.py`, which runs a real `siril-cli` on synthetic star fields:

- `calibrate` refuses an XISF master (`is not a FITS file`), hence the conversion above.
- Converting a single image produces no `.seq`, and neither does placing one file. A
  one-light group uses `calibrate_single`, and a one-frame stack uses `load`/`save`.
- Registration to the reference works across a meridian flip (≈180° rotation).
- Registered files keep their input numbers (`all_00005` → `r_all_00005`). A frame that
  fails registration has an all-zero `R` line and no `r_` file.
- `unselect` alone does not keep a frame out of `stack`. That needs `-filter-included`.
- Narrowband lights calibrated with a library dark can have a slightly negative
  background. Without `-output_norm`, Siril clips the 32-bit stack at 0, and most of
  the master became 0. `-output_norm` rescales the master linearly into [0, 1] and
  keeps uncovered pixels at exactly 0, so `overlap_fraction` (non-zero fraction, as the
  PJSR runner measures it) stays meaningful. Merges normalize each night anyway.
- Drizzle (`-drizzle -scale=2`) gives a master at twice the reference's size.

## What stays on PixInsight

- **`MERGE`**. Altair weighs each night with PixInsight's measure phase (PSF signal
  weight or noise and scale) and hands those weights to the integration. Siril's
  `stack` only weighs by its own measures (`noise`, `nbstack`, `wfwhm`, `nbstars`), so
  merges stay on PixInsight. PixInsight merges Siril night masters as they are.
- **OSC with drizzle**. Siril drizzles only undebayered CFA frames, which can't share a
  registration sequence with a debayered reference. Such a job fails with a message
  saying so.
- **`frame_weight_sum` night weighting** sums the frames' PSF signal weights, which a
  Siril night doesn't produce. Use `measured_psf_signal` or `inverse_noise_variance`
  with Siril night stacks.

## Windows notes

- Siril reads sequence inputs through links: symbolic links where Windows allows them
  (Developer Mode, or the `SeCreateSymbolicLinkPrivilege`), otherwise copies. Without
  symlinks, raw lights are copied from the NAS (in no-NAS mode, from the NINA folder;
  SPEC §7.12) into the work directory. The copies are deleted once calibrated, but the
  work disk needs room for them. Turn on Developer Mode to avoid them. Siril jobs reserve
  5 × the input size (PixInsight: 3 ×).
- Hard links are only made between files of the work directory, never to cache files,
  so removing the work directory never changes the attributes of the cache copy.
