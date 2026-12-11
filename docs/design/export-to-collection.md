# Export runs' outputs to a collection

Status: built, December 2026. Plan of record: `docs/data-plan.md` (QA-Board is a catalog; derived data is made by
code and registered back as inputs, with a lineage edge). Inputs and collections: `docs/design/inputs-and-collections.md`.

## The need
People pick runs on the commit page (a batch, filtered), choose which of their files to keep (`*.png`, `*_gt.raw`,
crops of regions) and keep them as a collection that later batches and scripts use: a simulator's outputs (flat
maps, ground truth) become a training set; a reviewed batch's crops become a regression set.

## What it is
The commit page's **Export** dialog gets a **Save as a collection** step. The export runs as today (same names,
crops, folders, `0.export.csv`), then the server:
1. registers each exported file as an input: `database` = the export's folder, `path` = the file's path in it
   (`input_catalog.add_inputs`, so the scope rules of `docs/design/input-identity.md` apply, and the inputs are in the
   project's Inputs page, `runs = 0` like `qa inputs add`);
2. records a **lineage edge** per file: the file was made from the run's input, by the run;
3. creates the collection, version 1, its inputs in the export's order, the provenance in the version's notes.

QA-Board doesn't receive or make the files: the export copies runs' files the user can read, as the user, into a
folder they chose (or a new one), on their quota, exactly as exports did. The files are ordinary files; the catalog
records where they are and where they came from.

## Decisions
- **One request**, `POST /api/v1/exports` with `collection: {name, description?, notes?, shared?}`, not a follow-up
  endpoint fed by the export's result. The server has the list of what it wrote, with each file's run, input and
  region, in memory. A follow-up would trust either the client or `0.export.json`, in a folder everyone can write
  in: lineage would be forgeable. The preview (`/exports/preview`) checks the collection the same way
  (`collection_check`), so the dialog says "name taken" or "too many files" before anything is written.
- **Copies only.** Links (hard or symbolic) are the runs' own files: they break, or change, when runs are cleaned up,
  redone or moved to a bucket. With a collection, `type` must be `copy` (400 otherwise); the dialog switches to
  copies and says why. Crops are new files anyway; files of buckets are downloaded.
- **Permission: `collections.write`** on the project (developers), whether the collection is personal or shared:
  registering inputs puts them in the project's Inputs page, like `POST /inputs`. `shared` only says who sees the
  collection (Only me / Everyone on the project, as in the collections' save dialog).
- **Failures don't lose files.** Registration and the collection are one transaction, after the files are written
  and the export recorded. If it fails (name taken meanwhile, a database error), it rolls back, and the answer has
  `collection: {error, reason}`: the files and `0.export.csv` stay, the dialog says so, and `qa inputs add` can
  register them later. A collection never refers to files that weren't written: only exported files are registered
  (skipped and failed ones aren't).
- **Lineage is a table, not metadata**: `input_edges`, the one `docs/data-plan.md` planned, so that the SDK's
  `derived_from` (later) writes the same thing. No graph view, no invalidation, no recomputation.
- **Facts aren't copied.** The new inputs get no metadata from their source: a crop or a ground truth map isn't the
  capture, and metadata is shared JSON (data-plan, "Metadata"). Scripts read the source's through the edge.

## Data model
```
input_edges                      migration e7b3d9f1a5c2 (on 204d9e088ffa)
  id               serial
  child_input_id   int  FK test_inputs  ON DELETE CASCADE   index
  parent_input_id  int  FK test_inputs  ON DELETE SET NULL  index, null: made from no input (a run's own output)
  output_id        int  FK outputs      ON DELETE SET NULL  partial index (NOT NULL), null: not made by a run
  producer         jsonb   what made it: {output, batch, commit, project, configurations, file, region, side, export}
  created_by       int  FK users ON DELETE SET NULL
  created_at       timestamp
```
`producer` keeps what the run was when the edge was written (batch, commit, configurations, the file's path in the
run, the region of a crop: `{name, crop: "x,y,w,h"}` in the source's pixels), so the edge says something after the
run is deleted (`output_id` then null). An export into a folder that already holds the file (an earlier export,
replaced) adds an edge only if the same one isn't there.

## API
- `POST /api/v1/exports[/preview]`: `collection: {name, description?, notes?, shared?}`. The preview answers
  `collection_check: {name, ref, error, reason}` (`reason`: `name_taken`, `links_break`, `too_many_files`,
  `invalid_name`, `forbidden`). The export answers `collection: {id, public_id, name, ref, version, size, url}` or
  `collection: {error, reason}`, and `nb_registered`. Empty `notes`: the server writes the provenance (commit,
  batch, filter, pattern, crops, folder).
- `GET /api/v1/inputs/<id>?project=` adds `made_from: [{input, run, producer, created_at}]` and
  `used_to_make: {count, inputs: [first 5]}`. A run (and its input and producer) of a project the user can't read is
  `{hidden: true}`. `used_to_make` counts the inputs made from it that the project sees.
- `GET /api/v1/inputs?origin=runs`: inputs made from runs (an edge with a run). The facets count them (`from_runs`),
  whatever `origin` is.
- Audit: `collection.from_export` (project's history), with the folder, the counts and the collection.

## Web app
- Export dialog: a **Save as a collection** switch under *Where*: name with the project prefix, description, notes
  prefilled with the provenance (editable), Only me / Everyone on the project. On, it switches to copies (Links is
  disabled, with why). The preview shows the collection's problems; the result links to the collection, or says
  what failed and that the files are there.
- Inputs viewer: **Made from** (the source input, the run on the commit page, the file and region) and **Used to
  make** (count, the first few).
- Inputs page: an **Origin** filter, "From runs", with its count.

## Left
- `qaboard.inputs.add(..., derived_from=)` (SDK): the table is ready; the endpoint needs to accept edges with a
  check that the user reads the parent (and the run). Not built.
- Deleting an export (Storage usage → Exports) deletes the collection's files: its inputs are then found missing
  (`docs/design/inputs-and-collections.md`, "Missing files"). Storage usage doesn't warn yet that an export backs a
  collection (`docs/warts.md`).
- Adding exported files to an existing collection (a new version), and a version per later export of the same batch.
- Edges from runs' outputs registered by code (`qa`/SDK registering a run's output as an input) use the same table.
