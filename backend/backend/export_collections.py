"""
Exported files of runs, saved as a collection (docs/design/export-to-collection.md): the commit page's Export with
`collection: {name, description?, notes?, shared?}` (api/export_files.py).

After the export wrote its files, each exported file is registered as an input (database: the export's folder, path:
the file's path in it; input_catalog.add_inputs, so inputs.shared_by's scopes apply), with a lineage edge to the
run's input and the run (backend/input_lineage.py), then the collection is created, version 1, in the export's order.
One transaction, after the files are written and the export recorded: when it fails, the files stay, and the answer
says why (`collection: {error, reason}`).

Copies only: links are the runs' own files, which break or change when runs are cleaned up. Saving needs
collections.write (the inputs are added to the project's Inputs page, like POST /inputs), personal or shared.
"""
import logging
from typing import Optional

from sqlalchemy.exc import IntegrityError

from backend import db_session
from . import input_catalog as catalog
from . import input_files, input_lineage
from .access import can
from .audit import audit
from .input_collections import CollectionError, normalize_name, clean_text, ref_of, MAX_DESCRIPTION, MAX_NOTES, MAX_INPUTS
from .public_ids import ref_of as public_ref

logger = logging.getLogger(__name__)

# what the refusals' reasons say, and their HTTP status when the export itself is refused
REFUSALS = {
  'invalid_collection': 400,
  'invalid_name': 400,
  'links_break': 400,
  'forbidden': 403,
  'name_taken': 409,
  'too_many_files': 413,
}


class CollectionSpec:
  """What the request asks: {name, description?, notes?, shared?}"""
  def __init__(self, name: str, description: str, notes: str, shared: bool):
    self.name, self.description, self.notes, self.shared = name, description, notes, shared


def parse(value) -> Optional[CollectionSpec]:
  """The request's `collection`, None without one. Raises CollectionError (reason: invalid_collection, invalid_name)"""
  if value is None or value is False:
    return None
  if not isinstance(value, dict):
    raise CollectionError("`collection`: {name, description?, notes?, shared?}", reason='invalid_collection')
  shared = value.get('shared', False)
  if not isinstance(shared, bool):
    raise CollectionError("`collection.shared` must be true or false", reason='invalid_collection')
  try:
    name = normalize_name(value.get('name'))
  except CollectionError as e:
    raise CollectionError(str(e), reason='invalid_name') from None
  try:
    description = clean_text(value.get('description'), MAX_DESCRIPTION, 'description')
    notes = clean_text(value.get('notes'), MAX_NOTES, 'notes')
  except CollectionError as e:
    raise CollectionError(str(e), reason='invalid_collection') from None
  return CollectionSpec(name, description, notes, shared)


def check(spec: CollectionSpec, project_id: str, export_type: str, nb_files: int, user_id: Optional[int]) -> dict:
  """
  Whether the export can be saved as this collection: {name, ref, error, reason} (error and reason None when it
  can). The preview shows it, the export refuses to start when there's an error.
  """
  error, reason = None, None
  if not user_id:
    error, reason = "Sign in to save collections: they record who made them.", 'forbidden'
  elif not can('collections.write', project_id):
    error, reason = f"Saving exported files as a collection adds them to {project_id}'s inputs: only its developers can.", 'forbidden'
  elif export_type != 'copy':
    error, reason = ("A collection needs copies: links are the runs' own files, and break when the runs are cleaned up. "
                     "Export copies."), 'links_break'
  elif nb_files > MAX_INPUTS:
    error, reason = f"A collection has at most {MAX_INPUTS:,} inputs, this export {nb_files:,} files: export fewer.", 'too_many_files'
  elif catalog.name_taken(project_id, spec.name) is not None:
    error, reason = f"{project_id} already has a collection named {spec.name}: pick another name.", 'name_taken'
  return {"name": spec.name, "ref": ref_of(spec.name, project_id, project_id), "shared": spec.shared, "error": error, "reason": reason}


