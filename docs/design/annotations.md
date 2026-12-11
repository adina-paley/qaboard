# Annotations, and crops in collections (milestone 2 of 5)

Milestone 1 (`inputs-and-collections.md`) shipped the Inputs page, collections, their pages, the `collections:` key in
batch files and `qaboard.collections.get()`; the SDK then saved collections from code (`create`, `save`). This page is
the contract for milestone 2: rectangles on inputs, and collections of their regions (crops). What ships, the data
model, the API, and what waits.

## Where it fits: annotation groups are the first kind of set
`docs/data-plan.md` ("sets and views") decides that every fact about an input is written to exactly one **set**, with a
scope and a name, and read through views. **Annotation groups are the first kind of set to ship**: a named set of facts
(rectangles, their labels and notes) about inputs, scoped like the plan's sets:
- **project** sets: a group of a project (`isp/defects`), seen from its subprojects, edited by its developers;
- **team** sets: a project's group given to a team (a QA-Board group), edited by its members;
- **personal** sets: `~alice/sandbox`, only their creator's.

Writes always name their group (no "edit the merged value"); reads list the groups seen from a project, like the
default view of the plan. When metadata sets ship, a metadata key becomes an annotation without a region in the same
model: the tables below are built so that `annotations` can take a nullable region then.

**QA-Board is not a labeling tool.** It keeps what a review needs: rectangles, labels, and notes (free fields). No
polygons, masks, keypoints, tracking, model-assisted labeling or labelers' queues: those stay in CVAT, Label Studio or
FiftyOne, next to QA-Board (data plan, "Annotation tools: host them, don't rebuild them").

