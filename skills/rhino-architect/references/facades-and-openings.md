# Facades & Openings

## The one-call facade

`place_openings_on_facade(wall_ids=["by_layer:Wall"], rhythm=3000, width=1500, sill=900, head=2400)` distributes openings along walls at constant rhythm. Rules:

- rhythm ≥ width + 600 (leave structure between openings)
- Residential: rhythm 3000-3600, width 1200-1800. Office ribbon: rhythm = mullion module (1350/1500), width ≈ rhythm - 150.
- Doors: sill=0, head=2100, width=900 (single) / 1800 (double).
- `margin` keeps openings off wall ends - default is usually right; set explicitly near corners.

## Orientation-aware work

`select_by_semantic(type="wall", orientation="S", level=2)` finds facade walls; orientation derives from geometry (+Y = North). Openings cut by these tools are voids in wall solids, not separate objects to select or delete. `type="opening"` finds objects classified by window/door/opening/glazing layer names. To change the rhythm, restore a checkpoint taken before cutting (with user agreement) or rebuild the walls, then re-run `place_openings_on_facade`.

## Curtain walls

For a real curtain wall (mullions, transoms, panels) use `scripts/curtain_wall.py` via `execute_script` - set PARAMS at the top (wall start/end/height, module, mullion depth). It produces a `Facade::CurtainWall` layer tree with mullions as real geometry. Do not attempt to model mullion-by-mullion with create_object calls; that's 400 round trips for one elevation.

Glass material for the panels: `set_pbr_material(layer="Facade::CurtainWall::Glass", base_color=[180,220,255], roughness=0.05, opacity=0.25)`; use `PARAMS["layer_glass"]` if customized.

## Openings that must cut

`create_object(type="opening", params={wall_id:..., position:..., width:..., height:..., sill_height:...})` cuts a real void immediately. It replaces the wall with cut solid(s), returning their new ids in `object_ids`; no separate opening object remains. The cutter is already 1.2× the wall thickness. Checkpoint first; on `INVALID_GEOMETRY` ("Boolean failed"), validate the wall and inspect placement before retrying with a nudged position.

## Verify

Use `capture_viewport(view={location:[x,y,z], target:[x,y,z], projection:"parallel"}, fit="by_layer:Wall")` perpendicular to the facade for a true elevation; choose the camera along its normal. `capture_inspection_view` is full-profile only. Count the openings in the image; compare spacing with the requested rhythm and wall length. Check ground-floor doors land at z=0. Verify explicitly: auto-thumbnails default off (`RHINO_AUTO_THUMBNAIL=1` opts into MCP image previews).
