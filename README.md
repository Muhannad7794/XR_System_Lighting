# XR_System_Lighting — Lighting Node

This repository holds the software of the **lighting node** of a base-free virtual production and augmented reality (VP/AR) system. The node measures the lighting of a real studio, so that **Unreal Engine 5** can light the virtual scene in the same way.

A **capture camera** with a circular fisheye lens stands still beside the stage and is connected by USB to a small computer (a Jetson). On request, the node takes a series of photographs with different exposures and turns them into two things:

| Output | Content | Used in Unreal Engine for |
|---|---|---|
| **Light list** (`lights.json`) | Position, size, type, colour and brightness of every lamp | One virtual light per lamp: direct light, falloff, shadows |
| **Sky map** (`sky.exr`) | The remaining light from all directions, without these lamps | Sky Light: soft ambient light and reflections |

The node is part of the **live system**, not an offline tool. After the one command that starts a capture, no manual step is needed.

---

## Contents

- [Status](#status)
- [How the node works](#how-the-node-works)
- [Operational workflow](#operational-workflow)
- [Design decisions](#design-decisions)
- [The processing steps](#the-processing-steps)
- [Interfaces](#interfaces)
- [Setup](#setup)
- [Calibrating a studio](#calibrating-a-studio)
- [Running a shoot](#running-a-shoot)
- [Configuration](#configuration)
- [Using another camera, lens or studio](#using-another-camera-lens-or-studio)
- [Tools](#tools)
- [Known limits](#known-limits)
- [Troubleshooting](#troubleshooting)
- [Related repositories](#related-repositories)
- [Directory structure](#directory-structure)

---

## Status

| Part | State (28 December 2026) |
|---|---|
| Container on the Jetson, live capture, live scan | Run on the hardware. Neighbouring exposures agree within 2 %, a capture takes about 13 s |
| Lamp position, tilt and size | Checked with a tape on two lamps (see [Locating lamps](#locating-lamps)): heights within 1 cm, distance (one lamp) within 1 cm, size within 14 %. Between repeated scans, a distance changed by up to 9 cm. A lamp moved to a completely different place is not tested yet |
| Spot lamps | Simulated only |
| Alignment to the room, scan while moving (`--sweep`) | Run on the hardware |
| Flicker | At 1/500 s: 0.6 % for the ceiling panels, 2 % for the filming lamps. At 1/8000 s: not known. This exposure reads 22 % brighter than 1/500 s, from flicker or an inexact shutter. With the present lamps, the effect on the result is about 1 % |
| Detection and classification limits | Starting values, to be tuned with real captures |
| Absolute brightness | Not calibrated; values are relative |

---

## How the node works

One service runs in a container on the lighting computer. It waits for requests, runs one job at a time and publishes numbered results.

```mermaid
flowchart LR
    CAM["Capture camera<br/>with fisheye lens"] -->|"USB, RAW files"| CAP

    subgraph RIG["Camera rig computer"]
        SNAP["rig streamer<br/>depth snapshot + pose"]
    end

    subgraph NODE["Lighting computer (this repository)"]
        CAP["capture<br/>bracket"] --> MERGE["decode, merge<br/>to HDR"]
        MERGE --> DET["detect lights"]
        SCAN["scan<br/>3D points of the room"] --> GEO
        DET --> GEO["position, tilt,<br/>real size, type"]
        STATE[("stored lights")] <--> GEO
        GEO --> MAPS["sky map<br/>without the lights"]
        MERGE --> MAPS
        GEO --> SRV["HTTP server<br/>numbered results"]
        MAPS --> SRV
    end

    subgraph PC["Workstation (Unreal Engine 5)"]
        TRIG["trigger command"]
        UE["light receiver:<br/>virtual lights, Sky Light"]
    end

    SNAP -->|"TCP 2002, setup only"| SCAN
    TRIG -->|"SSH or HTTP"| CAP
    SRV -->|"HTTP 8080:<br/>lights.json, sky.exr"| UE
```

The two rigs measure different things, and neither is enough alone:

| Device | Knows | Does not know |
|---|---|---|
| Capture camera (lighting node) | Direction, colour, brightness and apparent size of every lamp | How far away it is |
| Depth camera (camera rig) | The 3D position of every visible surface | Which surface is a lamp |

---

## Operational workflow

```mermaid
sequenceDiagram
    actor OP as Operator
    participant RIG as Camera rig
    participant NODE as Lighting node
    participant UE as Unreal Engine

    Note over OP,UE: Start of a shoot, rig software started at its floor mark
    OP->>NODE: setup_scan.sh --sweep (work light on)
    loop while the rig is moved past the lamps
        NODE->>RIG: request depth frame
        RIG-->>NODE: depth map, camera pose
    end
    OP->>NODE: Enter
    NODE->>NODE: 3D points, angle of the room, height
    OP->>NODE: trigger.sh (only shooting lights on)
    NODE->>NODE: bracket, merge, detect, locate, classify
    NODE->>NODE: publish result 1
    UE->>NODE: new result number?
    NODE-->>UE: lights.json, sky.exr
    UE->>UE: create lights, set Sky Light

    Note over OP,UE: During the shoot, the camera rig moves freely
    OP->>NODE: a lamp was dimmed: trigger.sh
    NODE->>NODE: same directions, stored positions stay valid
    NODE->>NODE: publish result 2
    NODE-->>UE: updated values
    UE->>UE: update the existing lights

    Note over OP,UE: A lamp was moved or added
    OP->>NODE: setup_scan.sh --sweep, then trigger.sh
```

| Change on the set | What to do |
|---|---|
| Lamp dimmed, recoloured, switched off or on again | `trigger.sh` |
| Lamp moved or added | `setup_scan.sh --sweep`, then `trigger.sh` |
| Rig software restarted | Start it at the floor mark, then `setup_scan.sh --sweep` and `trigger.sh` |
| Capture camera moved | [Calibrate the probe](#calibrating-a-studio) again |

This follows normal production practice: moving a lamp is a break in shooting anyway.

---

## Design decisions

### All processing runs on the lighting computer

Photographs stay on the node. Only a small text file and one small image travel to the workstation, which keeps its resources for rendering.

### The sky map does not contain the listed lights

A lamp that is both in the light list and in the sky map would light the scene twice. Each published lamp is therefore replaced in the sky map by the colour of its surroundings. The unchanged panorama is stored as `environment.exr` for comparison.

### LED wall excluded

An LED wall shows the output of the system. If the node measured it, the virtual scene would influence its own lighting, like a microphone in front of its own loudspeaker. Such areas are given by their corners in stage coordinates and are ignored in every step.

### The exposure is changed with the shutter only

Aperture would change the lens geometry. ISO would only amplify the signal after the light has been collected, which cannot recover a dark room at a short exposure. The shutter changes the amount of light itself. It costs little time: the exposures of the default bracket add up to about 0.3 s, while the transfer of the files takes several seconds.

### Results are complete or absent

A result is written to a temporary folder and renamed when all files are complete. Unreal Engine can therefore never read half a result. If a capture fails, the last valid result stays available.

### Unknown is stated, not guessed

A lamp without a known position is published without one. Values that are assumptions, such as the beam angle, are marked `"default"`.

---

## The processing steps

| Step | Module | Result |
|---|---|---|
| 1. Capture | [`capture.py`](src/capture.py) | One RAW file per exposure, settings checked |
| 2. Decode | [`decode_raw.py`](src/decode_raw.py) | Linear colour image, saturated pixels marked |
| 3. Merge | [`merge_hdr.py`](src/merge_hdr.py) | One HDR fisheye image |
| 4. Detect | [`detect_lights.py`](src/detect_lights.py) | Direction, outline, colour and brightness of each lamp |
| 5. Locate | [`geometry.py`](src/geometry.py), [`state.py`](src/state.py) | Position, tilt and real size |
| 6. Classify | [`classify.py`](src/classify.py) | Type of virtual light |
| 7. Build maps | [`build_maps.py`](src/build_maps.py) | Sky map and environment map |
| 8. Publish | [`node.py`](src/node.py), [`server.py`](src/server.py) | Numbered result |

### HDR merging

One photograph cannot hold both a lamp and a dark wall. Several exposures of the same view (a _bracket_) can. The sensor responds linearly, so the signal above the black level divided by the exposure time gives the same light value in every exposure:

```
light = (signal - black level) / exposure time
```

Example: a RAW value of 6048 at 1/500 s with a black level of 2048 gives 4000 / 0.002 s = 2,000,000 counts per second. For each pixel, all exposures without saturation are combined.

![The same merged image shown three times: dark with only the lamps visible, medium with the room visible, bright with the dark areas visible](docs/images/hdr_exposures.jpg)

*One merged image, displayed at three brightness levels. It holds the lamps, the room and the dark corners at the same time, which no single photograph does.*

The report lists how well neighbouring exposures agree; a mismatch reveals flickering lamps or a wrong exposure time.

### From pixel to direction

A fisheye lens turns the angle from its optical axis into a distance from the image centre. For the equisolid design:

```
r = 2 f sin(angle / 2)
```

The calibrated orientation of the camera then turns this direction into the stage frame.

### Detecting lamps

The brightness threshold is lowered step by step from the brightest pixel. Every bright spot that appears separately is a candidate. When two candidates grow together, the weaker one is kept only if it stands out clearly. The LEDs of one panel therefore become one light, while two neighbouring lamps stay separate.

A real capture from 28 December 2026, with two filming lamps:

![Fisheye photograph of the studio with two outlined and numbered lamps and the masked LED wall](docs/images/preview.jpg)

*`preview.jpg`. **Green:** detected lamps with number, type and distance from the capture camera. **Purple:** the masked LED wall. **Red cross:** a bright spot that was rejected because it is too weak to be a lamp. The person in front of the wall was blurred for this README.*

### Locating lamps

```
position = camera position + distance x direction
```

The distance comes from the scan:

1. The scan points inside the outline of the lamp, as seen from the capture camera, are sorted by distance. The nearest connected group is the lamp. This works because the capture camera sees the glowing face directly, so nothing else can stand in between. Points of the ceiling are left out.
2. A plane is fitted to these points. It gives a first estimate of the **tilt**, which is a few degrees wrong, because some points lie on flaps and frames. The outline corrects it: the tilt is changed until the corners of the outline, projected onto the plane, are as close to right angles as possible. If no plane fits, two usual tilts are tried: aimed at the stage target, and straight down (`tilt` shows `default` instead of `scan`).
3. The line from the capture camera through the centre of the lamp meets the plane at the **centre of the face**, not at its nearest edge.
4. The outline on the tilted plane gives the **real size**. Without the tilt, a face seen at an angle would appear too narrow.

If the depth camera only saw the lamp from behind, the points belong to the back of the housing, and its depth is subtracted (`housing_depth_m`).

A lamp that hangs outside every view of the scan gets **no position**. Without this check, the ceiling or wall behind it would be taken for the lamp.

The light arriving at the capture camera becomes the strength of the lamp straight ahead:

```
intensity = illuminance at the camera x distance² / cos(angle)
```

`distance²` is the inverse-square law. The cosine is Lambert's law for a flat, evenly glowing face: seen at an angle of 60°, it covers half the area and sends half the light.

The two lamps of the picture above, as published in `lights.json`:

| | Lamp 30 (softbox) | Lamp 31 (overhead panel) |
|---|---|---|
| Type | `area` | `area` |
| Position forward, right, up | 1.45, 1.36, 1.81 m | 0.91, 0.21, 2.16 m |
| Distance from the capture camera | 3.35 m | 2.19 m |
| Size of the face | 0.66 x 0.53 m | 0.48 x 0.46 m |
| Pitch of the face | -11° (slightly downwards) | -90° (straight down) |
| Colour temperature | 5535 K | 5396 K |
| Share of all measured light | 73.2 % | 8.6 % |

Compared with a tape measure:

| | Tape | Node |
|---|---|---|
| Lamp 30, height | 1.81 m | 1.81 m |
| Lamp 30, distance along the floor | 3.34 m | 3.33 m |
| Lamp 30, size | 0.58 x 0.58 m | 0.66 x 0.53 m |
| Lamp 31, height | 2.15 m | 2.16 m |
| Lamp 31, size | 0.44 x 0.44 m | 0.48 x 0.46 m |

### Aligning the scan with the room

The tracking frame starts in the direction the camera rig faces when its software is started. This is never exactly parallel to the room, and it differs after every restart. The positions in `studio.json` are measured parallel to the walls instead. Every new scan therefore measures two values:

- **Angle of the room.** Walls, screens and furniture stand mostly parallel or at right angles to each other. Viewed along the correct angle, their points fall into few narrow stripes. The angle with the strongest stripes is used.
- **Height.** The ceiling in the scan is moved to `ceiling_height_m`. This corrects the height error of the tracking.

The position on the floor is **not** corrected. The rig software must always be started at the same floor mark.

### Choosing the light type

| Type | Condition | Represents | Unreal Engine |
|---|---|---|---|
| `area` | Real size of the face at least 0.35 m | LED panel, softbox, bounce board | Rect Light |
| `spot` | At most 0.20 m | Fresnel, open-face lamp | Spot Light |
| `directional` | Position unknown, compact and strong | Fallback | Directional Light |
| (sky) | Position unknown, large or weak | Fallback: stays in the sky map | Sky Light |

Between 0.20 m and 0.35 m, the brightness of the face decides once it is calibrated, and its shape (round or rectangular) until then.

### Building the sky map

The fisheye image is unwrapped into a panorama of all directions. The listed lamps are then replaced by the colour of their surroundings, because they already exist as virtual lights:

![Two panoramas of the studio, above with both lamps, below with the lamps replaced by the colour of their surroundings](docs/images/sky_map.jpg)

*Horizontal axis: yaw, 0° is straight ahead. Vertical axis: angle above the horizon. **Above:** everything the camera sees. **Below:** the published sky map, in which both lamps are replaced by the colour of their surroundings. The plain area lies behind the camera and is filled with the typical colour of the room; the LED wall is black. The brightness is compressed for display.*

---

## Interfaces

### HTTP, port 8080

| Request | Answer |
|---|---|
| `GET /status` | `state` (`idle`, `capture`, `scan`), `sequence` (number of the last result), details of the last job |
| `GET /results/<n>/<file>` | A file of result `<n>`. `latest` can be used instead of a number |
| `POST /capture` | Starts a capture |
| `POST /scan`, `POST /scan?add=1` | Starts a scan, or adds a view to it |
| `POST /scan?sweep=1`, `POST /scan/stop` | Starts and ends a scan while the rig moves (at most 120 s) |

`POST` answers at once with code 202, or with 409 if a job is already running. A receiver asks for `/status` regularly and loads the files when `sequence` has changed.

> The interface has no password. Use the node on a trusted local network only.

### Files of a result

| File | Content |
|---|---|
| `lights.json` | The light list, see below |
| `sky.exr` | Sky map, 1024 x 512, 32-bit floating point, linear Rec. 709 |
| `environment.exr` | The same panorama including the lamps |
| `merged_fisheye.exr` | The merged HDR image |
| `preview.jpg` | Fisheye image with numbered detections; masked areas in purple, rejected spots as red crosses |
| `report.json` | Exposure check, rejected spots with reasons, warnings, time per step |

### Coordinates

All positions and directions use the **stage frame**: origin at the start position of the camera rig on the floor, X forward (the direction of the rig when its software was started), Y to the right, Z up, in metres. It is the frame of the camera tracking. The axes are those of Unreal Engine, so **Unreal centimetres = value x 100**, without swapping axes.

The panoramas have yaw from -180° (left edge) to +180° (right edge) and look forward (+X) in the centre column.

### `lights.json`

An example from a simulated scene:

```json
{
  "format_version": 2,
  "sequence": 2,
  "capture_id": "20270102_101500",
  "created_utc": "2027-01-02T09:15:08+00:00",
  "studio": "smile_lab",
  "pose_calibrated": true,
  "photometric_units": "relative",
  "probe_position_m": [2.6, -1.4, 1.5],
  "stage_target_m": [2.5, 0.0, 1.3],
  "sky_map": "sky.exr",
  "lights": [
    {
      "id": 1,
      "on": true,
      "type": "area",
      "position_m": [1.9595, 2.2098, 2.2987],
      "position_source": "scan",
      "direction_from_probe": [0.51711, 0.82819, 0.21606],
      "aim_direction": [0.33531, -0.76278, -0.55295],
      "aim_source": "scan",
      "rotation_deg": {"yaw": -66.27, "pitch": -33.57, "roll": -0.31},
      "beam_angle_deg": null,
      "beam_source": null,
      "size_m": [0.6266, 0.3139],
      "size_deg": [7.1, 4.4],
      "shape": "rectangular",
      "colour_rgb": [1.0, 0.9506, 0.8501],
      "colour_temperature_k": 5907,
      "luminance": 3753600.0,
      "illuminance_at_probe": 72452.0,
      "intensity": 684150.0,
      "illuminance_at_target": 206150.0,
      "clipped": false
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `id` | Stays the same while the lamp is recognised. Numbers are never reused |
| `on` | `false`: a known lamp that is no longer visible. Such an entry has only `id`, `type`, `position_m`, `rotation_deg` and `size_m` |
| `position_source` | `scan`, `ceiling`, or `null` if the position is unknown |
| `aim_direction`, `aim_source` | Direction in which the light travels. `scan`: measured tilt of the face. `default`: assumed, towards `stage_target_m` or straight down. `probe`: from the lamp through the capture camera |
| `beam_angle_deg` | Full angle of the beam. The Outer Cone Angle of Unreal Engine is **half** of it |
| `rotation_deg` | Rotation of the face in the convention of Unreal Engine: the light shines along X, its long side lies along Y. `null` if the tilt is unknown |
| `size_m` | Long and short side of the face: Source Width and Source Height of a Rect Light |
| `colour_rgb` | Linear Rec. 709, strongest channel = 1 |
| `luminance` | Brightness of the face (cd/m² when calibrated) |
| `intensity` | Strength of the lamp straight ahead (cd when calibrated). For area and spot lights |
| `illuminance_at_target` | Light arriving at the stage target (lux when calibrated) |
| `illuminance_at_probe` | Light arriving at the capture camera. For directional lights |
| `clipped` | `true`: brighter than the shortest exposure can measure, the real value is higher |

A light that is missing from a new list should be removed by the receiver.

### Depth snapshot from the camera rig, TCP port 2002

`GET /snapshot?frames=10` returns a NumPy `.npz` file with depth maps, lens values and camera pose. The format is described in [`geometry.py`](src/geometry.py). It is provided by `scene_snapshot.py` in [`XR_System_rig`](https://github.com/Muhannad7794/XR_System_rig). Any depth camera that delivers this format can be used.

---

## Setup

### Requirements

| Component | Requirement |
|---|---|
| Lighting computer | 64-bit Arm (Jetson) or x86-64, Linux, Docker with the Compose plugin. No GPU is used |
| Capture camera | Supported by [libgphoto2](http://www.gphoto.org/proj/libgphoto2/support.php) for remote capture, RAW files with a 2 x 2 colour pattern |
| Lens | Circular fisheye, manual focus |
| Mounting | Rigid stand with a locked head: a bump changes every direction. Mains power is recommended |
| Network | Same local network as the workstation and the camera rig. A cable is recommended |

The devices in use are declared in the `description` fields of `config/camera.json` and `config/lens.json`.

### Camera settings

Mode dial on **M**, manual focus, image format **RAW only**, automatic power-off **disabled**, long-exposure noise reduction and highlight priority **off**.

### Installation

On the lighting computer:

```bash
git clone https://github.com/Muhannad7794/XR_System_Lighting.git
cd XR_System_Lighting
docker compose build
docker compose up -d
docker compose logs -f
```

The build needs internet access. The log should end with `Lighting node ready on port 8080`; leave it with `Ctrl+C`. From now on, the node starts together with the computer.

Check that the container finds the camera, also after switching the camera off and on:

```bash
docker compose exec node gphoto2 --auto-detect
```

> The desktop of the computer may open the camera by itself and block it. On Ubuntu, this is done by the gvfs services `gvfs-gphoto2-volume-monitor` and `gvfsd-gphoto2`, which have to be disabled.

---

## Calibrating a studio

Needed once per position of the capture camera. Everything specific to a studio is in `config/studios/<name>/studio.json`.

All positions are measured **parallel to the walls**, from the floor mark below the camera rig: towards the LED wall, to the right, up. The angle at which the rig is started does not matter.

**Placement.** The camera must see the glowing faces of the lamps, so it stands in front of them, tilted towards the stage. No lamp should stand in front of the LED wall as seen from the camera.

1. **Masked areas.** Measure the corners of the LED wall and enter them under `masked_areas`, in order around the area.
2. **Stage target.** Enter the point the lamps are aimed at, usually the chest of the performer (`stage_target_m`).
3. **Ceiling.** Enter its height (`ceiling_height_m`).
4. **First capture.** Switch on two or three lamps that are far apart and run `./trigger.sh`. The warning about the missing pose is expected. Open `preview.jpg` at the printed address and note the numbers of the lamps.
5. **Measure** the position of the capture lens and of the middle of each lamp face with a tape, in metres.
6. **Compute the orientation:**

```bash
./calibrate_probe.sh --position 2.60 -1.40 1.50 \
    --reference 3  3.00 1.60 2.00 \
    --reference 4  4.60 1.30 2.40
```

`--reference` takes the number of a lamp and its measured position. With three lamps, the printed remaining error shows how well the measurements agree; above 2°, check them.

7. **Check** with `./setup_scan.sh` and `./trigger.sh`: the purple area in `preview.jpg` must cover the LED wall, and the printed positions should match the tape.

The scan prints the angle of the room, the height correction and the extent of its points. If the wall is at the wrong distance, the rig software was not started at the floor mark.

---

## Running a shoot

1. Place the camera rig on its floor mark, facing the LED wall, and start the rig software.
2. Switch a **work light on**, so that the fixtures are visible. Start the scan, move the rig slowly past every lamp, the walls and a part of the ceiling, and press Enter:

```bash
./setup_scan.sh --sweep
```

   Without `--sweep`, the rig stands still and one view is stored. This is more precise per point, but contains only what this view shows.

3. Switch the **work light off** and the shooting lights on. Keep people out of the view of the capture camera:

```bash
./trigger.sh
```

The command prints the lights and any warnings:

```
 id  type        position x, y, z (m)    from     size (m)      tilt       share   colour
  1  area        1.96, 2.21, 2.30        scan     0.63 x 0.31   scan       34.7%   5907 K
  2  spot        1.13, 1.62, 2.50        scan     0.17 x 0.13   scan       33.6%   4260 K
```

4. If a lamp has no position, turn the camera rig towards it, run `./setup_scan.sh --add` (also possible together with `--sweep`) and trigger again. Do not restart the rig software in between.
5. After every change of the lighting, run `./trigger.sh` again.

**From the workstation:**

```bash
ssh <user>@<address> XR_System_Lighting/trigger.sh
```

The exit code is 0 for success, 1 for a failure and 2 if the node was busy, so the command can also be called by other programs.

---

## Configuration

All files are read again for every job. A restart (`docker compose restart`) is only needed for a new `port`.

| File | Content |
|---|---|
| [`node.json`](config/node.json) | Port, active studio, address of the camera rig, map size, number of stored captures and results |
| [`camera.json`](config/camera.json) | Names and values of the camera settings, bracket, sensor levels, colour |
| [`lens.json`](config/lens.json) | Projection, centre and diameter of the image circle |
| [`detection.json`](config/detection.json) | Limits for detection, positioning, classification and recognition |
| `studios/<name>/studio.json` | Probe pose, stage target, masked areas, ceiling height |
| `studios/<name>/mask.png` | Optional hand-painted mask, same size as `preview.jpg`, black = ignore |

The settings that matter most:

| Setting | Meaning |
|---|---|
| `bracket` | `shutter` is the name used by the camera, `exposure_s` the real time. Cameras round their labels: 1/8000 s is in reality 1/8192 s |
| `black_level`, `saturation_level` | RAW values of darkness and of a full pixel. `null` uses the values stored in the file, which can be too high for the saturation. This would treat saturated pixels as valid |
| `colour_matrix` | Camera colours to linear Rec. 709. `null` uses the matrix LibRaw knows for the camera model |
| `photometric_scale` | Factor to cd/m², from a comparison with a light meter or a reference. `null` keeps relative values |
| `min_contrast` | How many times brighter than the room a lamp must be |
| `min_share` | Smallest part of all light a lamp must contribute |
| `housing_depth_m` | Distance between the back and the glowing face of a fixture |
| `match_angle_deg` | Largest change of direction at which a lamp counts as the same |
| `ceiling_height_m` | Height of the ceiling, corrects the height of the scan. `null` switches this off |
| `ceiling_lights` | `true`: lamps without a scan position are placed on the ceiling. Only for studios that film with lights mounted there |
| `max_unseen_start_m` | How far in front of the capture camera the scan may be empty |

---

## Using another camera, lens or studio

**Another camera** needs no code change if libgphoto2 supports it:

1. List its settings with `docker compose exec node gphoto2 --list-config`, and the possible values with `--get-config <name>`. The names differ between brands (for example `aperture` and `f-number`).
2. Enter them in `config/camera.json`.
3. Set `black_level` and `saturation_level` to `null`, or measure the saturation from an overexposed frame.

A camera with a different control library needs a class with one method in [`capture.py`](src/capture.py).

**Another lens** is described by its projection and image circle in `config/lens.json`. Measure the centre and diameter on a bright, full-size RAW image.

**Another studio:** copy a folder in `config/studios/`, enter its name in `node.json`, set the four `probe` values to `null` and follow [Calibrating a studio](#calibrating-a-studio).

---

## Tools

### Flicker test

Many LED fixtures are dimmed by switching them on and off very fast. A short exposure can catch more or less of this light. The test takes identical frames and compares each lamp between them. It also shows whether the shortest exposure is short enough. Dim the lamps as during the shoot, then run:

```bash
./run_flicker_test.sh
```

| Result | Meaning |
|---|---|
| `ok` | Difference between the frames of at most 5 % |
| `FAILED: flicker` | Replace the shortest exposures of the bracket by longer ones, with a smaller aperture if the lamps then clip |
| `FAILED: too bright` | The lamp clips at the shortest exposure: use a smaller aperture |

After changing the aperture, `expected_f_number` in `camera.json` must be changed too. The results are stored in `data/flicker_tests/`.

### Processing a capture again

The RAW files of the last captures are kept. After a change of a limit in `detection.json`, the effect can be seen without a new capture:

```bash
./reprocess.sh                      # the latest capture
./reprocess.sh 20270102_101500      # a specific one
```

The output goes to `data/reprocessed/` and is never sent to Unreal Engine.

---

## Known limits

- **Not real time.** A capture takes several seconds. Slow changes between or during takes can be followed, moving or flashing lights cannot.
- **Half of the sphere.** The camera sees 180°. The other half of the sky map is filled with the median colour of the visible half.
- **The beam angle is assumed.** It is not visible in the lamp itself. The tilt of small lamps is uncertain by several degrees, because few scan points lie on them.
- **The floor position of the rig is not corrected.** Starting the rig software 10 cm beside the floor mark moves the capture camera and the mask by 10 cm in relation to the scan.
- **One viewpoint.** Lamps facing away from the camera are not measured correctly, because the camera sees their spill instead of their face. Lamps are treated as evenly glowing flat faces. For focused lamps, this is only an approximation.
- **Faces seen at a very flat angle** (above about 60°) are measured less precisely. A softbox seen at 72° was measured 14 cm too wide.
- **Lamps seen from the side are measured too dim.** Real softboxes shine more strongly straight ahead than to the side. Turning one from 72° to 49° raised its calculated intensity by about 40 %, although its setting did not change. A brightness factor per lamp, set once in Unreal Engine, corrects this.
- **A moved capture camera is not noticed.** A turn of 1° shifts a lamp 3.5 m away by about 6 cm.
- **Lamps in front of the LED wall**, as seen from the camera, are partly covered by the mask. The node prints a warning.
- **Moved lamps** need a new scan. A lamp that is moved by less than `match_angle_deg` is not noticed.
- **The bracket assumes a still scene.** People moving in the view can leave traces in the sky map.

---

## Troubleshooting

| Problem | Check |
|---|---|
| `Another program is using the camera` | The gvfs services of the desktop (see [Installation](#installation)), or another gphoto2 process |
| `No camera found` | Camera switched on, USB cable, automatic power-off disabled |
| `The camera used ISO ... instead of ...` | Mode dial on M |
| `A setting in camera.json does not exist` | Setting names with `gphoto2 --list-config` |
| `The camera delivered several files per frame` | Image format is RAW + JPEG instead of RAW |
| `No answer from the camera rig` | Rig software running, address in `node.json`, TCP port 2002 |
| `The camera rig moved` | Put the rig on a tripod and repeat the scan, or use `--sweep` |
| `The direction of the room is not clear` | Show more of the walls, use `--sweep` |
| `The ceiling is at ...` | `ceiling_height_m`; otherwise restart the rig software |
| A light has no position | The lamp was not in the view of the rig: `--add` view or `--sweep`. Work light on its housing; then lower `min_points` |
| All positions are too far or too near | Rig software started beside the floor mark, probe position |
| All directions are turned by the same angle | Capture camera was moved: calibrate it again |
| Walls or reflections are detected as lamps | Raise `min_contrast` or `min_share`, or paint a `mask.png` |
| A lamp is missing | Reason under `rejected` in `report.json` |
| Exposures differ (warning) | Flicker test, `exposure_s` in `camera.json` |
| No answer from the lighting node | `docker compose ps`, `docker compose logs` |

---

## Related repositories

| Repository | Role |
|---|---|
| [`XR_System_rig`](https://github.com/Muhannad7794/XR_System_rig) | Software of the camera rig: tracking, depth, body data, depth snapshot for this node |
| [`XR_System_runtime`](https://github.com/Muhannad7794/XR_System_runtime) | Unreal Engine project: receives all data, renders and composites |
| [`XR_System_Occlusion`](https://github.com/Muhannad7794/XR_System_Occlusion) | Offline pipeline: calibration, occlusion analysis, validation of the complete system |
| [`XR_System_Tracking`](https://github.com/Muhannad7794/XR_System_Tracking) | Analysis and modelling of the camera smoothing |

---

## Directory structure

See [`directory_structure.txt`](directory_structure.txt) for the annotated tree. In short:

```
XR_System_Lighting/
├── config/                 # Camera, lens, limits and studios
├── src/                    # The node and its processing steps
├── diagnostics/            # Flicker test
├── docs/images/            # Pictures of this README
├── data/                   # Not tracked: captures, results, state
├── trigger.sh  setup_scan.sh
├── calibrate_probe.sh  reprocess.sh  run_flicker_test.sh
├── docker-compose.yml  Dockerfile  requirements.txt
└── README.md  directory_structure.txt
```
