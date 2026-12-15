# Accuracy and limits

What VLM Spot Inspector reads well, how that was checked, and what it can't read.

## How 1.6.8 was checked

Before the fleet rollout, every value the reader marked **READ** was compared with the photo itself:

- 26 missions from four robots (OC-RBT671-02-00, -07-00, -13-00 and -16-00), 3 to 5 December 2026;
- four dryer runs on 07-00, 10 and 11 December;
- two lab missions on 07-00, 9 December.

That's 614 photos, 162 dial readings and 20 drive-screen readings. The drive screens were compared with a set of 53
screens read by eye.

## Results

| | Result |
|---|---|
| **Dial gauges** | Two photos of the same gauge (close-up and wide shot) agree within **1.3 psi on average**, 4.5 psi at most, on 0–200 psi gauges (45 pairs). Apart from the cases below, every READ dial value matched the photo by eye. |
| **Panels with two gauges** | Both gauges read on 34 of 34 photos. |
| **Drive keypads** (speed, frequency, current) | 20 of 21 READ values correct. The 21st reads 50.2 A where the blurred photo may show 50.3 A. |
| **Thermal and acoustic stops** | All 248 skipped correctly; nothing sent to Orbit for them. |

Wrong READs found during the check, and what was done:

- A gauge cut off at the bottom of the photo was read on its small inner bar scale (7.1 instead of about 104 psi).
  1.6.8 now sends readings like this to REVIEW.
- Two 0–600 kPa gauges on 13-00 were sent as psi. The values were right; the asset table had the wrong unit and is
  now corrected.

Steeply tilted gauges can read 2 to 4 psi low because of the viewing angle.

## What it can't read

These come back as NO READING or REVIEW whatever the version. They need a change in the mission or more memory on
the robot, not in the reader:

| Case | Why | Fix |
|---|---|---|
| The camera missed the instrument | A close zoom that misses by a few centimetres shows only the wall or pipe above it. | Re-record the step with a little less zoom. |
| The photo shows a label or a warning sign | The PTZ was aimed next to the instrument. | Re-aim the step at the screen or gauge. |
| Far, blurred or glare-covered screens | The digits can't be read reliably. | Re-record closer, at a different angle. |
| Flow tubes (rotameters) and level gauges | They need the AI model, which needs about 4.4 GB of free memory. Robots shared with other extensions rarely have that. | More free memory on the robot, or a dedicated robot. |

`sites/ALL_SITES/RERECORD_2026-12-05.csv` lists the mission steps found to need re-recording.

## How to read the status in practice

- **READ** values are safe for trends, reports and alarms.
- **REVIEW** values are usually right but should be looked at before acting on them.
- **NO READING** that repeats on the same inspection every run points to the photo, not the reader.
