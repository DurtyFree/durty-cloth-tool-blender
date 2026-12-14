# Developing Durty Cloth Tool Link

This is the technical reference for the Blender add-on: how the code is organised, how it talks to Durty Cloth Tool
and gta.clothing, how it is tested on which Blender versions, and how a release is built. The user-facing guide is
the [README](/README.md) and the public documentation; the contribution workflow (setup, checks, texts, pull
requests) is in [CONTRIBUTING.md](/CONTRIBUTING.md), and agents start with [AGENTS.md](/AGENTS.md).

This repository is public. Everything here describes the add-on's own open-source code. Durty Cloth Tool's internals,
gta.clothing's services and the release infrastructure outside this repository are not documented here.

## Repository layout

```
durty_cloth_tool_link/          the extension: blender_manifest.toml, the modules, translations, icons, LICENSE, NOTICE
durty_cloth_tool_link/dct_link/ the Creator Link client, vendored byte for byte (read-only here)
tests/                          pytest tests (no Blender needed) and their fakes in tests/support
tests/blender/                  the smoke test that runs inside Blender, with a Sollumz stand-in
tools/                          manifest, vendoring and release checks, Blender smoke and screenshot runners, avatar
                                measurement
docs/                           this document and the README images (docs/images)
.github/                        CI and release workflows, issue forms and the pull request template
```

Only `durty_cloth_tool_link/` goes into the extension archive. `pyproject.toml` and `requirements-dev.txt` exist for
the tests only.

## Architecture

The add-on is a Blender extension (`blender_manifest.toml`, schema 1.0.0) with one rule above all: logic lives in
modules that do not import Blender, so plain Python and pytest can test it, and the code that touches `bpy` stays thin.
`__init__.py` itself imports nothing from Blender.

### Modules without Blender

| Module | What it holds |
|---|---|
| `settings.py` | The version, public addresses, the extension repository per channel, limits, and the mapping from codes to texts |
| `strings.py`, `ped_strings.py` | Every English text (`EN`), the `Msg` type (a key plus fields) and the plural forms |
| `translations/` | The other shipped languages, three modules each (`<locale>`, `garment_<locale>`, `ped_<locale>`), registered in the add-on's own translation context; description texts (keys ending in `.desc`) also in Blender's default context `*`, where Blender looks every tooltip up |
| `link.py` | `LinkController`: connecting, sign-in, Live Preview, Texture Checks, model pushes, what Durty Cloth Tool opens in Blender, the linked cloth's picture, temporary folders |
| `pixels.py` | Reading Blender's float pixels into RGBA8 rows, change detection and dirty rectangles, in small steps per timer tick |
| `bundle.py` | Collecting a Sollumz export (one `*.ydd.xml` and its `*.dds` files) into a model push |
| `garment.py` | Garment Fitting maths: types and slots, the type a file name names, import units and exports normalised to 1 m, markers and their plausibility, Align to Body, regions, the fit check, problem colours, Push Out of Body by region, Fix Spikes, seam welding, Check Tears in the game's poses (skinning with the Reference Data Pack's poses, the seams that open and the cloth stretched until it tears), faces turned away from the body and the back shell, choosing among LOD candidates by their holes, Validate's checks, pose presets, the next-step hint |
| `garment_atlas.py` | Combine Materials without baking: which Method Automatic picks, the power-of-two atlas grid, each material's image placed in its square, the gaps filled from neighbouring colours, the UVs moved into their squares |
| `garment_avatars.py` | Joints of known Marvelous Designer and CLO stock avatars, as markers |
| `garment_body.py` | Downloading the hosted freemode body for the signed-in account and keeping each version, with the Reference Data Pack when that version lists it, and deleting a pack the current version no longer lists |
| `garment_reference.py` | The Reference Data Pack: checking its files against their limits, keeping it whole with a record of every file's size and SHA-256, reading its index, its upper-body cuts and its poses, Body Cut's choices (and the bare-arms cut Gloves switch to) and which of its parts each Body Cut, Arms and Legs setting shows |
| `garment_fit.py` | Fit on gta.clothing and Transfer Weights: preparing the upload, one run with polling and Cancel, the fits left today, the result's warnings (one line per region where weights were repaired, a generic line for a code the add-on does not know yet), the fit check's usual ranges and Check Tears' comparison with the game's own clothing |
| `garment_add.py` | Add to Project rules: the skeleton template's bones, the checks before anything is sent, the variation pictures, Durty Cloth Tool's answer |
| `ped.py` | Custom Ped maths: markers (click guide, Auto Markers, from an old rig), character checks, the rig result as an armature plan, test poses, local checks |
| `ped_link.py` | Custom Ped's part of the link: the template list, the rig with its progress, sending the rigged character |

