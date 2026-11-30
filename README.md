Keep the required four lines at the very top of `README.md`. Paste these sections below them:
Name: Aaditya Sharma
Email: sharmaaaditya1709@gmail.com
Video Link: https://youtu.be/7DhrMyFe2Uo
To run: python checker.py
## How to run

Use Python 3.8 or newer. The checker uses only Python’s standard library.

From the folder containing `checker.py`, run:

```powershell
python checker.py "ridgeline_data_pack"
```

If only one data-pack folder is beside the checker, you can run `python checker.py` and it will find that folder. If there are multiple packs, pass the one you want. The checker writes `flags.csv` in the folder where you run the command. Running it again replaces that CSV.

The pack must contain `stations.csv` and `data/`. The checker also reads `gps/` and `maintenance_log.md` when present. Do not include the data pack in this repository.

## What each check does

- **Timestamps and missing readings:** checks expected logging times, flags missing intervals, and checks for duplicate timestamps.
- **Duplicates:** flags identical duplicates as `correct` with instructions to keep one copy. Conflicting duplicates are marked `exclude`.
- **GPS and clock:** checks GPS sentence checksums, compares GPS time with logger timestamps, and compares the GPS location with the installation coordinates. Any suggested correction is described in the flag; the checker does not rewrite the original data files.
- **Sensor readings:** looks for missing or non-numeric channel values, implausible values, long flatlines, and isolated spikes.
- **Station comparisons and maintenance notes:** uses peer readings and maintenance notes to investigate possible pressure, wind, rain, or temperature issues. A station is not flagged just because its usual temperature differs from another station’s; elevation and local conditions can explain those differences.
- **Question 1 — data to use:** each issue row in `flags.csv` gives the station, channel, time range, action (`exclude`, `correct`, or `keep`), and evidence in `note`.
- **Question 2 — technician visit:** `technician_destination` and `technician_reason` are filled on the highest-priority issue row. The ranking is based on observed readings excluded by channel-specific fault flags.

## What I did not get to

I ran the checker on the supplied data pack, but I have not independently checked it against a second, unseen pack. The checks identify evidence for review; they do not confirm a physical fault in the field. Missing readings are not filled in, and sensor readings are not recalibrated automatically.