## What ships
- **Rectangles on inputs**, drawn and labelled in the Inputs viewer, saved in QA-Board's database, in **the input's own
  pixels, as the image is shown (EXIF orientation applied)**: `x, y, w, h`, integers, `w, h > 0`, inside the image.
  They show on the input and on every image made from it (runs' outputs), scaled from the input's size.
- **Groups**: every annotation is in one group, named like collections (`af-team/train-patches`). A group belongs to a
  project (its subprojects see it), optionally to a team; personal groups (`~me/...`) are their creator's.
- **Editing with history**: move, resize, relabel, delete (hidden, never lost), restore. Every change is kept (who,
  when, before, after) and shown per annotation. Edits send the version they saw: 409 when someone changed it.
- **Labels and fields**: labels (autocompleted from the group's), free fields (`{key: value}`, 4 KB), and how it was
  made: `manual`, `script`, `model:<name>`, `import`.
- **Search**: the Inputs page filters by group, label and "has annotations", with counts; thumbnails show how many
  annotations an input has in the groups shown.
- **External annotations alongside**: the read-only sources sites install (`backend/annotations.py`) show in the same
  panel, below QA-Board's groups.
- **In run viewers**: QA-Board's groups are region sets of the run's input and outputs (read-only there).
- **Crops in collections**: rectangles picked in the panel are saved as a collection's members about a region of their
  input (`collection_members.region`, reserved since milestone 1). Collection pages show them cropped, scripts get
  `item.region`, batches give each crop's run its region (`RunContext.input_region`).

Waits: annotating from code (`qaboard.inputs.annotate()`), per-group rules (snapping, fixed sizes, allowed labels),
copying external annotations into a group, exporting crops as files, `inputs.load()` and the training cache
(milestone 3). Masks, polygons, points: not planned (see above).

## The input's size
Annotations are in the input's pixels, but the Inputs viewer shows the server's preview (at most 1024 px) of formats
browsers don't decode (raws). An earlier version saved rectangles drawn on a raw's preview in the preview's pixels. Now:
- **The server records each input's size** (`test_inputs.image_width`, `image_height`, nullable, no default) when it
  decodes the input for a thumbnail (`backend/thumbnails.py`, `on_size`): Pillow's header size before `draft()`, with
  the EXIF orientation applied (and the thumbnail transposed the same way); a video's frame size; site decoders say it
  with `image.info['qaboard_size'] = (width, height)` (`qaboard.thumbnails.from_pixels` sets it from the values).
  Missing (inputs decoded before): `GET /inputs/<id>` and `GET /inputs/<id>/annotations` read the header
  (`thumbnails.image_size`, no decode); for formats only a site decoder reads, the viewer's preview (≥ 512 px) is decoded
  once more, once per process and file version. Not audited: like missing files' marks, it records what the file is.
- `Input` answers have `image_width`, `image_height`.
- **The web app converts** rectangles drawn on a preview to the input's pixels (`to_input_pixels`), and never takes the
  preview's frame for the input's: without the input's size it doesn't draw or move on a preview, doesn't place
  annotations that don't say their size, and says why (`annotation_frame` in `useAnnotationEditor.js`). A preview of
  another shape than the input (a rotated photo's old cached thumbnail) is refused the same way. The panel states the
  frame: *In the input's pixels, 4000×3000: shown on its 1024×768 preview, scaled*.
- **The server refuses** a rectangle (or a region) sent with another size than the one it recorded
  (`image_size_mismatch`), and gives one sent without a size the input's.

## Data model (migration a6c8e0f2b4d6)
```
annotation_groups
  id serial, public_id varchar(32) unique
  project_id    str FK projects.id ON DELETE CASCADE
  name          str             "af-team/train-patches"; "~user/..." for personal ones (normalized like collections)
  description   text
  team_id       int FK groups.id ON DELETE SET NULL, null    the team whose members edit it
  personal      bool            true for "~user/..." names: only created_by sees and edits it
  created_by    int FK users.id ON DELETE SET NULL, created_at, updated_at
  archived_at   timestamp null  hidden from lists and pickers; its annotations stay readable
  unique (project_id, name)

annotations
  id bigserial, public_id varchar(32) unique
  group_id      int FK annotation_groups.id ON DELETE CASCADE
  test_input_id int FK test_inputs.id ON DELETE CASCADE
  x, y, w, h    int             the input's pixels as shown; w, h > 0 (CHECK)
  image_width, image_height  int null   the input's size when drawn
  labels text[] (GIN), fields jsonb (≤ 4 KB), method str, output_id FK outputs ON DELETE SET NULL (script/model)
  created_by, created_at, updated_by, updated_at
  deleted_at    timestamp null  deleted: hidden, kept with its history
  version       int             +1 per change
  index (test_input_id) WHERE deleted_at IS NULL, index (group_id, test_input_id)

annotation_changes        the history: one row per change, never updated, no public id (never in a route)
  annotation_id FK ON DELETE CASCADE, version, action create|update|delete|restore, changed_by, changed_at, before, after

test_inputs.image_width, image_height   int null   the input's size as shown (above)
collection_members.region               jsonb null (milestone 1's) {x, y, w, h, image_width, image_height, annotation?, group?}
```
New tables, empty: no backfill. Public ids like every other object (`backend/public_ids.py` `TABLES`): groups and
annotations get theirs on insert; `annotation_group_id`, `annotation_id` are in `integer_ids.FOREIGN_KEYS`.

## Permissions
New permission `annotations.write`: (`developer`, `act`).
- **See** a group: `project.read` on the project looked from, its project or a subproject; personal groups only their
  creator. An input's annotations: only for inputs seen from that project (its runs, its collections).
- **Create a group**: `annotations.write`; personal ones: anyone signed in who reads the project.
- **Edit a group's annotations**: its creator; its team's members when it has one; else `annotations.write` on its
  project. Personal groups: their creator.
- **Manage a group** (rename, describe, team, archive): its creator or the project's owners.
- Every request takes `project`, the project looked from (default: the group's): a team working in a subproject edits
  its group of the parent project without reading the parent. Projects the caller can't read answer like missing groups.
- Tokens change annotations with the `act` scope. Every change is audited (`annotation.create|update|delete|restore`,
  `annotation_group.create|update`), besides the history.

## API (under `/api/v1`, `backend/backend/openapi.yaml`)
Ids are integer or public ids.

| Method | Path | What |
|---|---|---|
| GET | `/annotation-groups?project=&archived=0` | `{groups: [Group], can_create, can_share, my_teams}`. No counts: counting every annotation of every group per list was a scan |
| POST | `/annotation-groups` `{project, name, description?, team?}` | 201 `Group`, 409 if the name exists |
| PATCH | `/annotation-groups/<id>` `{name?, description?, team?, archived?, project?}` | |
| GET | `/annotation-groups/<id>/labels?q=&project=` | `{labels: [{label, count}]}` |
| GET | `/inputs/<id>/annotations?project=&groups=` | `{annotations, groups (with count on this input), image_width, image_height}` |
| POST | `/inputs/<id>/annotations` `{group, x, y, w, h, labels?, fields?, method?, image_width?, image_height?, project?}` | 201 `Annotation` |
| PATCH | `/annotations/<id>` `{version, x?, y?, w?, h?, labels?, fields?, project?}` | 409 `stale_version` with the current one |
| DELETE | `/annotations/<id>?version=&project=` | soft delete; `POST /annotations/<id>/restore` undoes it |
| GET | `/annotations/<id>/history?project=` | `{changes: [{version, action, changed_by, changed_at, before, after}]}` |
| GET | `/inputs?...&annotation_group=&label=&annotated=1` | filters; the metadata facets add `annotation_groups: [{id, public_id, name, count}]`, `labels`; Inputs have `annotations` |
| POST | `/collections`, `/collections/<id>/versions` `{inputs: [id or {input, region}]}` | members about a region (crops) |

`Group`: `{id, public_id, project, name, description, team: {id, public_id, name} | null, personal, created_by,
created_at, archived, can_edit, can_manage, inherited, count?}`. `Annotation`: `{id, public_id, group_id,
group_public_id, input_id, input_public_id, x, y, w, h, image_width, image_height, labels, fields, method, output_id,
created_by, created_at, updated_by, updated_at, version, can_edit}`: with `api.hide_integer_ids`, `group_id` is the
group's public id, like the group's `id`, so clients match them either way.
Limits: 10,000 annotations per input and group, 50 labels of ≤ 100 characters, names ≤ 200. Fields with NUL
characters (in keys or values) or NaN/Infinity are refused (400): PostgreSQL's jsonb has neither.
Facets: the annotation facets are counted with the metadata's (`facets=metadata`), each ignoring its own filter; the
cache's version (`facets_version`) has an annotations generation, bumped by changes that add, remove or relabel.

## Crops in collections
- A member is `(input, region)`; `region` null is the whole input. The same input with two regions is two members;
  duplicates (same input, same region) are kept once. `clean_members` (`backend/input_collections.py`) validates
  regions (integers, inside the image when its size is known: the input's recorded size wins, as for annotations).
- `GET /collections/<id>/inputs` and `/collections/resolve` return `region`; the SDK's `CollectionInput.region` has it.
- The web app keys members by `member_key` (`<id>@x,y,w,h`) for selection and editing, sends them back with
  `member_of` (`{input, region}`), and shows a crop by an SVG viewBox over the input's thumbnail (the 1024 px one when
  the region is small), clipped to the region: no server work, no new endpoint.
- **Runs**: `qa batch` gives a crop's run its region as the extra parameter `input_region` (`{x, y, w, h}`), read with
  `RunContext.input_region`. Being a parameter, it makes another run (folder, identity on the server) than the whole
  input's or another region's, survives redo and runners, and the tuning analysis treats it as describing the input.

## Web app
- **Inputs viewer, Annotations panel**: groups (QA-Board's, then external sources), toggles, "Draw into" with "New
  group…", Draw (`R`), Add rectangle, the selected annotation's rectangle, labels, fields, history, delete with Undo.
  Picked rectangles: **Save as collection** / **Add to collection…** (crops).
- **The image viewer** (`src/image-viewer/`, standalone) has editable regions as an opt-in: `editableRegions`,
  `onRegionCreate/Change/Delete/Select`. Arrows nudge the selected editable region (saved after a pause); a drag saves a
  pending nudge first (`onDragStart`), so the nudge's save can't overwrite the drag. Its shortcuts help lists the
  editing keys only where regions can be edited.
- In the Inputs viewer, the arrows change inputs unless an *editable* annotation is selected.
- Optimistic changes (`useAnnotations.js`): one chain of requests per annotation; deleted annotations stay hidden
  even when an earlier change's answer arrives after the delete.
