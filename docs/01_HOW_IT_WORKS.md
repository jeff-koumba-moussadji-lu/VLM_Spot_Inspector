# How it works

This page explains what VLM Spot Inspector does on the robot, what each result means, and how it shares the robot
with other software. No technical background is needed.

## The big picture

```mermaid
flowchart LR
    A[Spot runs its<br/>Autowalk mission] --> B[PTZ photo stored<br/>on the robot]
    B --> C[VLM Spot Inspector<br/>on the Core I/O]
    C --> D{What is it?}
    D -->|dial, screen, display| E[Read the value<br/>and check it]
    D -->|thermal or acoustic stop,<br/>no instrument| F[Skip]
    E --> G[Result written<br/>back to the robot]
    G --> H[Orbit shows it on<br/>the same inspection]
```

- **Spot's mission doesn't change.** The robot never stops or waits for a reading. Photos are read in the
  background.
- **Everything runs on the robot's Core I/O.** No cloud service and no internet connection are used.
- **Results go to Orbit the normal way**, through the robot's own data store, and appear on the inspection they
  belong to.

## What happens to each photo

1. **Pick up.** The reader watches the robot's data store and takes every new photo from the **Spot CAM PTZ**.
   Images from other cameras and other extensions (thermal, acoustic) are left alone.
2. **Decide what it is.** It uses, from strongest to weakest:
   - Orbit metadata tags on the inspection (for example `type=dial range=0-200 unit=psi`);
   - the asset table, a list of every known inspection with its instrument, range and unit;
   - the inspection name (for example `PI` means pressure gauge, `TI` a thermal stop, `AI` an acoustic stop);
   - the photo itself.
3. **Skip what isn't an instrument.** A stop where another extension takes a thermal or acoustic picture is that
   extension's inspection. The PTZ photo there is only context, so it's skipped and nothing is sent to Orbit for it.
4. **Read.**
   - **Dial gauges:** the reader finds the gauge face, the needle and the printed numbers, and works out the value
     from the needle angle. Panels with two gauges get two values.
   - **Drive keypads** (speed, frequency, current): each row is read several times and the numbers must agree.
     Speed and frequency must also match an electric motor (rpm and Hz go together), otherwise they aren't trusted.
   - **Other displays:** the digits are read with text recognition.
   - **Harder instruments** (flow tubes, level gauges, unusual screens) need the AI model. It only runs when the
     Core I/O has about 4.4 GB of memory free.
5. **Check.** The value must fit the instrument: inside its range, in its unit, read on the right scale. Two
   independent pieces of evidence must agree before a value is called READ.
6. **Send.** The reading card and the Key Results go to Orbit, usually a few minutes after the photo.

## What the results mean

| Result | What it means | What to do |
|---|---|---|
| **READ** | The value was found and confirmed. | Use it. |
| **REVIEW** | A value was found but couldn't be confirmed. Often right, sometimes not. | Look at the photo before acting on it. |
| **NO READING** | Nothing reliable was found: the instrument isn't in the photo, it's blurred, behind glare, or it needs the AI model. | Look at the photo. If it happens every time, the mission step needs re-recording. |
| **SKIPPED** | No instrument at this stop (thermal or acoustic stop, or marked `none`). | Nothing. Nothing is sent to Orbit. |

The reader would rather say REVIEW than give a wrong number. A wrong value marked READ is the one thing it's
designed to avoid.

## What you see in Orbit

On each instrument inspection:

- **A reading card:** the photo with the needle, gauge face and numbers marked, the value, the unit and the
  status.
- **Key Results:** every value found (name, number, unit), plus **Reading status**:
  `2` = READ, `1` = REVIEW, `0` = NO READING.

The value names stay the same from one run to the next, so trends work. For alarms or reports, use only values
with Reading status `2`.

## Sharing the robot with other extensions

Most robots also run other extensions, for example hazard detection, a network logger or a Wi-Fi mapper. They must
keep running, so VLM Spot Inspector always gives way to them:

- **It waits for room.** It only starts a photo when at least **2.1 GB** of memory is free. If a robot never gets
  that much, it starts at **1.95 GB** after waiting an hour.
- **It never pushes the robot below 1.5 GB.** If memory drops under 1.5 GB while it's reading, it stops at once
  and tries that photo again later.
- **Results can come later on busy robots.** While Spot walks, the other extensions use more memory, so photos
  often wait and are read once the robot is back at rest. Their results still land on the same run in Orbit,
  usually within 15 to 30 minutes after the mission ends.
- **The AI model needs about 4.4 GB free.** On a robot shared with other extensions that's rarely available, so
  readings are done with computer vision alone. Dials and drive screens read well that way. Flow tubes and level
  gauges usually come back as NO READING.

## What is installed on the robot

| What | Where on the Core I/O |
|---|---|
| The program | `/data/home/spot/gauge-ai/app` (the previous version is kept in `…/gauge-ai/previous`) |
| Settings and the asset table | `/data/home/spot/gauge-ai/config/` and `/data/home/spot/autowalk-ai-data/` |
| Photos, queue, results, logs | `/data/home/spot/autowalk-ai-data/` |
| AI model files | `/data/home/spot/vlm-trial/models/` |
| The service | Docker container `spot-gauge-ai`, which starts with the robot |

No network port is opened and no firewall setting is changed. Nothing is installed on the technician's laptop;
the only file it adds there is a login key (see below).

## Security

- The Core I/O password is typed once per install. It's never saved, never put on a command line, and never
  written to a file, including support files.
- The first install creates a login key on the laptop (`spot_gauge_ai_ed25519` in the user's `.ssh` folder) and
  adds it to the robot, so later connections don't need the password. The package folder remembers the last
  robot's identity (`robot.conf`, `.known_hosts`), so the laptop notices if it's plugged into a different robot.