### Blender side

| Module | What it holds |
|---|---|
| `addon.py` | Registration: translations, the logo icon, classes, the timer that drives the link, file-load, undo and depsgraph handlers |
| `state.py` | The single link controller and helpers the panels, operators and timers share |
| `host.py` | Blender I/O: the add-on's user folder, reading images, detecting paint strokes, Sollumz export and import, redraws |
| `ui.py` | The **DCT** tab: the Durty Cloth Tool, Get Connected, Linked Cloth, Live Preview, Model and Settings panels and their operators |
| `ui_garment.py`, `garment_host.py`, `garment_dct.py` | Garment Fitting's panel and operators, its mesh work in Blender (the freemode body's view objects for Body Cut, Arms and Legs among it: separate objects that are never measured, while the body itself stays the object every tool uses), and the Sollumz setup and export for Add to Project with what Validate measures of it (shaders, diffuse size, armature placement) |
| `ui_ped.py`, `ped_host.py` | Custom Ped's panel and operators, and its work on the character in Blender (markers, ray casts, applying a rig, GLB export) |
| `preferences.py` | The add-on preferences, mirroring the sidebar's Settings |

**Work On** in the Durty Cloth Tool panel switches the tab between three views (Linked Cloth, Garment Fitting, Custom
Ped) so unrelated tools never show together. Garment Fitting and Custom Ped share one pattern: a next-step line, five
numbered stages that open when they hold the next step and fold with a tick when done, and closed **Options**
sections for rarely changed settings.

### Threads and timers

Blender's API is single-threaded. `LinkController.poll` runs on the main thread from a `bpy.app.timers` timer and
drives the dct_link session with bounded work per call; session callbacks run inside that call. Network calls to
gta.clothing (sign-in, renewal, assertions, the body download, fitting) run on worker threads that never touch
Blender, and the timer only checks whether they finished. Long work on the garment (Prepare Garment, Combine
Materials, Fix Spikes, Check Tears) runs as a modal step that a timer advances stage by stage; Check Tears in the
game's poses measures one pose per stage. While Blender's thread is busy for a while (a bake, a long
export), dct_link's keep-alive daemon thread (on by default) answers Durty Cloth Tool's pings on the loopback socket
so the connection stays up; it never runs a callback, and what it read reaches the add-on with the next poll. Never
block Blender's interface: new network or disk work goes into a background task that a timer checks.

### Gloves (Experimental)

The Gloves type (`gloves`) goes into the Body slot (`uppr`), where the game keeps gloves together with the ped's arm
skin. Both ids are appended at the end of `CATEGORIES` and `SLOTS` in `garment.py`, because Blender keeps the chosen
type and slot by their place in those lists. What the type changes, and where:

- **Flags.** What sets gloves apart is held on their `GarmentType` in `garment.py` (`markers_optional`,
  `auto_markers`, `skin_locked`, `thickness`, `push_region`, `pair`, `arm_skin`), read through `markers_optional`,
  `markers_skipped`, `runs_auto_markers`, `skin_locked`, `offers_thickness`, `offers_push_region`, `is_pair` and
  `garment_add.arm_skin`; no tool asks for the `hand` family to decide them.
- **Markers.** Its family is `hand`, whose markers are the two wrists (`HAND_MARKERS`). Auto Markers does not run for
  it (`runs_auto_markers` is false; the button is disabled with the reason `garment.why.gloves-auto-markers`), since
  gta.clothing puts gloves made on the hands and upright gloves side by side on the hands without markers. The
  markers are optional (`markers_optional`): without them (`markers_skipped`) the next step is Fit on gta.clothing
  and the tools that wait for Align to Body run as they are. With both wrist markers (from a preset, or placed by
  hand), Align to Body moves everything on each side of the centre between them by that side's shift, so each
  glove's wrist lands on the hand joint (`AlignPlan.sides`); it never turns or scales them.
