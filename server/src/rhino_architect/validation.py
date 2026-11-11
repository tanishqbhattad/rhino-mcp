"""Small semantic predicates; each tool chooses its own checks beside its body."""
import math


def problem(param, problem, fix):
    return {"param": param, "problem": problem, "fix": fix}


def invalid_arguments(problems):
    return {
        "status": "error", "error_code": "INVALID_ARGUMENTS",
        "message": f"Fix {len(problems)} invalid argument(s) before retrying.",
        "retry_hint": "; ".join(p["fix"] for p in problems),
        "error": {"problems": problems},
    }


def positive(values, names, prefix=""):
    return [problem(prefix + name, "must be finite and positive", f"Supply {prefix + name} > 0.")
            for name in names if name in values and values[name] is not None
            and (not isinstance(values[name], (int, float)) or not math.isfinite(values[name])
                 or values[name] <= 0)]


def vector(value, name, nonzero=False):
    if (not isinstance(value, (list, tuple)) or len(value) != 3
            or any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in value)):
        return [problem(name, "requires three finite coordinates", f"Supply {name} as [x, y, z].")]
    if nonzero and not any(value):
        return [problem(name, "zero-length vector", f"Supply a nonzero {name}.")]
    return []


def ids(values, name, minimum=1):
    if len(values) < minimum or any(not isinstance(v, str) or not v.strip() for v in values):
        return [problem(name, f"requires at least {minimum} nonempty ids/selectors",
                        f"Use query_scene and supply {minimum} or more ids in {name}.")]
    return []


def choice(value, name, choices):
    # Closed plugin string switches canonicalize case before matching.
    compared = value.lower() if isinstance(value, str) else value
    if compared not in choices:
        return [problem(name, f"unknown value {value!r}", f"Use {name}: {', '.join(map(str, choices))}.")]
    return []


def color(value, name="color"):
    if value is not None and (not isinstance(value, (list, tuple)) or len(value) != 3 or any(not isinstance(v, int) or not 0 <= v <= 255 for v in value)):
        return [problem(name, "requires three integers in 0..255", f"Supply {name} as [r, g, b] in 0..255.")]
    return []


ARCH_DEFAULTS = {
    "wall_height": 3000.0, "wall_thickness": 200.0, "slab_thickness": 200.0,
    "column_width": 400.0, "column_depth": 400.0, "column_height": 3000.0,
    "door_width": 900.0, "door_height": 2100.0, "window_width": 1200.0,
    "window_height": 1500.0, "window_sill_height": 900.0, "roof_thickness": 200.0,
}
LAYER_MAP = {
    "wall": "Wall", "slab": "Slab", "column": "Column", "beam": "Beam",
    "opening": "Opening", "roof": "Roof", "stair": "Stair", "furniture": "Furniture",
    "site": "Site", "grid": "Grid", "annotation": "Annotation",
}
