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
| Camera control, RAW format, sensor limits, image circle | Measured on the hardware in early December, before this software was written |
| Complete software, from the camera command to the published result | Run with simulated sensor data and a simulated depth scan only |
| Reading RAW files | Checked with real files of two camera brands |
| Container on the Jetson, live capture, live scan | **Not yet run on the hardware** |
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
        DET --> GEO["position, real size,<br/>type"]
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

    Note over OP,UE: Start of a shoot, camera rig at its start position
    OP->>NODE: setup_scan.sh (work light on)
    NODE->>RIG: request depth snapshot
    RIG-->>NODE: depth maps, camera pose
    NODE->>NODE: 3D points in the stage frame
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
    OP->>NODE: rig back to its start position: setup_scan.sh, then trigger.sh
```

| Change on the set | What to do |
|---|---|
| Lamp dimmed, recoloured, switched off or on again | `trigger.sh` |
| Lamp moved or added | Camera rig back to its start position, `setup_scan.sh`, then `trigger.sh` |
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
| 5. Locate | [`geometry.py`](src/geometry.py), [`state.py`](src/state.py) | Position and real size |
| 6. Classify | [`classify.py`](src/classify.py) | Type of virtual light |
| 7. Build maps | [`build_maps.py`](src/build_maps.py) | Sky map and environment map |
| 8. Publish | [`node.py`](src/node.py), [`server.py`](src/server.py) | Numbered result |

### HDR merging

One photograph cannot hold both a lamp and a dark wall. Several exposures of the same view (a _bracket_) can. The sensor responds linearly, so the signal above the black level divided by the exposure time gives the same light value in every exposure:

```
light = (signal - black level) / exposure time
```

Example: a RAW value of 6048 at 1/500 s with a black level of 2048 gives 4000 / 0.002 s = 2,000,000 counts per second. For each pixel, all exposures without saturation are combined. The report lists how well neighbouring exposures agree; a mismatch reveals flickering lamps or a wrong exposure time.

### From pixel to direction

A fisheye lens turns the angle from its optical axis into a distance from the image centre. For the equisolid design:

```
r = 2 f sin(angle / 2)
```

The calibrated orientation of the camera then turns this direction into the stage frame.

### Detecting lamps

The brightness threshold is lowered step by step from the brightest pixel. Every bright spot that appears separately is a candidate. When two candidates grow together, the weaker one is kept only if it stands out clearly. The LEDs of one panel therefore become one light, while two neighbouring lamps stay separate.

### Locating lamps

```
position = camera position + distance x direction
```

The distance comes from the scan. A line is drawn from the capture camera in the direction of the lamp, and the first dense group of scan points along it is the lamp housing. This works because the capture camera sees the glowing face directly, so nothing else can stand in between. The depth camera usually sees the back of the fixture, which has cables, vents and labels that stereo vision can match, unlike the evenly bright face. The depth of the housing is subtracted (`housing_depth_m`).

With the distance, the angular size becomes a real size, and the light arriving at the camera becomes the strength of the lamp (inverse-square law):

```
intensity = illuminance at the camera x distance²
```

### Choosing the light type

| Type | Condition | Represents | Unreal Engine |
|---|---|---|---|
| `area` | Real size of the face at least 0.35 m | LED panel, softbox, bounce board | Rect Light |
| `spot` | At most 0.15 m | Fresnel, open-face lamp | Spot Light |
| `directional` | Position unknown, compact and strong | Fallback | Directional Light |
| (sky) | Position unknown, large or weak | Fallback: stays in the sky map | Sky Light |

Between 0.15 m and 0.35 m, the brightness of the face decides once it is calibrated, and its shape (round or rectangular) until then.

---

## Interfaces

### HTTP, port 8080

| Request | Answer |
|---|---|
| `GET /status` | `state` (`idle`, `capture`, `scan`), `sequence` (number of the last result), details of the last job |
| `GET /results/<n>/<file>` | A file of result `<n>`. `latest` can be used instead of a number |
| `POST /capture` | Starts a capture |
| `POST /scan`, `POST /scan?add=1` | Starts a scan, or adds a view to it |

`POST` answers at once with code 202, or with 409 if a job is already running. A receiver asks for `/status` regularly and loads the files when `sequence` has changed.

> The interface has no password. Use the node on a trusted local network only.

### Files of a result

| File | Content |
|---|---|
| `lights.json` | The light list, see below |
| `sky.exr` | Sky map, 1024 x 512, 32-bit floating point, linear Rec. 709 |
| `environment.exr` | The same panorama including the lamps |
| `merged_fisheye.exr` | The merged HDR image |
| `preview.jpg` | Fisheye image with numbered detections; masked areas in purple, rejected spots as red circles |
| `report.json` | Exposure check, rejected spots with reasons, warnings, time per step |

### Coordinates

All positions and directions use the **stage frame**: origin at the start position of the camera rig on the floor, X forward, Y to the right, Z up, in metres. The axes are those of Unreal Engine, so **Unreal centimetres = value x 100**, without swapping axes.

The panoramas have yaw from -180° (left edge) to +180° (right edge) and look forward (+X) in the centre column.

### `lights.json`

An example from a simulated scene:

```json
{
  "format_version": 1,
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
      "position_m": [3.0007, 1.6052, 2.0009],
      "position_source": "scan",
      "direction_from_probe": [0.13039, 0.97797, 0.16299],
      "aim_direction": [-0.27485, -0.88115, -0.38475],
      "aim_source": "default",
      "beam_angle_deg": null,
      "beam_source": null,
      "size_m": [0.6107, 0.3095],
      "size_deg": [11.35, 5.77],
      "roll_deg": 0.1,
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
| `on` | `false`: a known lamp that is no longer visible. Such an entry has only `id`, `type`, `position_m` and `size_m` |
| `position_source` | `scan`, `ceiling`, or `null` if the position is unknown |
| `aim_direction`, `aim_source` | Direction in which the light travels. `default`: towards `stage_target_m`. `probe`: from the lamp through the capture camera |
| `beam_angle_deg` | Full angle of the beam. The Outer Cone Angle of Unreal Engine is **half** of it |
| `size_m`, `roll_deg` | Long and short side of the face, and the angle of the long side above the horizontal |
| `colour_rgb` | Linear Rec. 709, strongest channel = 1 |
| `luminance` | Brightness of the face (cd/m² when calibrated) |
| `intensity` | Strength of the lamp (cd when calibrated). For area and spot lights |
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

**Placement.** The camera must see the glowing faces of the lamps, so it stands in front of them, tilted towards the stage. No lamp should stand in front of the LED wall as seen from the camera.

1. **Masked areas.** Measure the corners of the LED wall in the stage frame and enter them under `masked_areas`, in order around the area.
2. **Stage target.** Enter the point the lamps are aimed at, usually the chest of the performer (`stage_target_m`).
3. **First capture.** Switch on two or three lamps that are far apart and run `./trigger.sh`. The warning about the missing pose is expected. Open `preview.jpg` at the printed address and note the numbers of the lamps.
4. **Measure** the position of the capture lens and of the middle of each lamp face with a tape, in metres from the stage origin: forward, right, up.
5. **Compute the orientation:**

```bash
./calibrate_probe.sh --position 2.60 -1.40 1.50 \
    --reference 3  3.00 1.60 2.00 \
    --reference 4  4.60 1.30 2.40
```

`--reference` takes the number of a lamp and its measured position. With three lamps, the printed remaining error shows how well the measurements agree; above 2°, check them.

6. **Check** with `./setup_scan.sh` and `./trigger.sh`: the purple area in `preview.jpg` must cover the LED wall, and the printed positions should match the tape.

If the floor in the scan is not at a height of 0 m, or the wall is at the wrong distance, correct `tracking_to_stage`. The scan prints the extent of its points for this check.

---

## Running a shoot

1. Place the camera rig at its start position and start the rig software.
2. Switch a **work light on**, so that the backs of the fixtures are visible. Keep the rig still:

```bash
./setup_scan.sh
```

3. Switch the **work light off** and the shooting lights on. Keep people out of the view of the capture camera:

```bash
./trigger.sh
```

The command prints the lights and any warnings:

```
 id  type        position x, y, z (m)    from     size (m)        share   colour
  1  area        3.00, 1.61, 2.00        scan     0.61 x 0.31     34.6%   5907 K
  2  spot        4.60, 1.30, 2.40        scan     0.14 x 0.13     23.8%   4264 K
```

4. If a lamp has no position, turn the camera rig towards it, run `./setup_scan.sh --add` and trigger again.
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
| `ceiling_height_m` | If set, lamps high above the scan are placed on the ceiling |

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
- **Aim and beam angle are assumed.** They are not visible in the lamp itself. Lamps are assumed to point at the stage target. Estimating both from the area a lamp illuminates is planned.
- **One viewpoint.** Lamps facing away from the camera are not measured correctly, because the camera sees their spill instead of their face. The brightness towards the camera is assumed to equal the brightness towards the stage. For focused lamps, this is only an approximation.
- **Faces seen at an angle** appear narrower than they are.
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
| `The camera rig moved` | Put the rig on a tripod and repeat the scan |
| A light has no position | Work light on its housing, housing in the view of the depth camera, `--add` view; then lower `min_points` |
| All positions are too far or too near | `housing_depth_m`, probe position |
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
├── data/                   # Not tracked: captures, results, state
├── trigger.sh  setup_scan.sh
├── calibrate_probe.sh  reprocess.sh  run_flicker_test.sh
├── docker-compose.yml  Dockerfile  requirements.txt
└── README.md  directory_structure.txt
```