- **Settings.** Shows Skin is on and locked (`skin_locked`): the checkbox is disabled, the stored value of the cloth
  never turns it off, and Add to Project sends `skin` true. Prepare Garment shows no Thickness and adds no back
  shell (`offers_thickness`), and Push Out of Body shows no region and works on the whole cloth
  (`offers_push_region`).
- **Body Cut.** When the type becomes Gloves (picked, or guessed by Import Garment), Body Cut switches to the
  Reference Data Pack's first cut whose display name is `bare_arms` (`garment_reference.gloves_cut`). It changes
  only the view, happens once per change of type, and does nothing without the pack or such a cut.
- **Validate.** For a pair (`is_pair`), `two_gloves` checks that every connected part of the mesh lies wholly on one side of the body's
  centre plane (x 0) and that both sides have one; otherwise Validate warns with `two-gloves`.
- **Fit on gta.clothing and Transfer Weights.** The request carries the drawable type `uppr` and the category
  `gloves` (`SERVICE_CATEGORIES` in `garment_fit.py`). Two wrists make no whole arm chain, so no markers are sent.
  The fit check has no usual ranges of game clothing for this slot. When gta.clothing cannot put the gloves on the
  hands (not one glove on each side, or a part such as a strap between them), it fits them as ordinary clothing and
  warns with `gloves_not_placed` (`fit.warning.gloves-not-placed`).
- **Type guess.** `glove`, `mitten` and `gauntlet` with their plurals, and Turkish `eldiven` with `eldivenler`,
  `eldiveni` and `eldivenleri`, as whole words.
- **Arm cuts.** In GTA V a top is worn with one of the base game's arms drawables, and gloves are part of it, so
  gloves are made per **arm cut**: the three-digit number of a base-game arms drawable with bare hands, `000` for the
  bare arms. `garment_add.ARM_CUTS` is the dated list per gender (a CodeWalker probe of PC Legacy, title build
  1.0.3889.0, on 2026-10-28; the numbers left out hold no arms), the only place the numbers live in the add-on. Add
  to Project for Gloves shows the gender's cuts as toggles labelled `Arms NN` (`add.arm-cut`), from the
  `DCTLINK_PG_garment.arm_cuts` ticks: a `BoolVectorProperty` of `ARM_CUT_SLOTS` (16) entries, each at the index of
  its cut's number, so a stored tick never moves to another cut. The garment keeps its ticks as the numbers in the
  `dct_arm_cuts` tag (`arm_cut_ticks_text`); a garment without them starts with the bare arms. A tick the gender has
  no arms for (kept from the other gender) is not sent, and the add's checks refuse gloves with no cut ticked
  (`add.why.no-arm-cut`). Ticking never changes Body Cut.
- **Add to Project.** One `item.add` per ticked cut, one after the other from the same files and the one fit, each
  with `armSkin` set to its number and `uppr` and `skin` true (`AddJob.arm_cuts`, fixed when the add starts like the
  slot and gender, passed as `arm_skins` to `ItemAdd.start` in `link.py`); no other type sends it. Durty Cloth Tool
  takes that cut's arm skin from the user's own game files and merges it into the gloves; the add-on sends no game
  data. Durty Cloth Tool answers `item-refused` for a number that is no arm cut of the gender (and for a project
  that takes no clothing this way, so the gloves text names both), `game-required` when it cannot read that cut (no
  GTA V folder, or a game without a usable one) and `invalid-message` when it does not take the field. With several
  cuts, a refused cut goes to `ItemAdd.cut_failures` with its number and reason (`garment_add.gloves_cut_failure`,
  in the words for gloves of `GLOVES_RESULT_KEYS`) and the next cut is sent. An answer in `ItemAdd.STOP_CODES` (the
  user's Cancel, a withdrawal, a lost link, or one Durty Cloth Tool would give every cut, such as `item-limit` or
  `busy`) stops the cuts after it, and so does a cut that cannot be sent. With nothing added the stop's own message
  stays; once cuts were added, a message in words for gloves says how many and why the rest were not sent (cancelled,
  the connection ended, or refused with the reason below: `add.result.gloves-stopped-*`), never a message that says
  nothing was added; a cancel or a lost link on the last cut says the same. Only the user's Cancel in Blender
  (`ItemAdd.cancel`, kept on the plan) is a cancel: dct_link's own withdrawal after `ItemAdd.TIMEOUT`, answered by
  Durty Cloth Tool or not, stops the cuts with the lost-link message (there is no text of its own for a timeout of
  several cuts), a refusal sent with it is still listed, and an add of one cut says it took too long. A cut added
  although its cancel was sent counts as added. A late refusal (`item-add-late`) confirms only the user's cancel of
  the current add when nothing of it was added; every other message stays. A late answer (`item-add-late`) for an earlier add only links
  its cloth in Blender while a newer add is under way, and for gloves on several cuts says one more cut was added
  after all (`add.result.gloves-late`) and, when it is the first cloth, makes it the added one. Blender links the
  first cloth Durty Cloth Tool added; when that fails, the final message stays a warning and lists it. Otherwise the
  final message counts the added and the refused cuts (`gloves_outcome`) and the panel lists each refusal below it,
  also when the last cut was refused for every cut. Gloves on several cuts collect the checks of every cut, each
  finding once, so a refused cut's checks stay shown. One cut keeps the messages of any other
  add. The state an answer reads is set before each add is sent, and the answer's callback is attached last,
  because a request that failed at once answers as soon as it is attached.

