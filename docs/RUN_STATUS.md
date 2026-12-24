# Status

Evidence that involves real proofs is kept outside this public repository. "Passed" means carried out, not merely that test code exists.

| Test | State | How |
| --- | --- | --- |
| 01 path with spaces and Japanese, offline | partly | copy started from such a path, no connection to another computer seen; a fresh Windows account and a cut network were not tried |
| 02 originals unchanged, wrong inputs | partly | hashes compared, wrong pair reported and blocks a return version; final comparison repeated at delivery |
| 03 left, right, page numbers | automatic checks passed | visual confirmation by the user is open |
| 04, 05 quotations, difficult text | passed | synthetic pages |
| 06 rotation, crop box, zoom | geometry passed | Windows display scaling at 125 % not tried |
| 07 scans, fallback to a rectangle | passed | synthetic and real |
| 08 decisions survive a killed process | passed | the case "edit, then accept" by unit test |
| 09 import again, wrong lines | passed | kit examples |
| 10 keys, input method, double click | partly | simulated input method only |
| 11 double start, conflicts, lock, interruption | partly | double start and a killed process in the real program; conflicts and interrupted export by unit test; a full disk and a locked record not tried in the real program |
| 12 restore elsewhere | passed | synthetic record |
| 13 existing annotations unchanged | passed | real annotated proofs |
| 14 Acrobat | partly | opened and saved again by script, annotations identical; reading and print preview are for the user |
| 15 repeated export, nothing unapproved | passed | |
| 16 differing versions | partly | synthetic |
| 17 Word | passed | opened, saved and exported in Word |
| 18 index density | counting passed | hand calculation on a real chapter open |
| 19 screen sizes, keyboard round | partly | layout at 1366 and 1920 wide and at the size that 200 % scaling leaves; the complete Tab order was not walked through |
| 20 long original | not run | memory and waiting time not recorded |
| 21 log and package without private text | passed | bin/check_public.py, server tests |
| 22 five real places from start to end | partly | all chapters exported with trial corrections; choice of places by the user open |

Known limits: pencil marks under about 1.3 mm are not detected; drawing a rectangle needs the mouse; creating an item cannot be undone, only rejected.