def provenance(details: dict, nb_files: int, export_dir) -> str:
  """The version's notes, when the request has none: where the files come from"""
  new = (details.get('sides') or {}).get('new') or {}
  parts = [f"Exported from {details.get('project')}"]
  if new.get('commit'):
    parts.append(f"commit {str(new['commit'])[:8]}")
  if new.get('batch'):
    parts.append(f"batch {new['batch']}")
  if new.get('filter'):
    parts.append(f'filter "{new["filter"]}"')
  text = ', '.join(parts) + f": {details.get('files_pattern')}"
  if details.get('nb_crops'):
    text += f" with crops of regions ({details['nb_crops']})"
  return f"{text}. {nb_files:,} file{'' if nb_files == 1 else 's'}, copied into {export_dir}."


def producer_of(f: dict, item, export_dir, export_id) -> dict:
  """What made an exported file: the run (as it was when exported), the file in it, the region of a crop"""
  output = item.output
  commit = output.batch.ci_commit
  region = f.get('region')
  return {
    "output": public_ref(output),
    "project": commit.project_id,
    "commit": commit.hexsha,
    "batch": output.batch.label,
    "platform": output.platform,
    "configurations": output.configurations,
    "file": f['file'],
    "side": item.side,
    # crops: the region, and where the crop is in the source's pixels
    "region": {"name": region['name'], "crop": f.get('crop') or None} if region else None,
    "export": {"id": export_id, "folder": str(export_dir), "name": f['to']},
  }


def save(spec: CollectionSpec, *, project_id: str, items, exported, export_dir, user_id: int, export_id, details: dict) -> dict:
  """
  Registers the exported files as inputs, with their lineage, and saves the collection. The answer's `collection`:
  {id, public_id, name, ref, version, size, shared, nb_registered, nb_new, nb_edges}, or {error, reason} (rolled back:
  the files stay).
  """
  try:
    database = str(export_dir)
    rows = catalog.add_inputs(project_id, [{"database": database, "path": f['to'], "metadata": None} for f in exported])
    ids = {row['path']: row['id'] for row in rows}
    input_ids = [ids[f['to']] for f in exported]
    # exported again into the same folder: their files are there
    input_files.unmark(input_ids)
    edges = [{
      "child_input_id": ids[f['to']],
      "parent_input_id": items[f['item']].output.test_input_id,
      "output_id": items[f['item']].output.id,
      "producer": producer_of(f, items[f['item']], export_dir, export_id),
    } for f in exported]
    nb_edges = input_lineage.record_edges(edges, user_id)
    if catalog.name_taken(project_id, spec.name) is not None:
      raise IntegrityError("name taken", None, Exception())
    notes = spec.notes or provenance(details, len(exported), export_dir)
    collection_id = catalog.create_collection(project_id, spec.name, spec.description, input_ids, notes, user_id, shared=spec.shared)
    new = [row for row in rows if row['new']]
    audit('collection.from_export', 'collection', collection_id, spec.name, project_id=project_id, meta={
      "folder": database, "export_id": export_id, "size": len(input_ids), "new_inputs": len(new), "edges": nb_edges,
      "runs": len({items[f['item']].output.id for f in exported}), "shared": spec.shared,
      "files": details.get('files_pattern'), "crops": sum(1 for f in exported if f.get('region')),
    })
    db_session.commit()
  except IntegrityError:
    db_session.rollback()
    return {"error": f"{project_id} already has a collection named {spec.name}, saved meanwhile. The files are exported: "
                     "add them with qa inputs add, or export again with another name.", "reason": "name_taken", "name": spec.name}
  except Exception as e:
    db_session.rollback()
    logger.exception("Could not save the export %s as the collection %s", export_dir, spec.name)
    return {"error": f"The files are exported, but QA-Board could not save them as a collection: {e}", "reason": "registration_failed", "name": spec.name}
  # the Inputs page's cached facets: new inputs, and inputs made from runs
  catalog.metadata_changed(project_id)
  try:
    from .api.inputs import warm_thumbnails
    warm_thumbnails(new)
  except Exception as e:
    logger.warning("Could not queue the thumbnails of the exported files: %s", e)
  row = catalog.collection_by_id(collection_id) or {}
  return {
    "id": collection_id, "public_id": row.get('public_id'), "name": spec.name, "project": project_id,
    "ref": ref_of(spec.name, project_id, project_id), "version": 1, "size": len(input_ids), "shared": spec.shared,
    "nb_registered": len(input_ids), "nb_new": len(new), "nb_edges": nb_edges,
  }