### Texts

Logic never stores or compares displayed text. It passes keys and `Msg` values, and the panels render them in
Blender's interface language when they draw. Logs, the system console and Copy Diagnostics stay English. The rules for
keys, plural forms and translations are in [CONTRIBUTING.md](/CONTRIBUTING.md#-texts-and-translations).

Blender translates labels in a property's `translation_context`, but it looks tooltips up in its default context `*`,
whatever context the property or operator has: property descriptions, enum item descriptions and `bl_description`
(checked in Blender's source on 4.2 and `main`, and with Blender 5.2 in German on 2026-10-31). Therefore
`translations.blender_tables` registers every text in the add-on's context `DurtyClothTool` and every description
text, the keys ending in `.desc`, in `*` as well. Labels and messages stay out of `*`, so Blender's translations of
common words never replace them. Every `description=`, `bl_description` and enum item description takes an
`EN["....desc"]` key (an empty item description shows no tooltip); `tests/test_translations.py` scans the add-on's
source for one outside that convention. A description whose English text equals one of Blender's own tooltips would
now also translate Blender's. The add-on's descriptions are its own sentences, so that is unlikely, but it has not
been checked against Blender's catalogue; a short generic description ("Not shown") is the likeliest to match.

## How the add-on talks to Durty Cloth Tool

The connection is the vendored `dct_link` package, the Creator Link client shared by Durty Cloth Tool's Python host
plugins. Its modules describe themselves in their docstrings; in short:

- **Finding Durty Cloth Tool.** `session.py` reads the endpoint file Durty Cloth Tool writes for the current Windows
  user, or probes its port, and connects only to `127.0.0.1`. Nothing of the connection leaves the computer.
- **The connection.** `ws.py` is a small WebSocket client for that loopback connection (no extensions, size limits
  that match the protocol). It can be polled, which is how Blender drives it.
- **The protocol.** `protocol.py` is the Creator Link protocol 2 wire format: message definitions, validation and
  frame codecs. Everything a peer sends is treated as untrusted and validated before use.
- **Signing in.** `auth.py` signs in to gta.clothing with a device code that Durty Cloth Tool can approve in its own
  window, or the browser can. For each connection it trades the access token for a short-lived sign-in assertion
  bound to that connection; only the assertion goes to Durty Cloth Tool. `tokens.py` keeps the tokens in the add-on's
  user folder, protected with Windows DPAPI for the current user.
- **What travels.** Live Preview streams RGBA8 frames with dirty rectangles (`pixels.py`); a model push sends the
  Sollumz export as `ydd-xml` (`bundle.py`); Add to Project sends the export, the colour variations and the cloth's
  settings; Custom Ped asks Durty Cloth Tool for the template list and the rig, then sends the rigged character as a
  GLB. Durty Cloth Tool answers with what the user asked for: cloths to open in Blender, the freemode skeleton built
  from the user's own game files, rig results.
- **What is selected.** `LinkController` keeps the project and the cloth selected in Durty Cloth Tool from its
  `event.project` and `event.selection` messages and the context it asks for after connecting. An `event.project`
  counts as another project only when the project's name, or having no project, differs from the one held: Durty
  Cloth Tool 4.0.6 and earlier send it with every selection change, and the same project again keeps the cloth details
  and the card's picture. A context answer can arrive after a newer event: the add-on counts the events it handled and
  drops a context answer it asked for before the newest one. A card picture Durty Cloth Tool cannot read
  (`unsupported-format`) is asked for again when a selection names that cloth, so selecting the cloth again in Durty
  Cloth Tool shows a picture repaired outside the tool.
- **Fitting.** `fit.py` is the client of gta.clothing's fitting routes, used by `garment_fit.py`. It uploads only
  the clothing's triangles in ped space, its markers and the chosen options, after checking them against the
  service's size rules. A result's report carries warning codes, among them the repair notes `weights_repaired_*`
  (one per region where weights that tore the clothing were repaired). The free reference route answers the usual
  ranges of game clothing and, when the server has them, the stretch statistics of the game's own clothing of the
  same gender and category; it uses none of the day's fits, and without the statistics Check Tears leaves its
  comparison out.

### Model pushes and live updates

`link.ModelPush` sends a Sollumz export to Durty Cloth Tool's 3D Preview (`model.push`) and keeps the lease Durty
Cloth Tool answers with. The rules, all in `link.py` and tested in `tests/test_link.py`:

- **Linked first.** Only a Drawable Dictionary linked to a cloth is pushed, by hand or automatically
  (`link_problem`, `model.block.not-linked`). A model opened from Durty Cloth Tool is linked when it is imported; a
  model made in Blender is linked once with **Link to DCT**: **Link to the Cloth Selected in DCT** stores the cloth and
  variation focused in Durty Cloth Tool (`LinkController.focused_link`) on the Drawable Dictionary and pushes it, and
  **Add as New Cloth** opens its mesh in Garment Fitting, whose Add to Project adds it and links it. Garment Fitting
  works on one garment, so a Drawable Dictionary with several meshes hands over the first by name, and the panel says
  which one (`model.link.one-mesh`); join the meshes first to add them as one cloth. The link is kept in the .blend
  file with the object.
- **Live by default from Durty Cloth Tool.** Opening a model from Durty Cloth Tool, and Link to the Cloth Selected in
  DCT, turn Push Automatically on in that scene (`turn_on_auto_push`) unless the user set it there before: the
  scene's `auto_push_chosen` records a change the user made, and that choice is kept.
- **Debounced and coalesced.** An edit of the pushed model sets the time of the next push (`schedule`, the delay in
  the add-on preferences, 1.5 seconds by default). Edits while a push runs move that time on; once the push ended,
  exactly one push follows with every change, never a queue. Every change the watcher sees also marks the model as
  changed (`ModelPush.changed`, `dirty`), also while no automatic push follows (Push Automatically off or paused,
  a save running, the first push still on its way); a push whose export began after the last change clears it. The
  panel says Updating Durty Cloth Tool (a push runs), Changes waiting (a change is not on the ped yet) or Up to date
  (`ModelPush.live_state`), never Up to date while a change waits.
- **Textures only when they changed.** Each push hashes the export's `*.dds` files (SHA-256). When they equal what
  Durty Cloth Tool has for the lease, only the `*.ydd.xml` is sent with `keepTextures`, and Durty Cloth Tool keeps
  the textures of the lease's previous push. When Durty Cloth Tool answers `lease-not-found` (dct_link then forgets
  the lease), the model is sent again with its textures as the first push of its binding.
- **Timing.** The timing counts the model push itself: Sollumz's export and the push until Durty Cloth Tool showed it,
  starting again after a discard that takes another cloth's model off the ped and for a push sent again with its
  textures. Every push Durty Cloth Tool showed writes one line to the system console, for example
  `Durty Cloth Tool Link: model push took 3.40 s (export 1.10 s, until shown 2.30 s, textures kept)`, so real
  timings are easy to record. A push slower than `settings.AUTO_PUSH_SLOW_SECONDS` (10 seconds) pauses automatic
  pushes, and the panel says to push by hand (`model.slow`); a quicker push by hand resumes them. Changes made
  meanwhile stay marked, and an Update from Blender that waits still runs once.
- **Update from Blender.** Durty Cloth Tool's 3D Preview can ask for the lease's model again
  (`model.pushRequested`). It is pushed like Push Model, also with Push Automatically off or turned off while it
  waits (Edit Mode, a running tool), once no push runs; a request for another lease is ignored.

The export runs in the add-on's timer step on Blender's main thread, as every Sollumz call must; the push itself
and its answer go through the connection's own thread.

`durty_cloth_tool_link/dct_link/VENDORED.md` records the dct_link version, the Creator Link protocol version and the
SHA-256 of every file. The package is developed in the Durty Cloth Tool repository together with Creator Link's
shared protocol package, and copied here with `tools/sync_dct_link.py`. Never edit the vendored files by hand:

```powershell
python tools/sync_dct_link.py <path to the Durty Cloth Tool checkout>   # replace the copy and rewrite VENDORED.md
python tools/sync_dct_link.py --check [<checkout>]                     # verify the hashes, and the checkout when given
```

The copy is synced from Durty Cloth Tool's `dev` branch. `--check` also compares with a Durty Cloth Tool checkout that
sits beside this repository. When that checkout is older than the vendored copy, it reports a difference even though
the copy is right; update the checkout or compare with `dev` instead.

## Network and data

The add-on connects to Durty Cloth Tool on `127.0.0.1` and to gta.clothing, and opens only gta.clothing, its
documentation and the Pleb Masters Community Discord in the browser. `tests/test_settings.py` lists every host the
repository may name (`ADD_ON_HOSTS` for what ships, `OTHER_HOSTS` for documentation, workflows and tests) and fails on
any other. A new address needs an issue and an owner decision first.

What reaches gta.clothing: the sign-in (with the computer's name unless the user turns that off), a confirmation for
each connection, the sign-out, the hosted body download (once per body version, with the Reference Data Pack when
that version lists one, behind the same ticket), Blender's update checks of the
extension repository, and, once the user agreed, clothing for Fit on gta.clothing or Transfer Weights with the
questions for the fits left today and the usual ranges and stretch statistics of game clothing. The add-on collects
no usage data.

Files the add-on keeps:

- the add-on's user folder (`bpy.utils.extension_path_user`): the install id, the protected sign-in, the hosted
  freemode body (one folder per body version) and Garment Fitting's saved pose presets (`garment-presets`). A body
  version that lists the Reference Data Pack keeps it in its own `reference` subfolder with the pack's `NOTICE.txt`
  and the add-on's record of every file's size and SHA-256 (`.kept.json`); a file that no longer matches the record
  makes the add-on treat the pack as missing. A version without the pack gets a `no-reference` marker, so it is not
  asked again. Each body download with online access deletes every pack the current body version does not list
  (a withdrawal), also when the body itself is kept or the user is signed out. A channel manifest that is missing
  (404) means no add-on release is published on that update channel yet: the download ends with `no-channel`,
  whose message names the channel, before any kept body or withdrawal is looked at, since the kept bodies are not
  split by channel. `no-body` stays for a manifest that names no valid body version and a body version without a
  file for this Blender;
- for a model push, a `dct_link_<random>` folder in the system's temporary folder that holds the Sollumz export only
  until it is read, and is deleted straight away;
- folders named `dct-<kind>-<random>` in the system's temporary folder for a model opened from Durty Cloth Tool
  (`open`), the export of Add to Project (`add`) and the character Create Custom Ped sends (`ped`), kept at a short
  path because Sollumz nests a model's name twice; stale ones from a Blender that closed are removed.

Never commit files from GTA V or data taken from them (models, textures, skeletons, meta files). Game-derived
reference data reaches the add-on only as the hosted Reference Data Pack, downloaded with the freemode body and
withdrawn by a body version that no longer lists it. The tests build their clothing, bodies, characters and a
synthetic pack from scratch (`tests/support/synthetic.py`, `tests/support/mannequin.py`,
`tests/support/synthetic_pack.py`).

Each pack file has a size limit (the index 256 KiB, a notice 64 KiB, a JSON file 16 MiB, a GLB 32 MiB, the whole
pack 128 MiB) and must be what its name says (UTF-8 text, a JSON object, a GLB without a required extension). A pack
that breaks a limit, or that cannot be had in full, is not kept, and the body is added without it. The add-on cannot
check the server's list of a pack's files, so it keeps its own record of each kept file's size and SHA-256 and checks
the kept files against it.

## Supported Blender versions

| What | Version | Where it is enforced or tested |
|---|---|---|
| Oldest Blender | 4.2.0 | `blender_version_min` in the manifest |
| Platform | Windows x64 | `platforms` in the manifest; DPAPI and the loopback connection to Durty Cloth Tool |
| Python | 3.11 (Blender 4.2 to 4.5) and 3.13 (Blender 5.x) | CI runs the tests with both, with numpy 1.26.4 and 2.3.4 as Blender bundles them, on Windows and Linux |
| Smoke-tested | 4.5 LTS and 5.2 LTS | `tools/blender_smoke.py`, run locally before a release and for Blender-side changes |
| Release build | 4.5.9 LTS | the official build pinned by SHA-256 in `.github/workflows/release.yml` |
| Sollumz | 2.8.0 or later, tested with 2.9.0 | `SOLLUMZ_MINIMUM` and `SOLLUMZ_TESTED` in `settings.py` |

Keep the code free of language features newer than Python 3.11. Version-specific behaviour the code knows about:
Blender before 5.2 cannot import the compressed hosted body (`garment_body.py` asks for the plain copy and otherwise
explains it), and Blender 5.2 can crash when a UV layer is added before the existing UVs are read (`garment_host.py`
reads them first).

## Tests and tools

Set up and run the checks as [CONTRIBUTING.md](/CONTRIBUTING.md#-running-the-checks) describes:

```powershell
python -m pytest
python tools/check_manifest.py
python tools/sync_dct_link.py --check
```

The pytest suite needs no Blender. It covers pixel conversion, Sollumz exports, settings and hosts, the shipped
languages, the manifest and the vendored copy, the release checks, Garment Fitting and Custom Ped on synthetic meshes,
and the whole link flow against a fake Durty Cloth Tool (`tests/support/fake_dct.py`) and a fake gta.clothing
(`tests/support/fake_link_api.py`) on `127.0.0.1`. It also enforces repository rules: no em dashes in texts and
documents, only known hosts, every relative path and document a text names exists here, and the SPDX header of every
add-on module.

### Blender smoke test

```powershell
python tools/blender_smoke.py --blender "C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"
```

For each `--blender` (repeatable) it validates the source, builds the archive into `dist/`, validates the archive, and
runs `tests/blender/smoke_in_blender.py` in a background Blender with a throw-away user folder, so your own Blender
settings and extensions are never touched and nothing is sent to gta.clothing. The smoke drives the link, Garment
Fitting (`tests/blender/garment_smoke.py`) and Custom Ped (`tests/blender/ped_smoke.py`) through their operators. A
Sollumz stand-in (`tests/blender/sollumz_stub.py`) is used unless you add `--sollumz <Sollumz extension folder>
--sollumz-site <folder with its szio package>` to test with a real Sollumz.

### Screenshots

`tools/blender_shots.py` walks the DCT tab through its states against the fakes in a Blender window and saves a
cropped screenshot of the sidebar for each:

```powershell
python tools/blender_shots.py --blender "C:\Program Files\Blender Foundation\Blender 5.2\blender.exe" --out <folder>
```

`--scenario garment`, `--scenario gloves` or `--scenario ped` walks Garment Fitting, the Gloves type or Custom Ped,
`--expanded` opens every collapsed panel, `--language de_DE` and `--theme light` give variants, and `--text-size 14`
shows what a narrow sidebar cuts or wraps; `--scale` sets Blender's interface resolution scale. The fakes sign in as
"Durty", the name the screenshots show. Tooltips are off for the run, so the pointer never covers the sidebar, and a
state with an opened section is scrolled only after it has drawn. A model made in Blender is linked with Link to the
Cloth Selected in DCT before it is pushed, as a user does.

Real content instead of the stand-ins: `--content <content.json>` names the project, the cloth (name, drawable type,
gender, collection, number, texture variations, texture `size`), its picture as RGBA rows (`thumbnailRgba`, `thumbnailSize`), a texture
variation as PNG (`paint`) and optionally a colour name (`colour`); the fake Durty Cloth Tool then shows them, and the
paint is the live preview's image and the map Edit in connected app opens. `--body <folder>` serves a locally built
hosted body (`freemode_*.glb`, `freemode_joints.json`) instead of the synthetic one, and `--garment <file>` (`.glb`,
`.gltf` or `.fbx`) with `--garment-type` is the garment of Garment Fitting. With `--docs`, `--prop <file>` adds a hat
after the garment: it is stood up and turned to the front when it is a game prop (a `p_` model from Durty Cloth Tool, which comes
in its anchor bone's space), then snapped to its anchor. `--character <file>` (`.glb`, `.gltf`, `.fbx` or `.blend`) with
`--character-name` is the character of Custom Ped instead of the mannequin (`--docs --scenario ped` needs one): its meshes go into a collection of that
name, and the shots click the first fix of each check, as a user does. Keep such files outside the repository.

`--docs` writes only the figures of the public Blender documentation, each under its documentation file name
(`blender-live-preview.png`, `garment-setup.png`...): the link figures with the default scenario, the Garment Fitting
figures with `--scenario garment` (with `--prop`, also `garment-prop-snapped.png`), the Custom Ped figures with
`--scenario ped` and `--character`. With `--docs`, the fake Durty Cloth Tool lists real ambient ped names as templates
(`DOCS_PED_TEMPLATES`; it still rigs on its made-up skeleton, whose bones the Check figure hides), and the template
search is opened by a click at `DOCS_TEMPLATE_BUTTON`, measured like `DOCS_ROWS`. The window is 1280 by 2100 pixels
(1280 by 1950 for Custom Ped) unless `--size` says otherwise, Region Overlap is
off so a figure ends where the panels end, and a sidebar taller than the window is scrolled a page at a time and
joined. Figures that show part of the sidebar take the rows in `DOCS_ROWS`, measured at the default interface scale on a
175 % display; look at them after a panel changes or with another scale. Dialogs
and the Work On list are opened through Blender's event simulation, so the run ignores real input. With `--body` and a
garment made for the freemode body, the elbow and wrist markers are moved onto the body's joints before Align to Body.
`--docs` refuses the gloves and ped scenarios, which make no documentation figures.

### Measuring an avatar

`garment_avatars.py` holds the joints of known Marvelous Designer and CLO stock avatars. To add one, export clothing
as FBX with the rigged avatar and run:

```powershell
blender --background --factory-startup --python tools/measure_avatar.py -- <the exported .fbx>
```

It prints the avatar's joints as markers in ped space and the pose's arm angle. Only these numbers go into the
repository, with the avatar's template id and where they were measured; never the avatar, its mesh or the file.

### Building the archive by hand

```powershell
blender --command extension build --source-dir durty_cloth_tool_link --output-dir dist
```

Install the result with **Install from Disk** to try it in your own Blender. `dist/` is ignored by Git.

## Versions and releases

Releases are made by the maintainers. Creating or moving a tag is a release action that needs the owner's explicit go.

- The version lives in `blender_manifest.toml` and in `VERSION` in `settings.py` (the tests check that they match):
  `X.Y.Z`, or `X.Y.Z-experimental.N` for an Experimental build. The channel follows from the version, and so does
  the channel manifest the body download asks for. No tool here stamps a version: `tools/blender_smoke.py` and a
  local build carry the committed version unchanged, so a build of `dev` asks Experimental as long as `dev` carries
  an Experimental version.
- The manifest's listing values (id, name, tagline, maintainer, type, website, tags, licence, platforms, permissions)
  must equal the listing in gta.clothing's extension repository; `tools/check_manifest.py` checks them and Blender's
  rules for taglines and permission texts.
- Pushing the tag `v<version>` on a commit of `main` starts `.github/workflows/release.yml`: the tests run, the
  pinned Blender validates and builds the archive, `tools/release_tool.py` gives every file the commit time so the
  archive is reproducible byte for byte and checks its contents, and the publish job (the only one with write access,
  running no repository code) creates the GitHub release with the archive and its SHA-256, as a pre-release for
  Experimental versions.
- A published release is never replaced; a fix gets a new version.
- The maintainers then publish the version in gta.clothing's extension repository, from which Blender updates installed
  copies on the matching channel. That step happens outside this repository.

## Keeping documents current

- Update this document in the same change when you change the architecture, the connection, what the add-on stores or
  sends, the supported versions, the tools or the release process.
- Keep the [README](/README.md) short: what the add-on does, requirements, install, getting started, limits and
  links. Step-by-step guidance belongs in the public documentation, which a change to a control or a step must follow.
- Replace a README image only with a real screenshot of the add-on that shows no private data; keep images in
  `docs/images` as WebP, well under 500 KB each, with descriptive alt text.

## Experimental 0.1.0-experimental.4

The vendored Creator Link client accepts progress while a live save is running and keeps waiting for its result.
Save to Cloth and Save as New Variation still finish only after Durty Cloth Tool confirms them. The source copy
and its hashes are recorded in the vendoring record; the add-on version matches this Experimental plugin release.
