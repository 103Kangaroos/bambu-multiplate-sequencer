# Bambu Multi-Plate Sequencer

Turns a Bambu Studio 3MF with several plates into **one print job** that prints the plates one after another:

- The printer's start G-code runs **once**, at the beginning.
- Between plates the job **pauses**, so you can clear the bed, then continues.
- Only the last plate keeps the **end G-code**.
- On plates sliced **"by object"**, you can pause, wait a set time, or carry on between objects.
- Plates and whole files can be **repeated** (copies), reordered or switched off.
- After every pause the nozzle is heated back up and a **purge line** is printed (like Bambu's own start line),
  moved a little further into the bed each time so lines don't overlap.

![Web UI: two files queued, pauses between objects and plates, bed preview with print order, purge line and park position](docs/screenshot.png)

The output is a `.gcode.3mf` you can send from Bambu Studio, plus an optional plain `.gcode` for an SD card.

## Requirements

- Windows with Python 3.10+ (no extra packages needed)
- Bambu Studio, only if you load unsliced project files (they are sliced with its command line first)

## Run it

Browser UI (recommended) — opens on `http://127.0.0.1:8790`:

```
py multiplate_web.py
```

or double-click `Start Multiplate.bat`. The UI shows each plate's thumbnail, a bed preview with part outlines,
print order, purge lines and park positions, and lets you set what happens between plates and objects.

While it runs, the browser UI watches your Downloads folder for files saved by the *Make a 3MF* page of the slice viewer,
slices them in the background (no Bambu Studio window) and adds them to the list. Other 3MF files are left alone, and the
tick box under the list turns it off.

Classic Tk window: `Start Multiplate (classic window).bat`.

Command line:

```
py multiplate.py input.gcode.3mf -o output.gcode.3mf --copies 2 --object-gap pause
py multiplate.py --help
```

## Rib overlap (vase and single-wall prints)

Bambu Studio leaves the two lines of a slit-fed rib slightly apart. Put `rib_overlap=20` in the process notes
(Process > Others > Notes) before slicing and this tool moves those lines together while it joins the plates: 20 % of
the line width here, 0 = the lines just touch. The value can be changed per plate in the UI, or with
`--rib-overlap off|file|N`. `rib_overlap.py` also runs on its own (`py rib_overlap.py --help`).

## Notes

- **Pauses switch the nozzle heater off.** On Bambu firmware (seen on the H2D) a G-code pause
  (`M400 U1`, the same as a Bambu Studio layer pause) parks the head and turns the nozzle heater off,
  whatever temperature was set before it. Standby temperatures therefore only apply to *timed waits*;
  after a pause the job reheats and purges before printing.
- Plates are checked for collisions between the purge line and the parts already on the bed.
- **Send the `.gcode.3mf`, not the `.gcode`.** The plain `.gcode` has no filament list, so Bambu Studio shows 0 g and
  refuses to send it ("Not all filaments used in slicing are mapped to the printer"). It is for the SD card only.
- **Filament profile.** If Bambu Studio says the filament is not compatible, pick the profile that matches the loaded
  spool (UI: *Filament profile*, command line: `--filament "PROFILE"`). It only changes which filament the file asks
  for; temperature and flow stay as sliced.
- Templates for the between-plate and between-object G-code are editable in the UI.

## Disclaimer

This writes G-code that moves your printer. Check the preview and watch the first run. Use at your own risk.

## License

MIT — see [LICENSE](LICENSE).
